import gzip
import json
import logging
import os
import time
from abc import abstractmethod
from collections.abc import Iterable

import requests
from django.utils.functional import classproperty
from requests.auth import HTTPBasicAuth

from evmap_backend.data_sources import DataSource, DataType, UpdateMethod
from evmap_backend.data_sources.ocpi import SUPPORTED_OCPI_VERSIONS
from evmap_backend.data_sources.ocpi.model import (
    build_ocpi_credentials,
)
from evmap_backend.data_sources.ocpi.models import OcpiConnection, generate_token
from evmap_backend.data_sources.ocpi.parser import OcpiLocation, OcpiParser
from evmap_backend.data_sources.ocpi.pricing import (
    OcpiTariffReferences,
    sync_ocpi_tariffs,
)
from evmap_backend.data_sources.ocpi.utils import (
    ocpi_get,
    ocpi_get_paginated,
    ocpi_post,
)
from evmap_backend.data_sources.sync import sync_chargers, sync_statuses

logger = logging.getLogger(__name__)


def get_with_rate_limit_retry(
    url: str, max_wait: int = 120, **kwargs
) -> requests.Response:
    """
    GET request that waits and retries once if the server responds with 429 and a
    Retry-After header (some sources only allow one request every few seconds, so fetching
    tariffs right after locations can trigger this).
    """
    response = requests.get(url, **kwargs)
    retry_after = response.headers.get("Retry-After")
    if response.status_code == 429 and retry_after and retry_after.isdigit():
        wait = int(retry_after)
        if wait <= max_wait:
            logger.info(f"Rate limited by {url}, retrying in {wait} s")
            time.sleep(wait + 1)
            response = requests.get(url, **kwargs)
    return response


def deduplicate_chargers(chargers: Iterable[OcpiLocation]) -> Iterable[OcpiLocation]:
    chargers_by_id = {}
    for charger in chargers:
        if (
            charger.id in chargers_by_id
            and chargers_by_id[charger.id].last_updated > charger.last_updated
        ):
            continue
        chargers_by_id[charger.id] = charger
    return chargers_by_id.values()


class BaseOcpiDataSource(DataSource):
    supported_data_types = [DataType.STATIC]
    supported_update_methods = [UpdateMethod.PULL]
    license_attribution_link: str | None = None
    ignore_evseids: bool = False
    uid_as_evseid: bool = False
    tariffs_url: str | None = None

    @abstractmethod
    @classproperty
    def license_attribution(self) -> str:
        pass

    @abstractmethod
    def get_locations_data(self) -> Iterable[dict]:
        """Get the locations data from the data source"""

    def get_tariffs_data(self) -> Iterable[dict]:
        """
        Get the tariffs data from the data source.
        By default, fetches tariffs_url and supports both bare lists and OCPI responses.
        """
        response = get_with_rate_limit_retry(self.tariffs_url)
        response.raise_for_status()
        data = response.json()
        return data["data"] if isinstance(data, dict) else data

    def postprocess_locations(
        self, locations: Iterable[OcpiLocation]
    ) -> Iterable[OcpiLocation]:
        return locations

    def pull_data(self):
        root = self.get_locations_data()
        parser = OcpiParser()
        locations = parser.parse_locations(root)
        locations = self.postprocess_locations(locations)

        with_pricing = DataType.PRICING in self.supported_data_types
        if with_pricing:
            tariff_references = OcpiTariffReferences()
            locations = tariff_references.collect(locations)

        with_status = DataType.DYNAMIC in self.supported_data_types
        sync_chargers(
            self.id,
            (
                location.convert(
                    self.id,
                    self.license_attribution,
                    self.license_attribution_link,
                    with_status=with_status,
                    ignore_evseids=self.ignore_evseids,
                    uid_as_evseid=self.uid_as_evseid,
                )
                for location in locations
                if location.is_valid()
            ),
        )

        if with_pricing:
            tariffs = parser.parse_tariffs(self.get_tariffs_data())
            sync_ocpi_tariffs(self.id, self.id, tariffs, tariff_references)


