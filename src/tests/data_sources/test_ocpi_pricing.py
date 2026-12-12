import datetime
from decimal import Decimal

import pytest
from django.contrib.gis.geos import Point

from evmap_backend.chargers.models import Chargepoint, ChargingSite
from evmap_backend.data_sources.ocpi.model import OcpiLocation, OcpiTariff
from evmap_backend.data_sources.ocpi.pricing import (
    OcpiTariffReferences,
    sync_ocpi_tariffs,
)
from evmap_backend.pricing.fields import days_to_bits
from evmap_backend.pricing.models import PriceComponent, Tariff

NOW = datetime.datetime(2026, 6, 15, 12, 0, tzinfo=datetime.UTC)


def make_tariff(**kwargs) -> OcpiTariff:
    data = {
        "country_code": "GB",
        "party_id": "ABC",
        "id": "T1",
        "currency": "GBP",
        "elements": [{"price_components": [{"type": "ENERGY", "price": 0.5}]}],
        "last_updated": "2026-01-01T00:00:00Z",
    }
    data.update(kwargs)
    return OcpiTariff.model_validate(data)


def make_location(location_id, evses, country_code="GB", party_id="ABC") -> dict:
    return {
        "id": location_id,
        "country_code": country_code,
        "party_id": party_id,
        "coordinates": {"latitude": 51.5, "longitude": -0.1},
        "evses": [
            {
                "uid": uid,
                "status": "AVAILABLE",
                "last_updated": "2026-01-01T00:00:00Z",
                "connectors": [
                    {
                        "id": "1",
                        "standard": "IEC_62196_T2_COMBO",
                        "max_electric_power": 50000,
                        "tariff_ids": tariff_ids,
                        "last_updated": "2026-01-01T00:00:00Z",
                    }
                ],
            }
            for uid, tariff_ids in evses
        ],
        "last_updated": "2026-01-01T00:00:00Z",
    }


