import logging
from collections.abc import Iterable
from itertools import batched

from django.db import transaction
from tqdm import tqdm

from evmap_backend.chargers.models import Chargepoint
from evmap_backend.pricing.models import PriceComponent, Tariff

logger = logging.getLogger(__name__)

_COMPONENT_FINGERPRINT_FIELDS = [
    "type",
    "order",
    "price",
    "tax_included",
    "tax_rate",
    "step_size",
    "min_price",
    "max_price",
    "day_of_week",
    "time_start",
    "time_end",
    "date_start",
    "date_end",
    "min_energy",
    "max_energy",
    "min_power",
    "max_power",
    "min_duration",
    "max_duration",
]

_TARIFF_FINGERPRINT_FIELDS = [
    "id_from_source",
    "name",
    "is_adhoc",
    "currency",
    "start_date",
    "end_date",
    "description",
    "url",
    "min_price",
    "max_price",
]


def _tariff_fingerprint(tariff: Tariff, components: list[PriceComponent]) -> tuple:
    """
    Create a hashable fingerprint of a tariff + components for deduplication.
    Chargepoints with the same pricing fingerprint can share a Tariff.
    """
    component_parts = sorted(
        (
            tuple(getattr(c, f) for f in _COMPONENT_FINGERPRINT_FIELDS)
            for c in components
        ),
        key=repr,
    )
    return (
        tuple(getattr(tariff, f) for f in _TARIFF_FINGERPRINT_FIELDS),
        tuple(component_parts),
    )


def sync_pricing(
    data_source: str,
    chargepoint_data_source: str,
    pricing_data: Iterable[tuple[str, str, Tariff, list[PriceComponent]]],
):
    """
    Sync pricing/tariff data from any data source.

    Replaces all tariffs previously synced from this data source. Deduplicates tariffs by
    content: chargepoints with identical pricing share a single Tariff object.

    Args:
        data_source: ID of the pricing data source.
        chargepoint_data_source: ID of the static data source for chargepoints
            (used to look up Chargepoint objects by id_from_source).
        pricing_data: Iterable of (site_id, chargepoint_id_from_source, Tariff,
            [PriceComponent]) tuples. The Tariff and PriceComponent objects should
            be unsaved (no pk). The site_id and chargepoint_id_from_source are used
            to resolve Chargepoint objects from the database.
    """
    # Phase 1: Collect all unique tariffs and the chargepoints they apply to.
    # Chargepoint IDs are only unique within a site, so we key them by (site_id, cp_id).
    fingerprint_map: dict[
        tuple, tuple[Tariff, list[PriceComponent], set[tuple[str, str]]]
    ] = {}
    all_cp_keys: set[tuple[str, str]] = set()

    for site_id, cp_id, tariff, components in tqdm(
        pricing_data, desc="Collecting pricing data", disable=None
    ):
        cp_key = (str(site_id), str(cp_id))
        all_cp_keys.add(cp_key)
        fp = _tariff_fingerprint(tariff, components)
        if fp not in fingerprint_map:
            fingerprint_map[fp] = (tariff, components, set())
        fingerprint_map[fp][2].add(cp_key)

    logger.info(
        f"Found {len(fingerprint_map)} unique tariff(s) across "
        f"{len(all_cp_keys)} chargepoint(s)"
    )

    # Phase 2: Resolve (site_id, chargepoint_id) to Chargepoint PKs
    chargepoint_map: dict[tuple[str, str], int] = {}
    all_site_ids = {site_id for site_id, _ in all_cp_keys}
    for batch in batched(all_site_ids, 500):
        chargepoints = Chargepoint.objects.filter(
            site__data_source=chargepoint_data_source,
            site__id_from_source__in=batch,
        ).values_list("site__id_from_source", "id_from_source", "pk")
        for site_id, cp_id, pk in chargepoints:
            if (site_id, cp_id) in all_cp_keys:
                chargepoint_map[(site_id, cp_id)] = pk

    logger.info(
        f"Resolved {len(chargepoint_map)}/{len(all_cp_keys)} chargepoint(s) from DB"
    )

    # Phase 3: Replace tariffs in a transaction
    with transaction.atomic():
        old_count, _ = Tariff.objects.filter(data_source=data_source).delete()
        if old_count:
            logger.info(f"Deleted {old_count} old tariff(s) from {data_source}")

        entries = list(fingerprint_map.values())
        for tariff, _, _ in entries:
            tariff.data_source = data_source
        # PostgreSQL returns the primary keys from bulk_create
        Tariff.objects.bulk_create([t for t, _, _ in entries], batch_size=1000)

        components = []
        links = []
        Through = Tariff.chargepoints.through
        for tariff, tariff_components, cp_keys in entries:
            for component in tariff_components:
                component.tariff = tariff
                components.append(component)
            links.extend(
                Through(tariff_id=tariff.pk, chargepoint_id=chargepoint_map[cp_key])
                for cp_key in cp_keys
                if cp_key in chargepoint_map
            )
        PriceComponent.objects.bulk_create(components, batch_size=5000)
        Through.objects.bulk_create(links, batch_size=5000)

    logger.info(
        f"Synced {len(entries)} tariff(s) with {len(components)} price component(s) "
        f"and {len(links)} chargepoint link(s) for {data_source}"
    )
