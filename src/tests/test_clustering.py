import pytest
from django.contrib.gis.geos import Point

from evmap_backend.api.clustering import cluster_sites
from evmap_backend.chargers.models import Chargepoint, ChargingSite, Connector


@pytest.mark.django_db
def test_cluster_stats_are_not_multiplied_by_connector_joins():
    def create_site(source_id, coordinates):
        return ChargingSite.objects.create(
            data_source="test",
            id_from_source=source_id,
            name=source_id,
            location=Point(*coordinates, srid=4326),
            country="DE",
        )

    def add_connector(site, source_id, max_power):
        chargepoint = Chargepoint.objects.create(
            site=site,
            id_from_source=source_id,
        )
        Connector.objects.create(
            chargepoint=chargepoint,
            id_from_source=source_id,
            connector_type=Connector.ConnectorTypes.TYPE_2,
            max_power=max_power,
        )

    capped_a = create_site("capped-a", (10.0, 50.0))
    capped_b = create_site("capped-b", (10.0, 50.0))
    add_connector(capped_a, "capped-a-1", 22_000)
    add_connector(capped_a, "capped-a-2", 50_000)
    add_connector(capped_b, "capped-b-1", 120_000)

    no_power_a = create_site("no-power-a", (-10.0, 30.0))
    no_power_b = create_site("no-power-b", (-10.0, 30.0))
    low_power_a = create_site("low-power-a", (5.0, 30.0))
    low_power_b = create_site("low-power-b", (5.0, 30.0))
    add_connector(low_power_a, "low-power-a-1", 11_000)
    single = create_site("single", (20.0, 60.0))

    clusters, singles = cluster_sites(ChargingSite.objects.all(), grid_size=100_000)

    clusters_by_ids = {frozenset(cluster.ids): cluster for cluster in clusters}
    capped_ids = frozenset((capped_a.id, capped_b.id))
    no_power_ids = frozenset((no_power_a.id, no_power_b.id))
    low_power_ids = frozenset((low_power_a.id, low_power_b.id))
    assert set(clusters_by_ids) == {capped_ids, no_power_ids, low_power_ids}
    assert clusters_by_ids[capped_ids].count == 2
    assert clusters_by_ids[capped_ids].max_power == 100_000
    assert clusters_by_ids[no_power_ids].count == 2
    assert clusters_by_ids[no_power_ids].max_power == 0
    assert clusters_by_ids[low_power_ids].count == 2
    assert clusters_by_ids[low_power_ids].max_power == 11_000
    assert list(singles.values_list("id", flat=True)) == [single.id]


@pytest.mark.django_db
def test_cluster_sites_limits_single_site_ids():
    ChargingSite.objects.bulk_create(
        [
            ChargingSite(
                data_source="test",
                id_from_source=f"single-{index}",
                name="Single",
                location=Point(-15 + index * 0.02, 30, srid=4326),
                country="DE",
            )
            for index in range(1001)
        ]
    )

    clusters, singles = cluster_sites(
        ChargingSite.objects.all(), grid_size=1000, single_limit=25
    )

    assert clusters == []
    assert singles.count() == 25


@pytest.mark.django_db
def test_large_clusters_do_not_return_site_ids():
    ChargingSite.objects.bulk_create(
        [
            ChargingSite(
                data_source="test",
                id_from_source=f"cluster-{index}",
                name="Clustered",
                location=Point(10, 50, srid=4326),
                country="DE",
            )
            for index in range(11)
        ]
    )

    clusters, singles = cluster_sites(ChargingSite.objects.all(), grid_size=1000)

    assert len(clusters) == 1
    assert clusters[0].count == 11
    assert clusters[0].ids is None
    assert singles.count() == 0


@pytest.mark.parametrize("grid_size", [0, -1, float("inf"), float("nan")])
def test_cluster_sites_requires_positive_grid_size(grid_size):
    with pytest.raises(ValueError, match="greater than zero"):
        cluster_sites(ChargingSite.objects.none(), grid_size=grid_size)