class TestOcpiTariffConvert:
    def test_simple(self):
        tariff, components = make_tariff(
            type="AD_HOC_PAYMENT",
            tariff_alt_text=[
                {"language": "de", "text": "Preis"},
                {"language": "en", "text": "Price"},
            ],
            tariff_alt_url="https://example.com/tariff",
            elements=[
                {
                    "price_components": [
                        {
                            "type": "ENERGY",
                            "price": "0.6944",
                            "vat": 20,
                            "step_size": 1,
                        },
                        {"type": "FLAT", "price": 1, "vat": 20, "step_size": 1},
                    ]
                }
            ],
        ).convert("src", NOW)

        assert tariff.id_from_source == "GB/ABC/T1"
        assert tariff.is_adhoc is True
        assert tariff.currency == "GBP"
        assert tariff.description == "Price"
        assert tariff.url == "https://example.com/tariff"

        assert [c.type for c in components] == ["ENERGY", "FLAT"]
        energy = components[0]
        assert energy.price == Decimal("0.6944")
        assert energy.tax_included is False
        assert energy.tax_rate == Decimal("20.00")
        assert energy.order == 0

    def test_time_price_per_hour_converted_to_per_minute(self):
        _, components = make_tariff(
            elements=[
                {
                    "price_components": [
                        {"type": "TIME", "price": 6, "step_size": 60},
                        {"type": "PARKING_TIME", "price": "12", "step_size": 300},
                    ]
                }
            ]
        ).convert("src", NOW)
        assert components[0].price == Decimal("0.1")
        assert components[0].step_size == 60
        assert components[1].price == Decimal("0.2")

    def test_tax_included(self):
        for value, expected in [("YES", True), ("N/A", True), ("NO", False)]:
            _, components = make_tariff(tax_included=value).convert("src", NOW)
            assert components[0].tax_included is expected

    def test_tariff_type(self):
        assert make_tariff(type="REGULAR").convert("src", NOW)[0].is_adhoc is False
        assert make_tariff(type=None).convert("src", NOW)[0].is_adhoc is True

    def test_id_without_party(self):
        tariff = make_tariff(country_code=None, party_id=None, id=123)
        assert tariff.id_from_source == "123"

    def test_min_max_price(self):
        tariff, _ = make_tariff(
            min_price={"excl_vat": 1, "incl_vat": 1.2}, max_price="10.5"
        ).convert("src", NOW)
        assert tariff.min_price == Decimal("1.2")
        assert tariff.max_price == Decimal("10.5")

    def test_restrictions(self):
        _, components = make_tariff(
            elements=[
                {
                    "price_components": [{"type": "ENERGY", "price": 0.6}],
                    "restrictions": {
                        "start_time": "18:00",
                        "end_time": "24:00",
                        "day_of_week": ["SATURDAY", "SUNDAY"],
                        "min_kwh": 0.1,
                        "max_kwh": 50,
                        "min_power": 50,
                        "max_power": 150.5,
                        "min_duration": 60,
                        "max_duration": 3600,
                    },
                },
                {"price_components": [{"type": "ENERGY", "price": 0.4}]},
            ]
        ).convert("src", NOW)

        restricted, fallback = components
        assert restricted.order == 0
        assert restricted.time_start == datetime.time(18, 0)
        assert restricted.time_end == datetime.time(0, 0)
        assert restricted.day_of_week == days_to_bits("saturday", "sunday")
        assert restricted.min_energy == pytest.approx(100)
        assert restricted.max_energy == pytest.approx(50000)
        assert restricted.min_power == pytest.approx(50000)
        assert restricted.max_power == pytest.approx(150500)
        assert restricted.min_duration == 60
        assert restricted.max_duration == 3600

        assert fallback.order == 1
        assert fallback.time_start is None
        assert fallback.day_of_week == 0

    def test_all_days_means_no_restriction(self):
        days = [
            "MONDAY",
            "TUESDAY",
            "WEDNESDAY",
            "THURSDAY",
            "FRIDAY",
            "SATURDAY",
            "SUNDAY",
        ]
        _, components = make_tariff(
            elements=[
                {
                    "price_components": [{"type": "ENERGY", "price": 0.6}],
                    "restrictions": {"day_of_week": days},
                }
            ]
        ).convert("src", NOW)
        assert components[0].day_of_week == 0

    def test_expired_elements_are_dropped(self):
        _, components = make_tariff(
            elements=[
                {
                    "price_components": [{"type": "ENERGY", "price": 0.5}],
                    "restrictions": {
                        "start_date": "2025-01-01",
                        "end_date": "2026-06-15",
                    },
                },
                {
                    "price_components": [{"type": "ENERGY", "price": 0.6}],
                    "restrictions": {"start_date": "2026-06-15"},
                },
            ]
        ).convert("src", NOW)
        assert len(components) == 1
        assert components[0].price == Decimal("0.6")
        assert components[0].order == 0
        assert components[0].date_start == datetime.date(2026, 6, 15)

    def test_expired_tariff(self):
        assert (
            make_tariff(end_date_time="2026-06-01T00:00:00Z").convert("src", NOW)
            is None
        )
        assert (
            make_tariff(
                elements=[
                    {
                        "price_components": [{"type": "ENERGY", "price": 0.5}],
                        "restrictions": {"end_date": "2026-01-01"},
                    }
                ]
            ).convert("src", NOW)
            is None
        )

    def test_zero_prices(self):
        _, components = make_tariff(
            elements=[
                {
                    "price_components": [
                        # shadows the later TIME component during the first 30 minutes
                        {"type": "TIME", "price": 0},
                        # irrelevant, nothing to shadow
                        {"type": "FLAT", "price": 0},
                        {"type": "ENERGY", "price": 0.5},
                    ],
                    "restrictions": {"max_duration": 1800},
                },
                {"price_components": [{"type": "TIME", "price": 6}]},
            ]
        ).convert("src", NOW)
        assert [(c.type, c.price, c.order) for c in components] == [
            ("TIME", Decimal("0E-8"), 0),
            ("ENERGY", Decimal("0.5"), 0),
            ("TIME", Decimal("0.1"), 1),
        ]

    def test_components_after_unrestricted_are_unreachable(self):
        _, components = make_tariff(
            elements=[
                {"price_components": [{"type": "PARKING_TIME", "price": 30}]},
                # never applies, the first PARKING_TIME component always matches
                {"price_components": [{"type": "PARKING_TIME", "price": 60}]},
                {
                    "price_components": [{"type": "ENERGY", "price": 0.5}],
                    "restrictions": {"start_time": "16:00", "end_time": "20:00"},
                },
                # min_duration 0 and all days are no restriction
                {
                    "price_components": [{"type": "ENERGY", "price": 0.4}],
                    "restrictions": {
                        "min_duration": 0,
                        "day_of_week": [
                            "MONDAY",
                            "TUESDAY",
                            "WEDNESDAY",
                            "THURSDAY",
                            "FRIDAY",
                            "SATURDAY",
                            "SUNDAY",
                        ],
                    },
                },
                {"price_components": [{"type": "ENERGY", "price": 0.3}]},
            ]
        ).convert("src", NOW)
        assert [(c.type, c.price, c.order) for c in components] == [
            ("PARKING_TIME", Decimal("0.5"), 0),
            ("ENERGY", Decimal("0.5"), 2),
            ("ENERGY", Decimal("0.4"), 3),
        ]
        assert components[2].min_duration is None

    def test_unrestricted_zero_is_dropped_with_shadowed_components(self):
        # Under first-match semantics, the idle fee can never apply
        _, components = make_tariff(
            elements=[
                {
                    "price_components": [{"type": "PARKING_TIME", "price": 0}],
                    "restrictions": {"min_duration": 0},
                },
                {
                    "price_components": [{"type": "PARKING_TIME", "price": 2.4}],
                    "restrictions": {"min_duration": 18000},
                },
                {"price_components": [{"type": "ENERGY", "price": 0.5}]},
            ]
        ).convert("src", NOW)
        assert [c.type for c in components] == ["ENERGY"]

    def test_future_dated_element_is_not_unrestricted(self):
        _, components = make_tariff(
            elements=[
                {
                    "price_components": [{"type": "ENERGY", "price": 0.6}],
                    "restrictions": {"start_date": "2026-07-01"},
                },
                {"price_components": [{"type": "ENERGY", "price": 0.5}]},
            ]
        ).convert("src", NOW)
        assert [c.price for c in components] == [Decimal("0.6"), Decimal("0.5")]

    def test_free_tariff_has_no_components(self):
        tariff, components = make_tariff(
            elements=[{"price_components": [{"type": "ENERGY", "price": 0}]}]
        ).convert("src", NOW)
        assert tariff is not None
        assert components == []

    def test_unsupported_restrictions_are_skipped(self):
        _, components = make_tariff(
            elements=[
                {
                    "price_components": [{"type": "FLAT", "price": 5}],
                    "restrictions": {"reservation": "RESERVATION"},
                },
                {"price_components": [{"type": "ENERGY", "price": 0.5}]},
            ]
        ).convert("src", NOW)
        assert [c.type for c in components] == ["ENERGY"]

    def test_lenient_parsing(self):
        tariff = make_tariff(
            tariff_alt_text="plain text",
            last_updated="2026-02-24 16:50:08",
            elements=[
                {
                    "price_components": [
                        {"type": "ENERGY", "price": "0.3800", "vat": None}
                    ],
                    "restrictions": {"start_time": "00:15:00", "end_time": "00:30:00"},
                }
            ],
        )
        result, components = tariff.convert("src", NOW)
        assert result.description == "plain text"
        assert components[0].time_start == datetime.time(0, 15)
        assert components[0].tax_rate is None


