import datetime
import enum
import logging
from collections.abc import Iterable
from decimal import Decimal
from math import sqrt

from django.contrib.gis.geos import Point
from django.core.exceptions import ValidationError
from django.utils.timezone import localdate
from ninja import Schema
from pydantic import field_validator
from pytz import timezone

from evmap_backend import settings
from evmap_backend.chargers.fields import normalize_evseid, validate_evseid
from evmap_backend.chargers.models import Chargepoint, ChargingSite, Connector, Network
from evmap_backend.data_sources.sync import (
    ChargepointItem,
    ChargingSiteItem,
    RealtimeStatusItem,
)
from evmap_backend.helpers.database import none_to_blank
from evmap_backend.pricing.fields import days_to_bits
from evmap_backend.pricing.models import PriceComponent, Tariff
from evmap_backend.realtime.models import CurrentStatus

# OCPI spec: https://evroaming.org/wp-content/uploads/2025/02/OCPI-2.3.0.pdf

logger = logging.getLogger(__name__)


class OcpiResponse[DataT](Schema):
    data: DataT
    status_code: int
    status_message: str
    timestamp: datetime.datetime


class OcpiVersion(Schema):
    version: str
    url: str


class OcpiEndpoint(Schema):
    identifier: str
    role: str
    url: str


class OcpiVersionDetail(Schema):
    version: str
    endpoints: list[OcpiEndpoint]


class OcpiImage(Schema):
    url: str
    thumbnail: str = None
    category: str
    type: str
    width: int = None
    height: int = None


class OcpiBusinessDetails(Schema):
    name: str
    website: str | None = None
    logo: OcpiImage | None = None


class OcpiCredentialsRole(Schema):
    role: str
    party_id: str
    country_code: str
    business_details: OcpiBusinessDetails


class OcpiCredentials22(Schema):
    token: str
    url: str
    hub_party_id: str | None = None
    roles: list[OcpiCredentialsRole]


class OcpiCredentials21(Schema):
    token: str
    url: str
    business_details: OcpiBusinessDetails
    party_id: str
    country_code: str


def build_ocpi_credentials(
    ocpi_version: str,
    token: str,
    role: str,
    party_id: str,
    country_code: str,
    business_name: str,
) -> OcpiCredentials22 | OcpiCredentials21:
    url = settings.SITE_URL + "/ocpi/versions"
    if ocpi_version >= "2.2":
        return OcpiCredentials22(
            token=token,
            url=url,
            roles=[
                OcpiCredentialsRole(
                    role=role,
                    party_id=party_id,
                    country_code=country_code,
                    business_details=OcpiBusinessDetails(name=business_name),
                )
            ],
        )
    else:
        return OcpiCredentials21(
            token=token,
            url=url,
            party_id=party_id,
            country_code=country_code,
            business_details=OcpiBusinessDetails(name=business_name),
        )