class BaseOcpiRealtimeDataSource(DataSource):
    supported_data_types = [DataType.DYNAMIC]
    supported_update_methods = [UpdateMethod.PULL]
    license_attribution_link: str | None = None

    @abstractmethod
    @classproperty
    def license_attribution(self) -> str:
        pass

    @abstractmethod
    def get_statuses_data(self) -> Iterable[dict]:
        """Get the data from the data source"""

    @property
    @abstractmethod
    def locations_data_source(self) -> str:
        pass

    def pull_data(self):
        root = self.get_statuses_data()
        locations = OcpiParser().parse_locations(root, status_only=True)
        sync_statuses(
            self.id,
            self.locations_data_source,
            (
                s
                for location in locations
                for s in location.convert_status(
                    self.id, self.license_attribution, self.license_attribution_link
                )
            ),
        )


class BaseOcpiConnectionDataSource(DataSource):
    """
    Base class for OCPI data sources that uses an OCPI connection and receives data updates via push
    """

    supported_data_types = [DataType.STATIC, DataType.DYNAMIC, DataType.PRICING]
    supported_update_methods = [UpdateMethod.PULL, UpdateMethod.OCPI_PUSH]
    license_attribution_link: str | None = None
    is_credentials_sender: bool = False
    role = "NSP"
    country_code = os.environ.get("OCPI_COUNTRY_CODE")
    party_id = os.environ.get("OCPI_PARTY_ID")
    business_name = os.environ.get("OCPI_BUSINESS_NAME")
    extra_auth_header: str = None

    def setup(self):
        if self.is_credentials_sender:
            OcpiConnection.objects.get_or_create(
                data_source=self.id, defaults={"token_a": ""}
            )
        else:
            OcpiConnection.objects.get_or_create(data_source=self.id)

    @abstractmethod
    @classproperty
    def license_attribution(self) -> str:
        pass

    def postprocess_locations(
        self, locations: Iterable[OcpiLocation]
    ) -> Iterable[OcpiLocation]:
        return locations

    def pull_data(self):
        conn = OcpiConnection.objects.get(data_source=self.id)
        token = conn.token_c if self.is_credentials_sender else conn.token_b

        if not token:
            if self.is_credentials_sender:
                self._send_credentials(conn)
            else:
                raise ValueError("OCPI connection has not completed handshake yet")
        if not conn.locations_url and not conn.tariffs_url:
            self._fetch_endpoints(conn)

        root = ocpi_get_paginated(
            conn.locations_url, token, extra_auth_header=self.extra_auth_header
        )
        parser = OcpiParser()
        locations = parser.parse_locations(root)
        locations = self.postprocess_locations(locations)
        with_status = DataType.DYNAMIC in self.supported_data_types

        with_pricing = (
            DataType.PRICING in self.supported_data_types and conn.tariffs_url
        )
        if with_pricing:
            tariff_references = OcpiTariffReferences()
            locations = tariff_references.collect(locations)
        sync_chargers(
            self.id,
            (
                location.convert(
                    self.id,
                    self.license_attribution,
                    self.license_attribution_link,
                    with_status=with_status,
                )
                for location in locations
                if location.is_valid()
            ),
        )

        if with_pricing:
            tariffs = parser.parse_tariffs(
                ocpi_get_paginated(
                    conn.tariffs_url, token, extra_auth_header=self.extra_auth_header
                )
            )
            sync_ocpi_tariffs(self.id, self.id, tariffs, tariff_references)

    def _fetch_endpoints(self, conn: OcpiConnection):
        versions = ocpi_get(conn.url, conn.token_b)
        version = next(v for v in versions if v["version"] == conn.version)
        version_detail = ocpi_get(version["url"], conn.token_b)

        for endpoint in version_detail["endpoints"]:
            if endpoint["identifier"] == "locations" and (
                "role" not in endpoint or endpoint["role"] == "SENDER"
            ):
                conn.locations_url = endpoint["url"]
            if endpoint["identifier"] == "tariffs" and (
                "role" not in endpoint or endpoint["role"] == "SENDER"
            ):
                conn.tariffs_url = endpoint["url"]

        conn.save()

    def _send_credentials(self, conn: OcpiConnection):
        if not conn.token_a:
            raise ValueError("OCPI connection has no Token A set")
        if not conn.url:
            raise ValueError("OCPI connection has no URL set")

        versions = ocpi_get(conn.url, conn.token_a)

        supported_ocpi_versions = [
            v for v in versions if v["version"] in SUPPORTED_OCPI_VERSIONS
        ]
        best_version = max(supported_ocpi_versions, key=lambda v: v["version"])
        conn.version = best_version["version"]

        version_detail = ocpi_get(best_version["url"], conn.token_a)
        credentials_url = None
        for endpoint in version_detail["endpoints"]:
            if endpoint["identifier"] == "locations" and (
                "role" not in endpoint or endpoint["role"] == "SENDER"
            ):
                conn.locations_url = endpoint["url"]
            if endpoint["identifier"] == "tariffs" and (
                "role" not in endpoint or endpoint["role"] == "SENDER"
            ):
                conn.tariffs_url = endpoint["url"]
            if endpoint["identifier"] == "credentials" and (
                "role" not in endpoint or endpoint["role"] == "RECEIVER"
            ):
                credentials_url = endpoint["url"]

        if not credentials_url:
            raise ValueError("No credentials endpoint found in OCPI version detail")

        conn.token_b = generate_token()
        conn.save()

        ocpi_creds = build_ocpi_credentials(
            ocpi_version=conn.version,
            token=conn.token_b,
            role=self.role,
            country_code=self.country_code,
            party_id=self.party_id,
            business_name=self.business_name,
        )

        response = ocpi_post(
            credentials_url,
            conn.token_a,
            ocpi_creds,
        )
        conn.token_c = response["token"]
        conn.party_id = (
            response["party_id"]
            if "party_id" in response
            else response["roles"][0]["party_id"]
        )
        conn.country_code = (
            response["country_code"]
            if "country_code" in response
            else response["roles"][0]["country_code"]
        )
        conn.save()