class TestOcpiTariffReferences:
    def test_collect(self):
        locations = [
            OcpiLocation.model_validate(
                make_location("L1", [("1", ["T1"]), ("2", ["T1", "T2"])])
            ),
            OcpiLocation.model_validate(make_location("L2", [("1", ["T2"])])),
        ]
        refs = OcpiTariffReferences()
        assert list(refs.collect(locations)) == locations
        assert refs.references == {
            ("GB", "ABC", "T1"): {("L1", "1"), ("L1", "2")},
            ("GB", "ABC", "T2"): {("L1", "2"), ("L2", "1")},
        }

    def test_removed_evses_are_ignored(self):
        data = make_location("L1", [("1", ["T1"]), ("2", ["T2"])])
        data["evses"][1]["status"] = "REMOVED"
        refs = OcpiTariffReferences()
        refs.add(OcpiLocation.model_validate(data))
        assert set(refs.references) == {("GB", "ABC", "T1")}

    def test_ocpi_211_tariff_id(self):
        data = make_location("L1", [("1", None)])
        data["evses"][0]["connectors"][0]["tariff_id"] = "T1"
        refs = OcpiTariffReferences()
        refs.add(OcpiLocation.model_validate(data))
        assert set(refs.references) == {("GB", "ABC", "T1")}


