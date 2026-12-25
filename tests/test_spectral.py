"""Unit tests for spectral band indices."""

import numpy as np
import pytest
from eo_mcp.core.spectral import (
    compute_ndvi,
    compute_ndwi,
    compute_mndwi,
    compute_nbr,
    compute_evi,
    calculate_array_stats
)


def test_compute_ndvi_healthy_vegetation():
    # NIR is high (0.8), Red is low (0.1) -> NDVI should be high ~ 0.778
    nir = np.array([[0.8, 0.7], [0.85, 0.9]], dtype=np.float32)
    red = np.array([[0.1, 0.15], [0.12, 0.08]], dtype=np.float32)
    
    ndvi = compute_ndvi(nir, red)
    assert ndvi.shape == (2, 2)
    assert np.all(ndvi > 0.6)
    assert np.all(ndvi <= 1.0)


def test_compute_ndvi_water_or_barren():
    # NIR is low (0.05), Red is higher (0.1) -> NDVI should be negative
    nir = np.array([[0.05]], dtype=np.float32)
    red = np.array([[0.1]], dtype=np.float32)
    
    ndvi = compute_ndvi(nir, red)
    assert ndvi[0, 0] < 0.0


def test_compute_ndwi_water_body():
    # Green is high (0.4), NIR is low (0.05) -> NDWI > 0
    green = np.array([[0.4]], dtype=np.float32)
    nir = np.array([[0.05]], dtype=np.float32)
    
    ndwi = compute_ndwi(green, nir)
    assert ndwi[0, 0] > 0.5


def test_calculate_array_stats():
    arr = np.array([[0.2, 0.4], [0.6, 0.8]], dtype=np.float32)
    stats = calculate_array_stats(arr)
    assert stats["count"] == 4
    assert np.isclose(stats["mean"], 0.5)
    assert np.isclose(stats["min"], 0.2)
    assert np.isclose(stats["max"], 0.8)


def test_compute_mndwi_matching_and_aligned_shapes():
    green_same = np.array([[0.35, 0.08], [0.40, 0.10]], dtype=np.float32)
    swir1_same = np.array([[0.05, 0.28], [0.06, 0.30]], dtype=np.float32)
    res_same = compute_mndwi(green_same, swir1_same)
    assert res_same.shape == (2, 2)
    assert res_same[0, 0] > 0.5
    assert res_same[0, 1] < -0.5

    # 10m Green (1, 4, 4) vs 20m SWIR1 (1, 2, 2)
    green_10m = np.full((1, 4, 4), 0.32, dtype=np.float32)
    swir1_20m = np.full((1, 2, 2), 0.08, dtype=np.float32)
    res_aligned = compute_mndwi(green_10m, swir1_20m)
    assert res_aligned.shape == (4, 4)
    assert np.all(res_aligned >= -1.0) and np.all(res_aligned <= 1.0)
    assert np.allclose(res_aligned, 0.6, atol=1e-4)


def test_stream_cog_pure_python_fails_closed():
    from eo_mcp.core import raster
    if not raster.HAS_TIFFFILE:
        pytest.skip("tifffile not installed")
    with pytest.raises(Exception):
        raster._stream_cog_pure_python(
            "/nonexistent/path/that/does/not/exist.tif",
            (-0.4, 39.42, -0.34, 39.47),
            resampling_factor=0.5,
        )