class BaseEcoMovementUkOcpiDataSource(BaseOcpiDataSource):
    """
    Base class for static data from Eco-Movement's PCPR API (based on OCPI) for the UK
    https://developers.eco-movement.com/docs/eco-movement-pcpr-api-user-guide
    """

    locations_url = "https://open-chargepoints.com/api/ocpi/cpo/2.2.1/locations"
    tariffs_url = "https://open-chargepoints.com/api/ocpi/cpo/2.2.1/tariffs"
    supported_data_types = [DataType.STATIC, DataType.PRICING]
    supported_update_methods = [UpdateMethod.PULL]
    license_attribution = "Eco-Movement BV"

    @property
    @abstractmethod
    def token(self) -> str:
        pass

    def _get_paginated(self, url: str) -> Iterable[dict]:
        offset = 0
        limit = 1000
        while True:
            response = requests.get(
                url,
                params={"limit": limit, "offset": offset},
                headers={"Authorization": f"Token {self.token}"},
            )
            response.raise_for_status()
            result = json.loads(response.text)["data"]
            yield from result
            if len(result) < limit:
                break
            offset += limit

    def get_locations_data(self):
        return self._get_paginated(self.locations_url)

    def get_tariffs_data(self):
        return self._get_paginated(self.tariffs_url)


class BaseEcoMovementUkOcpiRealtimeDataSource(BaseOcpiRealtimeDataSource):
    """
    Base class for realtime status data from Eco-Movement's PCPR API (based on OCPI) for the UK
    https://developers.eco-movement.com/docs/eco-movement-pcpr-api-user-guide
    """

    statuses_url = "https://open-chargepoints.com/api/statuses"
    supported_data_types = [DataType.DYNAMIC]
    supported_update_methods = [UpdateMethod.PULL]
    license_attribution = "Eco-Movement BV"

    @property
    @abstractmethod
    def token(self) -> str:
        pass

    def get_statuses_data(self) -> Iterable[dict]:
        response = requests.get(
            self.statuses_url,
            headers={"Authorization": f"Token {self.token}"},
        )
        response.raise_for_status()
        return json.loads(response.text)["data"]


class NdwNetherlandsOcpiDataSource(BaseOcpiDataSource):
    locations_url = "https://opendata.ndw.nu/charging_point_locations_ocpi.json.gz"
    tariffs_url = "https://opendata.ndw.nu/charging_point_tariffs_ocpi.json.gz"
    license_attribution = "Nationaal Dataportaal Wegverkeer"
    # https://docs.ndw.nu/en/data-uitwisseling/interface-beschrijvingen/dafne-api

    supported_data_types = [DataType.STATIC, DataType.DYNAMIC, DataType.PRICING]
    id = "ndw_netherlands"

    def get_locations_data(self):
        return self._get_gzipped_json(self.locations_url)

    def get_tariffs_data(self):
        return self._get_gzipped_json(self.tariffs_url)

    @staticmethod
    def _get_gzipped_json(url: str):
        response = requests.get(url)
        response.raise_for_status()
        unzipped = gzip.decompress(response.content).decode("utf-8")
        return json.loads(unzipped)

    def postprocess_locations(
        self, locations: Iterable[OcpiLocation]
    ) -> Iterable[OcpiLocation]:
        # dataset contains duplicate chargers with the same ID. These are actually the same location, but with outdated data
        return deduplicate_chargers(locations)