@pytest.mark.django_db
class TestSyncOcpiTariffs:
    @pytest.fixture
    def chargepoints(self):
        """Two sites, both having an EVSE with uid "1" (uids are only unique per location)"""
        result = {}
        for site_id in ["L1", "L2"]:
            site = ChargingSite.objects.create(
                data_source="ocpi_test",
                id_from_source=site_id,
                name=site_id,
                location=Point(-0.1, 51.5),
                country="GB",
            )
            for uid in ["1", "2"]:
                result[(site_id, uid)] = Chargepoint.objects.create(
                    site=site, id_from_source=uid
                )
        return result

    def _references(self, *locations) -> OcpiTariffReferences:
        refs = OcpiTariffReferences()
        for data in locations:
            refs.add(OcpiLocation.model_validate(data))
        return refs

    def test_sync(self, chargepoints):
        refs = self._references(
            make_location("L1", [("1", ["T1"]), ("2", ["T2"])]),
            make_location("L2", [("1", ["T2"]), ("2", ["T1", "T2"])]),
        )
        tariffs = [
            make_tariff(id="T1"),
            make_tariff(
                id="T2",
                elements=[{"price_components": [{"type": "TIME", "price": 3}]}],
            ),
            make_tariff(id="unused"),
        ]

        sync_ocpi_tariffs("ocpi_test", tariffs, refs)

        assert Tariff.objects.filter(data_source="ocpi_test").count() == 2
        t1 = Tariff.objects.get(id_from_source="GB/ABC/T1")
        t2 = Tariff.objects.get(id_from_source="GB/ABC/T2")
        assert set(t1.chargepoints.all()) == {
            chargepoints[("L1", "1")],
            chargepoints[("L2", "2")],
        }
        assert set(t2.chargepoints.all()) == {
            chargepoints[("L1", "2")],
            chargepoints[("L2", "1")],
            chargepoints[("L2", "2")],
        }
        pc = t2.price_components.get()
        assert pc.type == PriceComponent.PriceComponentType.TIME
        assert pc.price == Decimal("0.05")

    def test_resync_replaces_tariffs(self, chargepoints):
        refs = self._references(make_location("L1", [("1", ["T1"])]))
        sync_ocpi_tariffs("ocpi_test", [make_tariff(id="T1")], refs)
        sync_ocpi_tariffs(
            "ocpi_test",
            [
                make_tariff(
                    id="T1",
                    elements=[{"price_components": [{"type": "ENERGY", "price": 0.7}]}],
                )
            ],
            refs,
        )
        tariff = Tariff.objects.get(data_source="ocpi_test")
        assert tariff.price_components.get().price == Decimal("0.7")
        assert list(tariff.chargepoints.all()) == [chargepoints[("L1", "1")]]

    def test_fallback_to_bare_id(self, chargepoints):
        # Tariffs without country_code/party_id (e.g. Clenergy)
        refs = self._references(make_location("L1", [("1", ["T1"])]))
        sync_ocpi_tariffs(
            "ocpi_test",
            [make_tariff(id="T1", country_code=None, party_id=None)],
            refs,
        )
        tariff = Tariff.objects.get(data_source="ocpi_test")
        assert tariff.id_from_source == "T1"
        assert list(tariff.chargepoints.all()) == [chargepoints[("L1", "1")]]

    def test_ambiguous_bare_id_is_not_resolved(self, chargepoints):
        refs = self._references(
            make_location("L1", [("1", ["T1"])], country_code=None, party_id=None)
        )
        sync_ocpi_tariffs(
            "ocpi_test",
            [
                make_tariff(id="T1", party_id="AAA"),
                make_tariff(id="T1", party_id="BBB"),
            ],
            refs,
        )
        assert not Tariff.objects.filter(data_source="ocpi_test").exists()

    def test_duplicate_tariffs_use_latest(self, chargepoints):
        refs = self._references(make_location("L1", [("1", ["T1"])]))
        old = make_tariff(id="T1", last_updated="2026-01-01T00:00:00Z")
        new = make_tariff(
            id="T1",
            last_updated="2026-02-01T00:00:00Z",
            elements=[{"price_components": [{"type": "ENERGY", "price": 0.9}]}],
        )
        sync_ocpi_tariffs("ocpi_test", [new, old], refs)
        tariff = Tariff.objects.get(data_source="ocpi_test")
        assert tariff.price_components.get().price == Decimal("0.9")