class OcpiConnector(Schema):
    class ConnectorType(enum.StrEnum):
        CHADEMO = "CHADEMO"
        CHAOJI = "CHAOJI"  # The ChaoJi connector. The new generation charging connector, harmonized between CHAdeMO and GB/T. DC
        DOMESTIC_A = "DOMESTIC_A"
        DOMESTIC_B = "DOMESTIC_B"
        DOMESTIC_C = "DOMESTIC_C"
        DOMESTIC_D = "DOMESTIC_D"
        DOMESTIC_E = "DOMESTIC_E"
        DOMESTIC_F = "DOMESTIC_F"
        DOMESTIC_G = "DOMESTIC_G"
        DOMESTIC_H = "DOMESTIC_H"
        DOMESTIC_I = "DOMESTIC_I"
        DOMESTIC_J = "DOMESTIC_J"
        DOMESTIC_K = "DOMESTIC_K"
        DOMESTIC_L = "DOMESTIC_L"
        DOMESTIC_M = "DOMESTIC_M"
        DOMESTIC_N = "DOMESTIC_N"
        DOMESTIC_O = "DOMESTIC_O"
        GBT_AC = "GBT_AC"
        GBT_DC = "GBT_DC"
        IEC_60309_2_SINGLE_16 = "IEC_60309_2_single_16"  # CEE blue 16A
        IEC_60309_2_THREE_16 = "IEC_60309_2_three_16"  # CEE red 16A
        IEC_60309_2_THREE_32 = "IEC_60309_2_three_32"  # CEE red 32A
        IEC_60309_2_THREE_64 = "IEC_60309_2_three_64"  # CEE red 63A
        IEC_62196_T1 = "IEC_62196_T1"  # Type 1
        IEC_62196_T1_COMBO = "IEC_62196_T1_COMBO"  # CCS Type 1
        IEC_62196_T2 = "IEC_62196_T2"  # Type 2
        IEC_62196_T2_COMBO = "IEC_62196_T2_COMBO"  # CCS Type 2
        IEC_62196_T3A = "IEC_62196_T3A"  # Type 3A
        IEC_62196_T3C = "IEC_62196_T3C"  # Type 3C
        MCS = (
            "MCS"  # The MegaWatt Charging System (MCS) connector as developed by CharIN
        )
        NEMA_5_20 = "NEMA_5_20"
        NEMA_6_30 = "NEMA_6_30"
        NEMA_6_50 = "NEMA_6_50"
        NEMA_10_30 = "NEMA_10_30"
        NEMA_10_50 = "NEMA_10_50"
        NEMA_14_30 = "NEMA_14_30"
        NEMA_14_50 = "NEMA_14_50"
        PANTOGRAPH_BOTTOM_UP = "PANTOGRAPH_BOTTOM_UP"  # On-board Bottom-up-Pantograph typically for bus charging
        PANTOGRAPH_TOP_DOWN = "PANTOGRAPH_TOP_DOWN"  # Off-board Top-down-Pantograph typically for bus charging
        SAE_J3400 = "SAE_J3400"  # SAE J3400, also known as North American Charging Standard (NACS), developed by Tesla, Inc in 2021.
        TESLA_R = "TESLA_R"  # Tesla Connector "Roadster"-type (round, 4 pin)
        TESLA_S = "TESLA_S"  # Tesla Connector "Model-S"-type (oval, 5 pin). Mechanically compatible with SAE J3400 but uses CAN bus for communication instead of power line communication.
        UNKNOWN = "UNKNOWN"

        @classmethod
        def _missing_(cls, key):
            return cls.UNKNOWN

    class ConnectorFormat(enum.StrEnum):
        SOCKET = "SOCKET"
        CABLE = "CABLE"

    class PowerType(enum.StrEnum):
        AC_1_PHASE = "AC_1_PHASE"
        AC_2_PHASE = "AC_2_PHASE"
        AC_2_PHASE_SPLIT = "AC_2_PHASE_SPLIT"
        AC_3_PHASE = "AC_3_PHASE"
        DC = "DC"
        UNKNOWN = "UNKNOWN"

        @classmethod
        def _missing_(cls, key):
            return cls.UNKNOWN

    id: str | int
    standard: ConnectorType
    format: ConnectorFormat | None = None
    max_voltage: int | None = None
    max_amperage: int | None = None
    voltage: int | None = None
    amperage: int | None = None
    power_type: PowerType | None = None
    max_electric_power: int | None = None

    tariff_ids: list[str] | None = None
    tariff_id: str | None = None  # OCPI 2.1.1

    last_updated: datetime.datetime

    def get_tariff_ids(self) -> list[str]:
        if self.tariff_ids:
            return self.tariff_ids
        if self.tariff_id:
            return [self.tariff_id]
        return []

    def max_power(self) -> int:
        if self.max_electric_power is not None:
            return self.max_electric_power

        match self.power_type:
            case OcpiConnector.PowerType.AC_3_PHASE:
                power_factor = sqrt(3)
            case OcpiConnector.PowerType.AC_1_PHASE | OcpiConnector.PowerType.DC:
                power_factor = 1
            case None:
                return 0
            case _:
                raise NotImplementedError(
                    "power calculation for 2 phases not implemented"
                )

        voltage = self.max_voltage or self.voltage
        amperage = self.max_amperage or self.amperage
        if voltage is None or amperage is None:
            # e.g. max_amperage given as 0 without a fallback value
            return 0
        return voltage * amperage * power_factor

    def convert(self) -> Connector:
        return Connector(
            id_from_source=str(self.id),
            connector_type=connector_mapping[self.standard],
            connector_format=format_mapping[self.format] if self.format else "",
            max_power=self.max_power(),
        )


