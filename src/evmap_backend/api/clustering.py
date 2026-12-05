import math

from django.contrib.gis.gdal import CoordTransform, SpatialReference
from django.contrib.gis.geos import Polygon
from django.contrib.postgres.aggregates import ArrayAgg
from django.db import connection, transaction
from django.db.models import (
    Avg,
    Case,
    Count,
    Exists,
    FloatField,
    Min,
    OuterRef,
    QuerySet,
    Subquery,
    Value,
    When,
)
from django.db.models.functions import Coalesce, Floor
from django_cte import CTE, with_cte

from evmap_backend.chargers.models import ChargingSite
from evmap_backend.helpers.geo import (
    MERCATOR,
    WGS84,
    MakeEnvelope,
    X,
    Y,
    mercator_to_wgs84,
)

from .schemas import ClusterSchema

# Power (in W) at and above which a cluster's max power is not computed exactly.
# This is the highest power category used for visualization, so once a single
# connector of at least this power is found in a cluster, we can stop looking.
MAX_POWER_CAP = 100_000.0

# Clusters with more sites than this do not include the list of site IDs
MAX_CLUSTER_IDS = 10
MAX_RETURNED_SITES = 1000


# --- Grid geometry ---------------------------------------------------------------
#
# Grid cells are squares of grid_size in Web Mercator, centered on multiples of
# grid_size.


def _snap_lo(value: float, grid_size: float) -> float:
    return (math.floor((value + grid_size / 2) / grid_size) - 0.5) * grid_size


def _snap_hi(value: float, grid_size: float) -> float:
    return (math.ceil((value - grid_size / 2) / grid_size) + 0.5) * grid_size


def snap_bbox_to_grid(bbox: Polygon, grid_size: float) -> Polygon:
    """
    Transform a WGS84 bounding box to Web Mercator and expand it to align
    with cell edges of clustering grid (offset by half a grid_size from grid centers).
    """
    bbox.srid = WGS84
    bbox.transform(CoordTransform(SpatialReference(WGS84), SpatialReference(MERCATOR)))

    min_x, min_y, max_x, max_y = bbox.extent
    result = Polygon.from_bbox(
        (
            _snap_lo(min_x, grid_size),
            _snap_lo(min_y, grid_size),
            _snap_hi(max_x, grid_size),
            _snap_hi(max_y, grid_size),
        )
    )
    result.srid = MERCATOR
    return result


def _grid_cell(field: str, grid_size: float) -> tuple[Floor, Floor]:
    """Grid cell indices (gx, gy) of a Web Mercator point field."""
    return (
        Floor(X(field) / grid_size + 0.5),
        Floor(Y(field) / grid_size + 0.5),
    )


# --- Queries -----------------------------------------------------------------------


def _cell_sites(sites: QuerySet, grid_size: float) -> QuerySet:
    """Sites in the grid cell referenced by OuterRef("gx"), OuterRef("gy")."""
    half = grid_size / 2
    cx = OuterRef("gx") * grid_size
    cy = OuterRef("gy") * grid_size
    gx, gy = _grid_cell("location_mercator", grid_size)

    return sites.alias(gx=gx, gy=gy).filter(
        # bounding box lookup on the spatial index...
        location_mercator__contained=MakeEnvelope(
            cx - half, cy - half, cx + half, cy + half
        ),
        # ...plus exact cell match, so that points on cell edges are not counted
        # in two cells
        gx=OuterRef("gx"),
        gy=OuterRef("gy"),
    )


def _cell_max_power(sites: QuerySet, grid_size: float) -> Case:
    """
    Max connector power of the sites in the grid cell referenced by OuterRef("gx"),
    OuterRef("gy"), capped at MAX_POWER_CAP.

    First checks whether the cell contains any connector >= MAX_POWER_CAP, which can
    stop at the first match. Only cells without such a connector compute the exact
    maximum.
    """
    cell_sites = _cell_sites(sites, grid_size)
    return Case(
        When(
            Exists(
                cell_sites.filter(
                    chargepoints__connectors__max_power__gte=MAX_POWER_CAP
                )
            ),
            then=Value(MAX_POWER_CAP),
        ),
        default=Coalesce(
            Subquery(
                # excluding NULLs (sites without connectors), which DESC sorts first
                cell_sites.filter(chargepoints__connectors__max_power__isnull=False)
                .order_by("-chargepoints__connectors__max_power")
                .values("chargepoints__connectors__max_power")[:1]
            ),
            Value(0.0),
        ),
        output_field=FloatField(),
    )


def _cells_query(sites: QuerySet, grid_size: float) -> QuerySet:
    """
    One row per non-empty grid cell with the number of sites, their mean position
    (Web Mercator), the lowest site ID, the site IDs (only for clusters of up to
    MAX_CLUSTER_IDS sites), and the max power (only for clusters).
    """
    gx, gy = _grid_cell("location_mercator", grid_size)
    cells = CTE(
        sites.annotate(gx=gx, gy=gy)
        .values("gx", "gy")
        .annotate(
            count=Count("id"),
            x=Avg(X("location_mercator")),
            y=Avg(Y("location_mercator")),
            single_id=Min("id"),
            ids=Case(
                When(count=1, then=None),
                When(count__gt=MAX_CLUSTER_IDS, then=None),
                default=ArrayAgg("id"),
            ),
        ),
        name="cells",
    )
    return with_cte(
        cells,
        select=cells.queryset().annotate(
            max_power=Case(When(count__gt=1, then=_cell_max_power(sites, grid_size)))
        ),
    )


# --- Clustering --------------------------------------------------------------------


def cluster_sites(
    queryset: QuerySet,
    grid_size: float,
    single_limit: int = MAX_RETURNED_SITES,
) -> tuple[list[ClusterSchema], QuerySet]:
    """
    Cluster a queryset of ChargingSites on a regular grid in Web Mercator space.

    Returns a tuple of (clusters, singles) where clusters is a list of
    ClusterSchema instances and singles is a queryset of up to single_limit sites
    that are alone in their grid cell.
    """
    if not math.isfinite(grid_size) or grid_size <= 0:
        raise ValueError("grid_size must be a finite number greater than zero")
    if single_limit < 0:
        raise ValueError("single_limit must not be negative")

    clusters = []
    single_ids = []
    # Note: grouping a large viewport sorts ~230k rows. This spills to disk with
    # Postgres' default work_mem of 4MB; work_mem = 16MB (set on the server) avoids it.
    with transaction.atomic(), connection.cursor() as cursor:
        # The planner heavily overestimates the cost of the per-cell subqueries, which
        # triggers JIT compilation that takes longer than the query itself. JIT stays
        # enabled globally because it helps other queries (e.g. large syncs).
        cursor.execute("SET LOCAL jit = off")
        for cell in _cells_query(queryset, grid_size):
            if cell["count"] > 1:
                clusters.append(
                    ClusterSchema(
                        center=mercator_to_wgs84(cell["x"], cell["y"]),
                        count=cell["count"],
                        ids=cell["ids"],
                        max_power=cell["max_power"],
                    )
                )
            elif len(single_ids) < single_limit:
                single_ids.append(cell["single_id"])

    singles = ChargingSite.objects.filter(id__in=single_ids)
    return clusters, singles
