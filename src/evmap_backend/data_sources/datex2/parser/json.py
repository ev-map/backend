import datetime
import json
from collections.abc import Iterable

from tqdm import tqdm

from evmap_backend.data_sources.datex2.parser import (
    Datex2Connector,
    Datex2EnergyInfrastructureSite,
    Datex2EnergyInfrastructureSiteStatus,
    Datex2EnergyPrice,
    Datex2EnergyRate,
    Datex2MultilingualString,
    Datex2RefillPoint,
    Datex2RefillPointPricing,
    Datex2RefillPointStatus,
    Datex2SitePricing,
    parse_datetime,
)


def get_alternatives(obj: dict, keys: Iterable[str], default=None):
    if obj is None:
        return default
    for key in keys:
        if key in obj:
            return obj[key]
    return default


def parse_multilingual_string(elem) -> Datex2MultilingualString:
    if isinstance(elem, dict) and "values" in elem:
        elem = elem["values"]

    if isinstance(elem, list):
        values = {value["lang"]: value["value"] for value in elem}
    else:
        values = {elem["lang"]: elem.get("value", "")}

    return Datex2MultilingualString(values=values)


def parse_point_coordinates(elem: dict) -> tuple[float, float]:
    return (elem["longitude"], elem["latitude"])


def parse_connector(elem) -> Datex2Connector:
    val = elem["connectorType"]["value"]
    if val == "iec62196T2Combo" or val == "iec62196T1Combo":
        val = "iec62196T2COMBO"
    elif val == "extendedG" or val == "domestic_g":
        val = "domesticG"
    return Datex2Connector(
        connector_type=Datex2Connector.ConnectorType(val),
        max_power=elem.get("maxPowerAtSocket", None),
    )


def parse_refill_point(elem) -> Datex2RefillPoint:
    external_identifier = (
        parse_external_identifier(elem["externalIdentifier"])
        if "externalIdentifier" in elem
        else None
    )
    return Datex2RefillPoint(
        external_identifier=external_identifier,
        name=parse_multilingual_string(elem["name"]) if "name" in elem else None,
        id=elem["idG"],
        connectors=[parse_connector(connector) for connector in elem["connector"]],
    )


def parse_external_identifier(external_identifier) -> str | None:
    if external_identifier is None:
        return None
    elif isinstance(external_identifier, str):
        return external_identifier
    else:
        return next(
            (
                extid["identifier"]
                for extid in external_identifier
                if "typeOfIdentifier" in extid
                and extid["typeOfIdentifier"]["extendedValueG"] == "evseId"
                and "identifier" in extid
            ),
            None,
        )


def parse_address(address_lines: list) -> str:
    if "order" in address_lines[0]:
        address_lines = sorted(address_lines, key=lambda line: line["order"])
    texts = []
    for line in address_lines:
        text = line["text"]
        text = parse_multilingual_string(text).first()
        if text is not None:
            texts.append(text)

    return " ".join(texts)