class BpPulseUkOcpiDataSource(BaseEcoMovementUkOcpiDataSource):
    token = os.environ.get("BP_PULSE_UK_ECOMOVEMENT_TOKEN")
    id = "bp_pulse_uk"
    # https://www.bppulse.com/en-gb/help-and-support/public-ev-charging/public-charge-point-regulations


class BpPulseUkOcpiRealtimeDataSource(BaseEcoMovementUkOcpiRealtimeDataSource):
    token = os.environ.get("BP_PULSE_UK_ECOMOVEMENT_TOKEN")
    id = "bp_pulse_uk_realtime"
    locations_data_source = "bp_pulse_uk"
    # https://www.bppulse.com/en-gb/help-and-support/public-ev-charging/public-charge-point-regulations


class IonityUkOcpiDataSource(BaseEcoMovementUkOcpiDataSource):
    token = os.environ.get("IONITY_UK_ECOMOVEMENT_TOKEN")
    id = "ionity_uk"
    # https://www.ionity.eu/open-data-request


class IonityUkOcpiRealtimeDataSource(BaseEcoMovementUkOcpiRealtimeDataSource):
    token = os.environ.get("IONITY_UK_ECOMOVEMENT_TOKEN")
    id = "ionity_uk_realtime"
    locations_data_source = "ionity_uk"
    # https://www.ionity.eu/open-data-request


class BlinkUkOcpiDataSource(BaseEcoMovementUkOcpiDataSource):
    token = os.environ.get("BLINK_UK_ECOMOVEMENT_TOKEN")
    id = "blink_uk"
    # https://blinkcharging.com/en-gb/getintouch/blink-open-data-request


class BlinkUkOcpiRealtimeDataSource(BaseEcoMovementUkOcpiRealtimeDataSource):
    token = os.environ.get("BLINK_UK_ECOMOVEMENT_TOKEN")
    id = "blink_uk_realtime"
    locations_data_source = "blink_uk"
    # https://blinkcharging.com/en-gb/getintouch/blink-open-data-request


class EsbUkOcpiDataSource(BaseEcoMovementUkOcpiDataSource):
    token = os.environ.get("ESB_UK_ECOMOVEMENT_TOKEN")
    id = "esb_uk"
    # https://www.esbenergy.co.uk/ev/charge-points -> PCPR Data Request


class EsbUkOcpiRealtimeDataSource(BaseEcoMovementUkOcpiRealtimeDataSource):
    token = os.environ.get("ESB_UK_ECOMOVEMENT_TOKEN")
    id = "esb_uk_realtime"
    locations_data_source = "esb_uk"
    # https://www.esbenergy.co.uk/ev/charge-points -> PCPR Data Request


class ShellRechargeUkOcpiDataSource(BaseEcoMovementUkOcpiDataSource):
    token = os.environ.get("SHELLRECHARGE_UK_ECOMOVEMENT_TOKEN")
    id = "shellrecharge_uk"
    # https://www.shell.co.uk/electric-vehicle-charging/public-charge-point-regulations.html


class ShellRechargeUkOcpiRealtimeDataSource(BaseEcoMovementUkOcpiRealtimeDataSource):
    token = os.environ.get("SHELLRECHARGE_UK_ECOMOVEMENT_TOKEN")
    id = "shellrecharge_uk_realtime"
    locations_data_source = "shellrecharge_uk"
    # https://www.shell.co.uk/electric-vehicle-charging/public-charge-point-regulations.html


class UbitricityUkOcpiDataSource(BaseEcoMovementUkOcpiDataSource):
    token = os.environ.get("UBITRICITY_UK_ECOMOVEMENT_TOKEN")
    id = "ubitricity_uk"
    # https://www.shell.co.uk/electric-vehicle-charging/public-charge-point-regulations.html