connector_mapping = {
    OcpiConnector.ConnectorType.CHADEMO: Connector.ConnectorTypes.CHADEMO,
    OcpiConnector.ConnectorType.DOMESTIC_A: Connector.ConnectorTypes.DOMESTIC_A,
    OcpiConnector.ConnectorType.DOMESTIC_B: Connector.ConnectorTypes.DOMESTIC_B,
    OcpiConnector.ConnectorType.DOMESTIC_C: Connector.ConnectorTypes.DOMESTIC_C,
    OcpiConnector.ConnectorType.DOMESTIC_D: Connector.ConnectorTypes.DOMESTIC_D,
    OcpiConnector.ConnectorType.DOMESTIC_E: Connector.ConnectorTypes.DOMESTIC_E,
    OcpiConnector.ConnectorType.DOMESTIC_F: Connector.ConnectorTypes.SCHUKO,
    OcpiConnector.ConnectorType.DOMESTIC_G: Connector.ConnectorTypes.DOMESTIC_G,
    OcpiConnector.ConnectorType.DOMESTIC_H: Connector.ConnectorTypes.DOMESTIC_H,
    OcpiConnector.ConnectorType.DOMESTIC_I: Connector.ConnectorTypes.DOMESTIC_I,
    OcpiConnector.ConnectorType.DOMESTIC_J: Connector.ConnectorTypes.DOMESTIC_J,
    OcpiConnector.ConnectorType.DOMESTIC_K: Connector.ConnectorTypes.DOMESTIC_K,
    OcpiConnector.ConnectorType.DOMESTIC_L: Connector.ConnectorTypes.DOMESTIC_L,
    OcpiConnector.ConnectorType.DOMESTIC_M: Connector.ConnectorTypes.DOMESTIC_M,
    OcpiConnector.ConnectorType.DOMESTIC_N: Connector.ConnectorTypes.DOMESTIC_N,
    OcpiConnector.ConnectorType.DOMESTIC_O: Connector.ConnectorTypes.DOMESTIC_O,
    OcpiConnector.ConnectorType.IEC_60309_2_SINGLE_16: Connector.ConnectorTypes.CEE_SINGLE_16,
    OcpiConnector.ConnectorType.IEC_60309_2_THREE_16: Connector.ConnectorTypes.CEE_THREE_16,
    OcpiConnector.ConnectorType.IEC_60309_2_THREE_32: Connector.ConnectorTypes.CEE_THREE_32,
    OcpiConnector.ConnectorType.IEC_60309_2_THREE_64: Connector.ConnectorTypes.CEE_THREE_64,
    OcpiConnector.ConnectorType.IEC_62196_T1: Connector.ConnectorTypes.TYPE_1,
    OcpiConnector.ConnectorType.IEC_62196_T1_COMBO: Connector.ConnectorTypes.CCS_TYPE_1,
    OcpiConnector.ConnectorType.IEC_62196_T2: Connector.ConnectorTypes.TYPE_2,
    OcpiConnector.ConnectorType.IEC_62196_T2_COMBO: Connector.ConnectorTypes.CCS_TYPE_2,
    OcpiConnector.ConnectorType.IEC_62196_T3A: Connector.ConnectorTypes.TYPE_3A,
    OcpiConnector.ConnectorType.IEC_62196_T3C: Connector.ConnectorTypes.TYPE_3C,
    OcpiConnector.ConnectorType.SAE_J3400: Connector.ConnectorTypes.NACS,
    OcpiConnector.ConnectorType.TESLA_S: Connector.ConnectorTypes.NACS,
    OcpiConnector.ConnectorType.TESLA_R: Connector.ConnectorTypes.TESLA_ROADSTER_HPC,
    OcpiConnector.ConnectorType.UNKNOWN: Connector.ConnectorTypes.OTHER,
}

format_mapping = {
    OcpiConnector.ConnectorFormat.SOCKET: Connector.ConnectorFormats.SOCKET,
    OcpiConnector.ConnectorFormat.CABLE: Connector.ConnectorFormats.CABLE,
}