def parse_energy_infrastructure_site(
    elem: dict, station_as_chargepoint=False
) -> Datex2EnergyInfrastructureSite | None:
    if (
        "energyInfrastructureStation" not in elem
        or len(elem["energyInfrastructureStation"]) == 0
    ):
        return None
    if "operator" in elem:
        operator = elem["operator"]
    elif "operator" in elem["energyInfrastructureStation"][0]:
        operator = elem["energyInfrastructureStation"][0]["operator"]
    else:
        operator = None
    if operator is not None:
        if isinstance(operator, list):
            operator = operator[0]
        operator = get_alternatives(
            operator,
            [
                "afacAnOrganisation",
                "afacOrganisation",
                "facOrganisationSpecification",
                "afacReferenceableOrganisation",
            ],
        )
        operator = get_alternatives(operator, ["name", "organisationName"])

    if "locationReference" in elem:
        location_reference = elem["locationReference"]
    elif "entrance" in elem and len(elem["entrance"]) > 0:
        location_reference = elem["entrance"][0]
    else:
        location_reference = elem["energyInfrastructureStation"][0]["locationReference"]

    address = None
    city = None

    location = get_alternatives(
        location_reference, ["locPointLocation", "locAreaLocation", "pointLocation"]
    )
    if location is not None and "locLocationExtensionG" in location:
        location_extension = location["locLocationExtensionG"]
        facility_location = get_alternatives(
            location_extension,
            ["facilityLocation", "FacilityLocation", "AfirFacilityLocation"],
        )
        address = facility_location["address"]
        city = address["city"]
        if city is not None and "value" in city:
            city = city["value"][0]

    refill_points = []

    station_names = []
    for station in elem["energyInfrastructureStation"]:
        station_refill_points = [
            parse_refill_point(
                get_alternatives(
                    refill_point,
                    ["aegiElectricChargingPoint", "egiElectricChargingPoint"],
                    default=refill_point,
                )
            )
            for refill_point in station.get("refillPoint", [])
        ]
        if "name" in station:
            station_names.append(parse_multilingual_string(station["name"]))

        if station_as_chargepoint:
            # In some sources, EVSEs are incorrectly mapped as energyInfrastructureStation
            station_id = station["idG"]
            evseid = (
                parse_external_identifier(station["externalIdentifier"])
                if "externalIdentifier" in station
                else None
            )
            refill_points.append(
                Datex2RefillPoint(
                    id=station_id,
                    external_identifier=evseid,
                    connectors=[
                        con for rp in station_refill_points for con in rp.connectors
                    ],
                )
            )
        else:
            refill_points += station_refill_points

    area_location = get_alternatives(
        location_reference, ["locAreaLocation", "locPointLocation", "pointLocation"]
    )
    coordinates = (
        area_location["coordinatesForDisplay"]
        if "coordinatesForDisplay" in area_location
        else area_location["pointByCoordinates"]["pointCoordinates"]
    )
    coordinates = parse_point_coordinates(coordinates)

    if "name" in elem:
        name = parse_multilingual_string(elem["name"])
    elif station_names:
        name = station_names[0]
    else:
        name = None
    return Datex2EnergyInfrastructureSite(
        id=elem["idG"],
        name=name,
        description=(
            parse_multilingual_string(elem["description"])
            if "description" in elem
            else None
        ),
        additional_information=(
            parse_multilingual_string(elem["additionalInformation"][0])
            if "additionalInformation" in elem
            and len(elem["additionalInformation"]) > 0
            else None
        ),
        location=coordinates,
        zipcode=address["postcode"] if address and "postcode" in address else None,
        city=parse_multilingual_string(city).first() if city else None,
        street=parse_address(address["addressLine"]) if address else None,
        country=address["countryCode"] if address else None,
        operator_name=(
            parse_multilingual_string(operator) if operator is not None else None
        ),
        refill_points=refill_points,
        operator_phone=None,
    )


def parse_refill_point_status(
    elem: dict, last_updated: datetime.datetime | None = None, default_timezone=None
) -> Datex2RefillPointStatus:
    if "lastUpdated" in elem:
        last_updated = parse_datetime(elem["lastUpdated"], default_timezone)
    return Datex2RefillPointStatus(
        refill_point_id=elem["reference"]["idG"],
        last_updated=last_updated,
        status=Datex2RefillPointStatus.Status(elem["status"]["value"]),
    )


def parse_energy_infrastructure_site_status(
    elem: dict, default_timezone=None
) -> Datex2EnergyInfrastructureSiteStatus:
    last_updated = parse_datetime(elem.get("lastUpdated"), default_timezone)
    return Datex2EnergyInfrastructureSiteStatus(
        site_id=elem["reference"]["idG"],
        refill_point_statuses=[
            parse_refill_point_status(
                get_alternatives(
                    rp, ["aegiRefillPointStatus", "aegiElectricChargingPointStatus"]
                ),
                last_updated,
                default_timezone,
            )
            for station in elem["energyInfrastructureStationStatus"]
            for rp in station["refillPointStatus"]
        ],
    )


def parse_energy_price(elem: dict) -> Datex2EnergyPrice:
    tba = elem.get("timeBasedApplicability")
    return Datex2EnergyPrice(
        price_type=Datex2EnergyPrice.PriceType(elem["priceType"]["value"]),
        value=elem["value"],
        tax_included=elem.get("taxIncluded"),
        tax_rate=elem.get("taxRate"),
        from_minute=tba["fromMinute"] if tba and "fromMinute" in tba else None,
        to_minute=tba["toMinute"] if tba and "toMinute" in tba else None,
    )