class UbitricityUkOcpiRealtimeDataSource(BaseEcoMovementUkOcpiRealtimeDataSource):
    token = os.environ.get("UBITRICITY_UK_ECOMOVEMENT_TOKEN")
    id = "ubitricity_uk_realtime"
    locations_data_source = "ubitricity_uk"
    # https://www.shell.co.uk/electric-vehicle-charging/public-charge-point-regulations.html


class CommunityByShellRechargeUkOcpiDataSource(BaseEcoMovementUkOcpiDataSource):
    token = os.environ.get("SHELLRECHARGE_COMMUNITY_UK_ECOMOVEMENT_TOKEN")
    id = "shellrecharge_community_uk"
    # https://www.shell.co.uk/electric-vehicle-charging/public-charge-point-regulations.html


class CommunityByShellRechargeUkOcpiRealtimeDataSource(
    BaseEcoMovementUkOcpiRealtimeDataSource
):
    token = os.environ.get("SHELLRECHARGE_COMMUNITY_UK_ECOMOVEMENT_TOKEN")
    id = "shellrecharge_community_uk_realtime"
    locations_data_source = "shellrecharge_community_uk"
    # https://www.shell.co.uk/electric-vehicle-charging/public-charge-point-regulations.html


class EvyeUkOcpiDataSource(BaseEcoMovementUkOcpiDataSource):
    token = os.environ.get("EVYE_UK_ECOMOVEMENT_TOKEN")
    id = "evye_uk"
    # https://evyve.co.uk/ -> PCPR Open Data request


class EvyeUkOcpiRealtimeDataSource(BaseEcoMovementUkOcpiRealtimeDataSource):
    token = os.environ.get("EVYE_UK_ECOMOVEMENT_TOKEN")
    id = "evye_uk_realtime"
    locations_data_source = "evye_uk"
    # https://evyve.co.uk/ -> PCPR Open Data request


class SourceEvUkOcpiDataSource(BaseEcoMovementUkOcpiDataSource):
    token = os.environ.get("SOURCE_EV_UK_ECOMOVEMENT_TOKEN")
    id = "source_ev_uk"
    # https://source-ev.com/legal/request-compliance-data


class SourceEvUkOcpiRealtimeDataSource(BaseEcoMovementUkOcpiRealtimeDataSource):
    token = os.environ.get("SOURCE_EV_UK_ECOMOVEMENT_TOKEN")
    id = "source_ev_uk_realtime"
    locations_data_source = "source_ev_uk"
    # https://source-ev.com/legal/request-compliance-data


class ChargePointUkOcpiDataSource(BaseEcoMovementUkOcpiDataSource):
    token = os.environ.get("CHARGEPOINT_UK_ECOMOVEMENT_TOKEN")
    id = "chargepoint_uk"
    # https://www.chargepoint.com/en-gb/blog/navigating-uk-public-charging-regulations-guide-charge-point-operators


class ChargePointUkOcpiRealtimeDataSource(BaseEcoMovementUkOcpiRealtimeDataSource):
    token = os.environ.get("CHARGEPOINT_UK_ECOMOVEMENT_TOKEN")
    id = "chargepoint_uk_realtime"
    locations_data_source = "chargepoint_uk"
    # https://www.chargepoint.com/en-gb/blog/navigating-uk-public-charging-regulations-guide-charge-point-operators


class EvPointUkOcpiDataSource(BaseEcoMovementUkOcpiDataSource):
    token = os.environ.get("EV_POINT_UK_ECOMOVEMENT_TOKEN")
    id = "ev_point_uk"
    # https://www.chargepoint.com/en-gb/blog/navigating-uk-public-charging-regulations-guide-charge-point-operators


class EvPointUkOcpiRealtimeDataSource(BaseEcoMovementUkOcpiRealtimeDataSource):
    token = os.environ.get("EV_POINT_UK_ECOMOVEMENT_TOKEN")
    id = "ev_point_uk_realtime"
    locations_data_source = "ev_point_uk"
    # https://www.chargepoint.com/en-gb/blog/navigating-uk-public-charging-regulations-guide-charge-point-operators


class LidlUkOcpiDataSource(BaseEcoMovementUkOcpiDataSource):
    token = os.environ.get("LIDL_UK_ECOMOVEMENT_TOKEN")
    id = "lidl_uk"
    # https://www.chargepoint.com/en-gb/blog/navigating-uk-public-charging-regulations-guide-charge-point-operators