class OcpiEvse(Schema):
    class OcpiEvseStatus(enum.StrEnum):
        AVAILABLE = "AVAILABLE"
        BLOCKED = "BLOCKED"
        CHARGING = "CHARGING"
        INOPERATIVE = "INOPERATIVE"
        OUTOFORDER = "OUTOFORDER"
        PLANNED = "PLANNED"
        REMOVED = "REMOVED"
        RESERVED = "RESERVED"
        UNKNOWN = "UNKNOWN"

        @classmethod
        def _missing_(cls, value):
            return cls.UNKNOWN

    uid: str | int
    evse_id: str | None = None
    physical_reference: str | None = None
    status: OcpiEvseStatus
    # TODO: status_schedule
    connectors: list[OcpiConnector] | None = None

    last_updated: datetime.datetime

    def convert(
        self, ignore_evseid: bool = False, uid_as_evseid: bool = False
    ) -> Chargepoint:
        return Chargepoint(
            id_from_source=str(self.uid),
            evseid=none_to_blank(self.get_evseid(ignore_evseid, uid_as_evseid)),
            physical_reference=none_to_blank(self.physical_reference),
        )

    def convert_status(
        self,
        data_source: str,
        license_attribution: str,
        license_attribution_link: str | None = None,
        time_zone: str | None = None,
    ) -> CurrentStatus:
        return CurrentStatus(
            status=status_mapping[self.status],
            timestamp=(
                timezone(time_zone).localize(self.last_updated)
                if time_zone is not None and self.last_updated.tzinfo is None
                else self.last_updated
            ),
            data_source=data_source,
            license_attribution=license_attribution,
            license_attribution_link=(
                license_attribution_link if license_attribution_link is not None else ""
            ),
        )

    def get_evseid(
        self, ignore_evseids: bool = False, uid_as_evseid: bool = False
    ) -> str | None:
        if self.evse_id is not None and not ignore_evseids:
            try:
                validate_evseid(self.evse_id)
                return normalize_evseid(self.evse_id)
            except ValidationError:
                return None
        elif uid_as_evseid:
            try:
                id = normalize_evseid(self.uid)
                validate_evseid(id)
                return id
            except ValidationError:
                return None
        else:
            return None


INVALID_STATUSES = [OcpiEvse.OcpiEvseStatus.REMOVED, OcpiEvse.OcpiEvseStatus.PLANNED]


class PatchOcpiEvse(Schema):
    status: OcpiEvse.OcpiEvseStatus
    last_updated: datetime.datetime


status_mapping = {
    OcpiEvse.OcpiEvseStatus.AVAILABLE: CurrentStatus.Status.AVAILABLE,
    OcpiEvse.OcpiEvseStatus.BLOCKED: CurrentStatus.Status.BLOCKED,
    OcpiEvse.OcpiEvseStatus.CHARGING: CurrentStatus.Status.CHARGING,
    OcpiEvse.OcpiEvseStatus.INOPERATIVE: CurrentStatus.Status.INOPERATIVE,
    OcpiEvse.OcpiEvseStatus.OUTOFORDER: CurrentStatus.Status.OUTOFORDER,
    OcpiEvse.OcpiEvseStatus.PLANNED: CurrentStatus.Status.PLANNED,
    OcpiEvse.OcpiEvseStatus.REMOVED: CurrentStatus.Status.REMOVED,
    OcpiEvse.OcpiEvseStatus.RESERVED: CurrentStatus.Status.RESERVED,
    OcpiEvse.OcpiEvseStatus.UNKNOWN: CurrentStatus.Status.UNKNOWN,
}


class GeoLocation(Schema):
    longitude: float
    latitude: float


class OcpiOperator(Schema):
    name: str