def parse_energy_rate(elem: dict, is_dynamic) -> Datex2EnergyRate:
    return Datex2EnergyRate(
        id=elem.get("idG") if not is_dynamic else elem["energyRateReference"]["idG"],
        rate_policy=elem["ratePolicy"]["value"] if "ratePolicy" in elem else None,
        currencies=elem.get("applicableCurrency", []),
        prices=[parse_energy_price(p) for p in elem.get("energyPrice", [])],
        last_updated=(
            parse_datetime(elem["lastUpdated"]) if "lastUpdated" in elem else None
        ),
    )


def parse_site_pricing(elem: dict, is_dynamic: bool) -> Optional[Datex2SitePricing]:
    station_key = (
        "energyInfrastructureStationStatus"
        if is_dynamic
        else "energyInfrastructureStation"
    )
    rp_key = "refillPointStatus" if is_dynamic else "refillPoint"
    cp_key = (
        "aegiElectricChargingPointStatus" if is_dynamic else "aegiElectricChargingPoint"
    )
    if station_key not in elem:
        return None

    refill_point_pricings = []
    for station in elem[station_key]:
        for rp_wrapper in station.get(rp_key, []):
            cp = rp_wrapper.get(cp_key, rp_wrapper)
            energy_rates = []
            if is_dynamic:
                for eru in cp.get("energyRateUpdate", []):
                    energy_rates.append(parse_energy_rate(eru, is_dynamic))
            else:
                for ee in cp.get("electricEnergy", []):
                    for rate in ee.get("energyRate", []):
                        energy_rates.append(parse_energy_rate(rate, is_dynamic))
            if energy_rates:
                refill_point_pricings.append(
                    Datex2RefillPointPricing(
                        refill_point_id=(
                            cp["idG"] if not is_dynamic else cp["reference"]["idG"]
                        ),
                        energy_rates=energy_rates,
                    )
                )

    if not refill_point_pricings:
        return None

    return Datex2SitePricing(
        site_id=elem["idG"] if not is_dynamic else elem["reference"]["idG"],
        refill_point_pricings=refill_point_pricings,
    )


class Datex2JsonParser:
    def __init__(self, station_as_chargepoint=False):
        self.station_as_chargepoint = station_as_chargepoint

    def parse(self, data) -> Iterable[Datex2EnergyInfrastructureSite]:
        if isinstance(data, dict):
            root = data
        else:
            root = json.loads(data)
        if "messageContainer" in root:
            root = root["messageContainer"]
        if "payload" in root:
            root = root["payload"]

        if isinstance(root, list):
            root = root[0]

        root = get_alternatives(
            root,
            [
                "aegiEnergyInfrastructureTablePublication",
                "egiEnergyInfrastructureTablePublication",
            ],
            root,
        )
        for table in root["energyInfrastructureTable"]:
            for site in tqdm(table["energyInfrastructureSite"], disable=None):
                site = parse_energy_infrastructure_site(
                    site, self.station_as_chargepoint
                )
                if site is not None:
                    yield site

    def parse_status(
        self, data, default_timezone=None
    ) -> Iterable[Datex2EnergyInfrastructureSiteStatus]:
        root = json.loads(data)
        if "messageContainer" in root:
            root = root["messageContainer"]
        if "payload" in root:
            root = root["payload"]

        if isinstance(root, dict):
            root = [root]

        for payload in root:
            for site in payload["aegiEnergyInfrastructureStatusPublication"][
                "energyInfrastructureSiteStatus"
            ]:
                yield parse_energy_infrastructure_site_status(site, default_timezone)

    def parse_pricing(self, data) -> Iterable[Datex2SitePricing]:
        root = json.loads(data)
        if "messageContainer" in root:
            root = root["messageContainer"]

        root = root["payload"]

        if isinstance(root, list):
            root = root[0]

        is_dynamic = "aegiEnergyInfrastructureStatusPublication" in root

        if is_dynamic:
            for site in tqdm(
                root["aegiEnergyInfrastructureStatusPublication"][
                    "energyInfrastructureSiteStatus"
                ]
            ):
                pricing = parse_site_pricing(site, is_dynamic)
                if pricing is not None:
                    yield pricing
        else:
            for table in root["aegiEnergyInfrastructureTablePublication"][
                "energyInfrastructureTable"
            ]:
                for site in tqdm(table["energyInfrastructureSite"]):
                    pricing = parse_site_pricing(site, is_dynamic)
                    if pricing is not None:
                        yield pricing
