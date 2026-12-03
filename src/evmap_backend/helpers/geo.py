import math

from django.contrib.gis.db.models import GeometryField
from django.db.models import FloatField, Func, Value

WGS84 = 4326
MERCATOR = 3857

# Sphere radius used by Web Mercator (EPSG:3857)
MERCATOR_RADIUS = 6378137.0


def mercator_to_wgs84(x: float, y: float) -> tuple[float, float]:
    """
    Convert Web Mercator coordinates to WGS84 (lng, lat).

    Same result as a GDAL transformation, but much faster for single points.
    """
    lng = math.degrees(x / MERCATOR_RADIUS)
    lat = math.degrees(2 * math.atan(math.exp(y / MERCATOR_RADIUS)) - math.pi / 2)
    return lng, lat


class X(Func):
    function = "ST_X"
    output_field = FloatField()


class Y(Func):
    function = "ST_Y"
    output_field = FloatField()


class MakeEnvelope(Func):
    """Rectangle from (possibly computed) corner coordinates, in Web Mercator."""

    function = "ST_MakeEnvelope"
    output_field = GeometryField(srid=MERCATOR)

    def __init__(self, xmin, ymin, xmax, ymax):
        super().__init__(xmin, ymin, xmax, ymax, Value(MERCATOR))