class OcpiLocation(Schema):
    id: str | int
    country: str | None = None
    country_code: str | None = None
    party_id: str | None = None
    name: str | None = None
    address: str | None = None
    city: str | None = None
    postal_code: str | None = None
    state: str | None = None
    coordinates: GeoLocation | None = None
    evses: list[OcpiEvse] | None = None
    operator: OcpiOperator | None = None
    suboperator: OcpiOperator | None = None
    time_zone: str | None = None

    # TODO: opening_times

    last_updated: datetime.datetime

    def convert(
        self,
        data_source: str,
        license_attribution: str,
        license_attribution_link: str | None = None,
        with_status: bool = False,
        ignore_evseids: bool = False,
        uid_as_evseid: bool = False,
    ) -> ChargingSiteItem:
        evse_id = next(
            (
                evse.get_evseid(ignore_evseids, uid_as_evseid)
                for evse in self.evses
                if evse.get_evseid(ignore_evseids, uid_as_evseid)
            ),
            None,
        )
        if evse_id:
            operator_id = normalize_evseid(evse_id)[:5]
            network, _ = Network.get_or_create(
                evse_operator_id=none_to_blank(operator_id),
                defaults={
                    "name": none_to_blank(
                        self.operator.name if self.operator is not None else None
                    )
                },
            )
        else:
            network = None

        site = ChargingSite(
            data_source=data_source,
            license_attribution=license_attribution,
            license_attribution_link=(
                license_attribution_link if license_attribution_link is not None else ""
            ),
            id_from_source=str(self.id),
            name=none_to_blank(self.name if self.name is not None else self.address),
            location=Point(self.coordinates.longitude, self.coordinates.latitude),
            network=network,
            operator=(
                none_to_blank(self.suboperator.name)
                if self.suboperator is not None
                else ""
            ),
            street=none_to_blank(self.address),
            zipcode=none_to_blank(self.postal_code),
            city=none_to_blank(self.city),
            country=self.country if self.country is not None else self.country_code,
        )
        chargepoints = []
        for evse in self.evses:
            if evse.connectors is not None and evse.status not in INVALID_STATUSES:
                con_ids = set()
                connectors = []
                for con in evse.connectors:
                    if con.id in con_ids:
                        logger.warning(
                            "Duplicate connector ID %s for EVSE %s",
                            con.id,
                            evse.get_evseid(ignore_evseids, uid_as_evseid),
                        )
                        continue
                    con_ids.add(con.id)
                    connectors.append(con.convert())
                status = (
                    evse.convert_status(
                        data_source,
                        license_attribution,
                        license_attribution_link,
                        self.time_zone,
                    )
                    if with_status
                    else None
                )
                chargepoints.append(
                    ChargepointItem(
                        evse.convert(ignore_evseids, uid_as_evseid), connectors, status
                    )
                )
        return ChargingSiteItem(site, chargepoints)

    def tariff_references(self) -> Iterable[tuple[str, str]]:
        """(evse_uid, tariff_id) pairs for all EVSEs that are included in convert()"""
        for evse in self.evses or []:
            if evse.connectors is None or evse.status in INVALID_STATUSES:
                continue
            for con in evse.connectors:
                for tariff_id in con.get_tariff_ids():
                    yield str(evse.uid), tariff_id

    def is_valid(self):
        return self.evses is not None and any(
            evse.status != OcpiEvse.OcpiEvseStatus.REMOVED for evse in self.evses
        )

    def convert_status(
        self,
        data_source: str,
        license_attribution: str,
        license_attribution_link: str | None = None,
    ) -> Iterable[RealtimeStatusItem]:
        for evse in self.evses:
            yield RealtimeStatusItem(
                site_id_from_source=self.id,
                chargepoint_id_from_source=evse.uid,
                status=evse.convert_status(
                    data_source,
                    license_attribution,
                    license_attribution_link,
                    self.time_zone,
                ),
            )


class OcpiDisplayText(Schema):
    language: str | None = None
    text: str


class OcpiPriceComponent(Schema):
    # our PriceComponentType uses the same values as OCPI
    type: PriceComponent.PriceComponentType
    price: Decimal  # excl. VAT unless the tariff says otherwise (OCPI 2.3 tax_included)
    vat: Decimal | None = None
    step_size: int = 1

    def convert(
        self,
        order: int,
        restrictions: "OcpiTariffRestrictions | None",
        tax_included: bool,
    ) -> PriceComponent:
        price = self.price
        if self.type in (
            PriceComponent.PriceComponentType.TIME,
            PriceComponent.PriceComponentType.PARKING_TIME,
        ):
            # OCPI time prices are per hour, ours are per minute
            price = price / 60
        component = PriceComponent(
            type=self.type,
            order=order,
            price=price.quantize(Decimal("1e-8")),
            tax_included=tax_included,
            tax_rate=self.vat.quantize(Decimal("0.01"))
            if self.vat is not None
            else None,
            step_size=self.step_size,
        )
        if restrictions is not None:
            restrictions.apply(component)
        return component


