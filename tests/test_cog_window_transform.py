"""stream_cog_window must return the transform of the pixels it actually returns.

These tests write a small local GeoTIFF with a known grid (they test geometry
only, not Earth observation values) and read it back through the same code
path used for remote COGs.
"""

import math

import numpy as np
import pytest

rasterio = pytest.importorskip("rasterio")
from affine import Affine  # noqa: E402
from rasterio.crs import CRS  # noqa: E402

from eo_mcp.core import raster as raster_mod  # noqa: E402
from eo_mcp.core.raster import (  # noqa: E402
    pixel_size_from_transform,
    scale_window_transform,
    stream_cog_window,
)


def _write_utm_grid(path, size=200, res=10.0):
    # UTM 34N grid near Larissa, Thessaly (EPSG:32634), 10 m pixels.
    transform = Affine(res, 0.0, 600000.0, 0.0, -res, 4400000.0)
    data = np.arange(size * size, dtype=np.float32).reshape(1, size, size)
    with rasterio.open(
        path, "w", driver="GTiff", height=size, width=size, count=1,
        dtype="float32", crs=CRS.from_epsg(32634), transform=transform,
    ) as dst:
        dst.write(data)
    return transform


def _bbox_inside(transform, size):
    from rasterio.warp import transform_bounds
    left = transform.c + 20 * transform.a
    right = transform.c + (size - 20) * transform.a
    top = transform.f + 20 * transform.e
    bottom = transform.f + (size - 20) * transform.e
    return transform_bounds("EPSG:32634", "EPSG:4326", left, bottom, right, top)


@pytest.mark.skipif(not raster_mod.HAS_RASTERIO, reason="rasterio unavailable")
def test_downsampled_read_scales_transform(tmp_path):
    path = str(tmp_path / "grid.tif")
    _write_utm_grid(path)
    bbox = _bbox_inside(Affine(10.0, 0, 600000.0, 0, -10.0, 4400000.0), 200)

    full, full_prof = stream_cog_window(path, bbox, resampling_factor=1.0)
    half, half_prof = stream_cog_window(path, bbox, resampling_factor=0.5)

    # Same origin, pixel size about twice the native size.
    assert half_prof["transform"].c == pytest.approx(full_prof["transform"].c)
    assert half_prof["transform"].f == pytest.approx(full_prof["transform"].f)
    ratio_x = half_prof["transform"].a / full_prof["transform"].a
    ratio_y = half_prof["transform"].e / full_prof["transform"].e
    assert ratio_x == pytest.approx(full.shape[2] / half.shape[2], rel=1e-6)
    assert ratio_y == pytest.approx(full.shape[1] / half.shape[1], rel=1e-6)
    assert 1.9 < ratio_x < 2.1

    # Ground footprint (width x height in metres) is the same at both scales,
    # so an area computed from pixel_area_m2 does not shrink when downsampling.
    full_area = full.shape[1] * full.shape[2] * full_prof["pixel_area_m2"]
    half_area = half.shape[1] * half.shape[2] * half_prof["pixel_area_m2"]
    assert half_area == pytest.approx(full_area, rel=1e-6)
    assert half_prof["pixel_size_m"][0] == pytest.approx(10.0 * ratio_x, rel=1e-6)


@pytest.mark.skipif(not raster_mod.HAS_RASTERIO, reason="rasterio unavailable")
def test_full_resolution_read_keeps_native_pixel_size(tmp_path):
    path = str(tmp_path / "grid.tif")
    _write_utm_grid(path)
    bbox = _bbox_inside(Affine(10.0, 0, 600000.0, 0, -10.0, 4400000.0), 200)
    _, prof = stream_cog_window(path, bbox, resampling_factor=1.0)
    assert prof["pixel_size"] == pytest.approx((10.0, 10.0))
    assert prof["pixel_area_m2"] == pytest.approx(100.0)
    assert prof["resampling_factor"] == 1.0


def test_scale_window_transform_keeps_origin():
    t = Affine(10.0, 0.0, 500000.0, 0.0, -10.0, 4400000.0)
    s = scale_window_transform(t, 101.0, 80.0, 50, 40)
    assert (s.c, s.f) == (500000.0, 4400000.0)
    assert s.a == pytest.approx(10.0 * 101.0 / 50)
    assert s.e == pytest.approx(-10.0 * 80.0 / 40)


def test_pixel_size_geographic_uses_latitude():
    # 1 arc-second grid (Copernicus DEM GLO-30 spacing) at 39.5 N.
    deg = 1.0 / 3600.0
    t = Affine(deg, 0.0, 22.0, 0.0, -deg, 39.7)
    out = pixel_size_from_transform(t, CRS.from_epsg(4326), (22.0, 39.3, 22.6, 39.7))
    assert out["pixel_size_m"][1] == pytest.approx(30.92, abs=0.01)
    assert out["pixel_size_m"][0] == pytest.approx(30.92 * math.cos(math.radians(39.5)), abs=0.01)


@pytest.mark.skipif(not raster_mod.HAS_RASTERIO, reason="rasterio unavailable")
@pytest.mark.parametrize("factor", [1.0, 0.5])
def test_box_past_raster_edge_is_clipped_not_stretched(tmp_path, factor):
    from rasterio.warp import transform_bounds
    path = str(tmp_path / "grid.tif")
    _write_utm_grid(path)  # 200 x 200 px, 10 m, x 600000-602000, y 4398000-4400000
    # Box covering the right half of the grid and the same width beyond it.
    bbox = transform_bounds("EPSG:32634", "EPSG:4326", 601000.0, 4398000.0, 603000.0, 4400000.0)
    arr, prof = stream_cog_window(path, bbox, resampling_factor=factor)
    t = prof["transform"]
    right_edge = t.c + arr.shape[2] * t.a
    assert right_edge <= 602000.0 + 1e-6
    assert prof["pixel_size_m"][0] == pytest.approx(10.0 / factor, rel=0.05)
    assert 0.0 < prof["bbox_coverage"] < 1.0


@pytest.mark.skipif(not raster_mod.HAS_RASTERIO, reason="rasterio unavailable")
def test_box_outside_raster_is_flagged_not_read(tmp_path):
    from rasterio.warp import transform_bounds
    path = str(tmp_path / "grid.tif")
    _write_utm_grid(path)
    bbox = transform_bounds("EPSG:32634", "EPSG:4326", 700000.0, 4300000.0, 701000.0, 4301000.0)
    _, prof = stream_cog_window(path, bbox, resampling_factor=0.5)
    assert prof["not_read"] is True
    assert prof["bbox_coverage"] == 0.0
