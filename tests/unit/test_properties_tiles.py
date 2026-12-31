from hypothesis import example, given
from hypothesis import strategies as st

from planetarble.acquisition.copernicus import _tile_range
from planetarble.acquisition.gsi import _tiles_for_bbox


@given(st.floats(-180, 180), st.floats(-90, 90), st.integers(0, 30))
@example(0.0, 0.0, 1)
@example(180.0, -90.0, 30)
def test_point_tile_bounds(lon, lat, z):
    point = (lon, lat, lon, lat)
    n = 1 << z
    a, b, c, d = _tile_range(point, z)
    assert 0 <= a <= b < n and 0 <= c <= d < n
    [(zoom, x, y)] = _tiles_for_bbox(point, z)
    assert zoom == z and 0 <= x < n and 0 <= y < n


def test_narrow_box_crosses_prime_meridian():
    assert _tile_range((-1e-10, 1, 1e-10, 2), 1) == (0, 1, 0, 0)