class OcpiDayOfWeek(enum.StrEnum):
    MONDAY = "MONDAY"
    TUESDAY = "TUESDAY"
    WEDNESDAY = "WEDNESDAY"
    THURSDAY = "THURSDAY"
    FRIDAY = "FRIDAY"
    SATURDAY = "SATURDAY"
    SUNDAY = "SUNDAY"


class OcpiTariffRestrictions(Schema):
    start_time: datetime.time | None = None
    end_time: datetime.time | None = None
    start_date: datetime.date | None = None
    end_date: datetime.date | None = None
    min_kwh: float | None = None
    max_kwh: float | None = None
    min_current: float | None = None
    max_current: float | None = None
    min_power: float | None = None  # kW
    max_power: float | None = None  # kW
    min_duration: int | None = None  # seconds
    max_duration: int | None = None  # seconds
    day_of_week: list[OcpiDayOfWeek] | None = None
    reservation: str | None = None

    @field_validator("start_time", "end_time", mode="before")
    @classmethod
    def _midnight(cls, value):
        # "24:00" is sometimes used for the end of the day
        if isinstance(value, str) and value.startswith("24:00"):
            return "00:00"
        return value

    @field_validator("min_kwh", "min_power", "min_duration", mode="after")
    @classmethod
    def _zero_minimum(cls, value):
        # a minimum of 0 is no restriction
        return value or None

    @field_validator("day_of_week", mode="after")
    @classmethod
    def _all_days(cls, value):
        # all days is no restriction
        return None if value is not None and len(set(value)) == 7 else value or None

    def is_applicable(self, today: datetime.date) -> bool:
        """Whether this element can still apply and is supported by our model"""
        return (
            self.reservation is None
            and self.min_current is None
            and self.max_current is None
            # end_date is exclusive
            and (self.end_date is None or self.end_date > today)
        )

    def is_unrestricted(self, today: datetime.date) -> bool:
        """Whether this element currently applies to every charging session"""
        return (
            self.start_time is None
            and self.end_time is None
            and (self.start_date is None or self.start_date <= today)
            and self.end_date is None
            and self.min_kwh is None
            and self.max_kwh is None
            and self.min_power is None
            and self.max_power is None
            and self.min_duration is None
            and self.max_duration is None
            and self.day_of_week is None
        )

    def apply(self, component: PriceComponent):
        def scaled(value, factor):
            return value * factor if value is not None else None

        component.time_start = self.start_time
        component.time_end = self.end_time
        component.date_start = self.start_date
        component.date_end = self.end_date
        component.min_energy = scaled(self.min_kwh, 1000)
        component.max_energy = scaled(self.max_kwh, 1000)
        component.min_power = scaled(self.min_power, 1000)
        component.max_power = scaled(self.max_power, 1000)
        component.min_duration = self.min_duration
        component.max_duration = self.max_duration
        if self.day_of_week:
            component.day_of_week = days_to_bits(
                *{d.value.lower() for d in self.day_of_week}
            )


class OcpiTariffElement(Schema):
    restrictions: OcpiTariffRestrictions | None = None
    price_components: list[OcpiPriceComponent]

    def is_applicable(self, today: datetime.date) -> bool:
        return self.restrictions is None or self.restrictions.is_applicable(today)

    def is_unrestricted(self, today: datetime.date) -> bool:
        return self.restrictions is None or self.restrictions.is_unrestricted(today)


