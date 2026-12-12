import logging
from collections import defaultdict
from collections.abc import Iterable

from django.utils import timezone

from evmap_backend.data_sources.ocpi.model import OcpiLocation, OcpiTariff
from evmap_backend.pricing.sync import sync_pricing

logger = logging.getLogger(__name__)

TariffKey = tuple[str | None, str | None, str]  # (country_code, party_id, tariff_id)


class OcpiTariffReferences:
    """
    Collects the tariff IDs referenced by the connectors of OCPI locations.

    Use collect() to wrap the stream of locations that is passed to sync_chargers, so that
    the locations don't have to be kept in memory.
    """

    def __init__(self):
        # tariff key -> {(site id_from_source, chargepoint id_from_source)}
        self.references: dict[TariffKey, set[tuple[str, str]]] = defaultdict(set)

    def collect(self, locations: Iterable[OcpiLocation]) -> Iterable[OcpiLocation]:
        for location in locations:
            if location.is_valid():
                self.add(location)
            yield location

    def add(self, location: OcpiLocation):
        for evse_uid, tariff_id in location.tariff_references():
            key = (location.country_code, location.party_id, tariff_id)
            self.references[key].add((str(location.id), evse_uid))


def _deduplicate_tariffs(tariffs: Iterable[OcpiTariff]) -> dict[TariffKey, OcpiTariff]:
    by_key: dict[TariffKey, OcpiTariff] = {}
    for tariff in tariffs:
        existing = by_key.get(tariff.key)
        if existing is None or existing.last_updated_aware < tariff.last_updated_aware:
            by_key[tariff.key] = tariff
    return by_key


def sync_ocpi_tariffs(
    data_source: str,
    chargepoint_data_source: str,
    tariffs: Iterable[OcpiTariff],
    references: OcpiTariffReferences,
):
    """
    Link OCPI tariffs to the chargepoints whose connectors reference them and sync them.

    References are matched by (country_code, party_id, tariff_id) of the location. As some
    sources don't fill these consistently between locations and tariffs, we fall back to
    matching by the tariff ID only if it is unambiguous.
    """
    by_key = _deduplicate_tariffs(tariffs)
    by_id: dict[str, list[OcpiTariff]] = defaultdict(list)
    for tariff in by_key.values():
        by_id[tariff.id].append(tariff)

    now = timezone.now()
    today = timezone.localdate()
    converted = {}

    unresolved = set()

    def pricing_data():
        for ref_key, chargepoints in references.references.items():
            tariff = by_key.get(ref_key)
            if tariff is None:
                candidates = by_id.get(ref_key[2], [])
                if len(candidates) != 1:
                    unresolved.add(ref_key)
                    continue
                tariff = candidates[0]

            if tariff.key not in converted:
                converted[tariff.key] = tariff.convert(data_source, now, today)
            result = converted[tariff.key]
            if result is None:
                continue
            for site_id, chargepoint_id in chargepoints:
                yield site_id, chargepoint_id, *result

    sync_pricing(data_source, chargepoint_data_source, pricing_data())

    if unresolved:
        logger.warning(
            f"{len(unresolved)} tariff reference(s) in {data_source} could not be "
            f"resolved, e.g. {next(iter(unresolved))}"
        )
