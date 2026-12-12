import logging
from collections.abc import Iterable

from pydantic import ValidationError
from tqdm import tqdm

from evmap_backend.data_sources.ocpi.model import OcpiLocation, OcpiTariff

logger = logging.getLogger(__name__)


class OcpiParser:
    def parse_locations(
        self, data: Iterable, status_only: bool = False
    ) -> Iterable[OcpiLocation]:
        for site in tqdm(data, disable=None):
            loc = OcpiLocation.model_validate(site)
            if loc is not None:
                yield loc

    def parse_tariffs(self, data: Iterable) -> Iterable[OcpiTariff]:
        for tariff in tqdm(data, disable=None):
            try:
                yield OcpiTariff.model_validate(tariff)
            except ValidationError as e:
                logger.warning(f"Skipping invalid OCPI tariff {tariff.get('id')}: {e}")