class LidlUkOcpiRealtimeDataSource(BaseEcoMovementUkOcpiRealtimeDataSource):
    token = os.environ.get("LIDL_UK_ECOMOVEMENT_TOKEN")
    id = "lidl_uk_realtime"
    locations_data_source = "lidl_uk"
    # https://www.chargepoint.com/en-gb/blog/navigating-uk-public-charging-regulations-guide-charge-point-operators


class RawChargingUkOcpiDataSource(BaseEcoMovementUkOcpiDataSource):
    token = os.environ.get("RAW_CHARGING_UK_ECOMOVEMENT_TOKEN")
    id = "raw_charging_uk"
    # https://www.chargepoint.com/en-gb/blog/navigating-uk-public-charging-regulations-guide-charge-point-operators


class RawChargingUkOcpiRealtimeDataSource(BaseEcoMovementUkOcpiRealtimeDataSource):
    token = os.environ.get("RAW_CHARGING_UK_ECOMOVEMENT_TOKEN")
    id = "raw_charging_uk_realtime"
    locations_data_source = "raw_charging_uk"
    # https://www.chargepoint.com/en-gb/blog/navigating-uk-public-charging-regulations-guide-charge-point-operators


class PlugNGoUkOcpiDataSource(BaseEcoMovementUkOcpiDataSource):
    token = os.environ.get("PLUG_N_GO_UK_ECOMOVEMENT_TOKEN")
    id = "plug_n_go_uk"
    # https://plug-n-go.com/ -> PCPR Data requests


class PlugNGoUkOcpiRealtimeDataSource(BaseEcoMovementUkOcpiRealtimeDataSource):
    token = os.environ.get("PLUG_N_GO_UK_ECOMOVEMENT_TOKEN")
    id = "plug_n_go_uk_realtime"
    locations_data_source = "plug_n_go_uk"
    # https://plug-n-go.com/ -> PCPR Data requests


class AllegoUkOcpiDataSource(BaseEcoMovementUkOcpiDataSource):
    token = os.environ.get("ALLEGO_UK_ECOMOVEMENT_TOKEN")
    id = "allego_uk"
    # ttps://www.allego.eu/charge-point-data/


class AllegoUkOcpiRealtimeDataSource(BaseEcoMovementUkOcpiRealtimeDataSource):
    token = os.environ.get("ALLEGO_UK_ECOMOVEMENT_TOKEN")
    id = "allego_uk_realtime"
    locations_data_source = "allego_uk"
    # ttps://www.allego.eu/charge-point-data/


class ChargyUkOcpiDataSource(BaseOcpiDataSource):
    locations_url = "https://char.gy/open-ocpi/locations"
    tariffs_url = "https://char.gy/open-ocpi/tariffs/GB/CGY"
    license_attribution = "char.gy Ltd"
    # https://help.char.gy/support/solutions/articles/77000576948-public-charge-point-regulations-2023

    supported_data_types = [DataType.STATIC]
    supported_update_methods = [UpdateMethod.PULL]
    id = "chargy_uk"

    def get_locations_data(self):
        return json.loads(requests.get(self.locations_url).text)["data"]


class MfgUkOcpiDataSource(BaseOcpiDataSource):
    locations_url = "https://opendata.motorfuelgroup.net/locations"
    tariffs_url = "https://opendata.motorfuelgroup.net/tariffs"

    supported_data_types = [DataType.STATIC, DataType.DYNAMIC, DataType.PRICING]
    id = "mfg_uk"
    license_attribution = "Motor Fuel Limited"
    # https://www.motorfuelgroup.com/ev-power/ -> Open data

    def get_locations_data(self):
        response = requests.get(self.locations_url)
        response.raise_for_status()
        return json.loads(response.text)["data"]


class GeniepointUkOcpiDataSource(BaseOcpiDataSource):
    locations_url = "https://opendata.geniepoint.co.uk/locations"
    tariffs_url = "https://opendata.geniepoint.co.uk/tariffs"

    supported_data_types = [DataType.STATIC, DataType.DYNAMIC, DataType.PRICING]
    id = "geniepoint_uk"
    license_attribution = "GeniePoint"
    # https://www.equans.co.uk/drivers-geniepoint/open-data

    def get_locations_data(self):
        response = requests.get(self.locations_url)
        response.raise_for_status()
        return json.loads(response.text)["data"]