class OcpiTariff(Schema):
    class TariffType(enum.StrEnum):
        AD_HOC_PAYMENT = "AD_HOC_PAYMENT"
        PROFILE_CHEAP = "PROFILE_CHEAP"
        PROFILE_FAST = "PROFILE_FAST"
        PROFILE_GREEN = "PROFILE_GREEN"
        REGULAR = "REGULAR"
        UNKNOWN = "UNKNOWN"

        @classmethod
        def _missing_(cls, value):
            return cls.UNKNOWN

    class TaxIncluded(enum.StrEnum):
        YES = "YES"
        NO = "NO"
        N_A = "N/A"

    country_code: str | None = None
    party_id: str | None = None
    id: str
    currency: str
    type: TariffType | None = None
    name: str | None = None  # not part of the OCPI spec, but used by some sources
    tariff_alt_text: list[OcpiDisplayText] | None = None
    tariff_alt_url: str | None = None
    min_price: Decimal | None = None
    max_price: Decimal | None = None
    elements: list[OcpiTariffElement]
    tax_included: TaxIncluded | None = None  # OCPI 2.3
    start_date_time: datetime.datetime | None = None
    end_date_time: datetime.datetime | None = None
    last_updated: datetime.datetime

    @field_validator("id", mode="before")
    @classmethod
    def _id_to_str(cls, value):
        return str(value) if isinstance(value, int) else value

    @field_validator("tariff_alt_text", mode="before")
    @classmethod
    def _alt_text_list(cls, value):
        if isinstance(value, str):
            return [{"text": value}]
        return value

    @field_validator("min_price", "max_price", mode="before")
    @classmethod
    def _price(cls, value):
        # OCPI 2.2 uses a Price object, some sources give a plain number
        if isinstance(value, dict):
            return next(
                (
                    value[key]
                    for key in ("incl_vat", "excl_vat", "before_taxes")
                    if value.get(key) is not None
                ),
                None,
            )
        return value

    @field_validator("start_date_time", "end_date_time", "last_updated", mode="after")
    @classmethod
    def _aware(cls, value):
        if value is not None and value.tzinfo is None:
            return value.replace(tzinfo=datetime.UTC)
        return value

    @property
    def key(self) -> tuple[str | None, str | None, str]:
        return self.country_code, self.party_id, self.id

    @property
    def id_from_source(self) -> str:
        if self.country_code and self.party_id:
            return f"{self.country_code}/{self.party_id}/{self.id}"
        return self.id

    def get_alt_text(self) -> str | None:
        if not self.tariff_alt_text:
            return None
        text = next(
            (t for t in self.tariff_alt_text if (t.language or "").lower() == "en"),
            self.tariff_alt_text[0],
        )
        return text.text

    def convert(
        self, data_source: str, now: datetime.datetime
    ) -> tuple[Tariff, list[PriceComponent]] | None:
        """
        Convert to an unsaved Tariff and its PriceComponents.

        OCPI uses the first matching element for each component type, so we keep the element
        order (PriceComponent.order) and only drop components that can never make a
        difference. Returns None if the tariff is no longer valid.
        """
        if self.end_date_time is not None and self.end_date_time <= now:
            return None

        today = localdate(now)
        elements = [e for e in self.elements if e.is_applicable(today)]
        if self.elements and not elements:
            return None

        # Components after an unrestricted component of the same type are unreachable
        reachable = []
        unrestricted_types = set()
        for order, element in enumerate(elements):
            for pc in element.price_components:
                if pc.type not in unrestricted_types:
                    reachable.append((order, element, pc))
            if element.is_unrestricted(today):
                unrestricted_types.update(pc.type for pc in element.price_components)

        # Zero prices only matter if they shadow a later component of the same type
        # Without tax_included (OCPI < 2.3), prices are excl. VAT according to the spec
        tax_included = self.tax_included in (self.TaxIncluded.YES, self.TaxIncluded.N_A)
        components = []
        later_types = set()
        for order, element, pc in reversed(reachable):
            if pc.price == 0 and pc.type not in later_types:
                continue
            later_types.add(pc.type)
            components.append(pc.convert(order, element.restrictions, tax_included))
        components.reverse()

        tariff = Tariff(
            data_source=data_source,
            id_from_source=self.id_from_source,
            name=none_to_blank(self.name),
            is_adhoc=self.type in (None, self.TariffType.AD_HOC_PAYMENT),
            currency=self.currency,
            start_date=self.start_date_time,
            end_date=self.end_date_time,
            description=none_to_blank(self.get_alt_text()),
            url=none_to_blank(self.tariff_alt_url),
            min_price=self.min_price,
            max_price=self.max_price,
        )
        return tariff, components