class ClenergyUkOcpiDataSource(BaseOcpiDataSource):
    locations_url = "https://api.clenergy.online/development/pcpr/locations"
    tariffs_url = "https://api.clenergy.online/development/pcpr/tariffs"

    supported_data_types = [DataType.STATIC, DataType.DYNAMIC, DataType.PRICING]
    id = "clenergy_uk"
    license_attribution = "Clenergy EV Ltd."
    # https://www.clenergy-ev.com/open-data/

    def get_locations_data(self):
        response = requests.get(self.locations_url)
        response.raise_for_status()
        return json.loads(response.text)["data"]


class GoZeroUkOcpiDataSource(BaseOcpiDataSource):
    locations_url = "https://cpo-api.gozerocharge.com/api/v1/ocpi/2.2.1/locations"
    tariffs_url = "https://cpo-api.gozerocharge.com/api/v1/ocpi/2.2.1/tariffs"

    supported_data_types = [DataType.STATIC, DataType.DYNAMIC]
    id = "gozero_uk"
    license_attribution = "Go Zero Ltd."
    # https://domestic.gozerocharge.com/public-charge-point-open-data/

    def get_locations_data(self):
        response = requests.get(self.locations_url)
        response.raise_for_status()
        return json.loads(response.text)["data"]


class FastnedUkOcpiDataSource(BaseOcpiDataSource):
    locations_url = (
        "https://uk-public.api.fastned.nl/uk-public/ocpi/cpo/2.2.1/locations"
    )
    tariffs_url = "https://uk-public.api.fastned.nl/uk-public/ocpi/cpo/2.2.1/tariffs"
    api_key = os.environ.get("FASTNED_UK_API_KEY")
    supported_data_types = [DataType.STATIC, DataType.DYNAMIC, DataType.PRICING]
    id = "fastned_uk"
    license_attribution = "Fastned UK Ltd."
    # https://www.fastnedcharging.com/en-gb/uk-open-data

    def get_locations_data(self):
        response = requests.get(
            self.locations_url,
            headers={"x-api-key": self.api_key},
        )
        response.raise_for_status()
        return json.loads(response.text)["data"]

    def get_tariffs_data(self):
        response = requests.get(
            self.tariffs_url,
            headers={"x-api-key": self.api_key},
        )
        response.raise_for_status()
        return json.loads(response.text)["data"]


class OspreyUkOcpiDataSource(BaseOcpiDataSource):
    locations_url = "https://apigw.ospreycharging.co.uk/portal/backend/opendata/ocpi221"

    username = os.environ.get("OSPREY_UK_USERNAME")
    password = os.environ.get("OSPREY_UK_PASSWORD")
    supported_data_types = [DataType.STATIC, DataType.DYNAMIC]
    id = "osprey_uk"
    license_attribution = "Osprey Charging Network Ltd"
    # support@ospreycharging.co.uk

    def get_locations_data(self):
        response = requests.get(
            self.locations_url,
            auth=HTTPBasicAuth(self.username, self.password),
        )
        response.raise_for_status()
        return json.loads(response.text)["locations"]


class MerUkOcpiDataSource(BaseOcpiDataSource):
    url = "https://uk.mer.eco/wp-json/ozev/v1/data"

    supported_data_types = [DataType.STATIC, DataType.DYNAMIC]
    id = "mer_uk"
    license_attribution = "Mer UK"
    # https://uk.mer.eco/live-charge-point-data/

    def get_locations_data(self):
        response = requests.get(self.url)
        response.raise_for_status()
        return json.loads(response.text)["data"]["locations"]["data"]


class ScottishPowerUkOcpiDataSource(BaseOcpiDataSource):
    locations_url = (
        "https://api.fuuse.io/opendata/e11a667d-c56a-468f-b8d3-a50b41628292/location"
    )
    tariffs_url = (
        "https://api.fuuse.io/opendata/e11a667d-c56a-468f-b8d3-a50b41628292/tariff"
    )

    supported_data_types = [DataType.STATIC, DataType.DYNAMIC, DataType.PRICING]
    id = "scottish_power_uk"
    license_attribution = "ScottishPower Energy Retail Limited"
    ignore_evseids = True
    # https://www.scottishpower.co.uk/blog/public-ev-charging

    def get_locations_data(self):
        response = get_with_rate_limit_retry(self.locations_url)
        response.raise_for_status()
        return json.loads(response.text)["data"]


class GridserveUkOcpiDataSource(BaseOcpiDataSource):
    locations_url = "https://api.gridserve.com/ocpi/v1/locations"
    tariffs_url = "https://api.gridserve.com/ocpi/v1/tariffs"

    api_key = os.environ.get("GRIDSERVE_UK_API_KEY")

    supported_data_types = [DataType.STATIC, DataType.DYNAMIC, DataType.PRICING]
    id = "gridserve_uk"
    license_attribution = "GRIDSERVE"
    uid_as_evseid = True
    # https://www.gridserve.com/open-data/

    def get_locations_data(self):
        return self._get(self.locations_url)

    def get_tariffs_data(self):
        return self._get(self.tariffs_url)

    def _get(self, url: str):
        response = requests.get(url, headers={"ec-subscription-key": self.api_key})
        response.raise_for_status()
        return json.loads(response.text)


class UrbanFoxUkOcpiDataSource(BaseOcpiDataSource):
    locations_url = "https://api.urbanfox.network/api/opendata/locations"
    tariffs_url = "https://api.urbanfox.network/api/opendata/tariffs"

    supported_data_types = [DataType.STATIC, DataType.DYNAMIC, DataType.PRICING]
    id = "urban_fox_uk"
    license_attribution = "Urban Fox Networks (UK) Ltd."
    # https://urbanfox.network/public-charge-point-regulations-data-access/

    def get_locations_data(self):
        response = requests.get(self.locations_url)
        response.raise_for_status()
        return json.loads(response.text)["data"]


class LithuaniaOcpiDataSource(BaseOcpiDataSource):
    id = "lithuania"
    supported_data_types = [DataType.STATIC, DataType.DYNAMIC, DataType.PRICING]
    locations_url = "https://ev.vialietuva.lt/ocpi/2.3.0/locations"
    tariffs_url = "https://ev.vialietuva.lt/ocpi/2.3.0/tariffs"
    license_attribution = "Via Lietuva, CC-BY 4.0"
    ignore_evseids = (
        True  # EVSEIDs given here are not actual EVSEIDs with valid operator IDs
    )
    # https://ev.vialietuva.lt/en/data-provision

    def get_locations_data(self):
        response = requests.get(self.locations_url)
        response.raise_for_status()
        return json.loads(response.text)["data"]


class RoadBelgiumOcpiDataSource(BaseOcpiDataSource):
    id = "road_belgium"
    supported_data_types = [DataType.STATIC, DataType.DYNAMIC]
    locations_url = "https://roaming.road.io/files/9ef09c78-2666-418a-aa45-4f2261e2e305/locations.json?force=true"
    license_attribution = "Road"
    # https://transportdata.be/en/dataset/road-public-charging-network

    def get_locations_data(self):
        response = requests.get(self.locations_url)
        response.raise_for_status()
        return json.loads(response.text)


class TeslaBelgiumOcpiDataSource(BaseOcpiDataSource):
    id = "tesla_belgium"
    license_attribution = "Tesla Belgium BV"
    locations_url = "https://charging-roaming-data.tesla.com/ocpi/cpo/2.2.1/locations"
    token = os.environ.get("TESLA_BELGIUM_TOKEN")
    supported_data_types = [DataType.STATIC, DataType.DYNAMIC]
    # https://transportdata.be/en/dataset/tesla-api

    def get_locations_data(self):
        response = requests.get(
            self.locations_url,
            headers={"Authorization": f"Token {self.token}"},
        )
        response.raise_for_status()
        return json.loads(response.text)["data"]


class TeslaUkOcpiDataSource(BaseOcpiConnectionDataSource):
    id = "tesla_uk"
    license_attribution = "Tesla, Inc."
    # https://developer.tesla.com/docs/charging/roaming


class InstavoltUkOcpiDataSource(BaseOcpiConnectionDataSource):
    id = "instavolt_uk"
    license_attribution = "Instavolt Ltd., Open Government Licence"
    is_credentials_sender = True
    party_id = os.environ.get("INSTAVOLT_UK_OCPI_PARTY_ID")
    extra_auth_header = "x-api-key"
    supported_update_methods = [UpdateMethod.PULL]
    supported_data_types = [DataType.STATIC]
    # https://instavolt.co.uk/public-charge-point-regulation-data/
    # limited to 96 API calls per 24 hours, therefore realtime data is not useful
    # TODO: nonstandard: sends tariff information as part of locations data
