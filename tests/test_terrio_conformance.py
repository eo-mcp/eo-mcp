"""Experimental conformance check: terrio vs rasterio (GDAL).

terrio is a pure-Rust geospatial I/O library (no C dependencies) that is
tested file by file against GDAL upstream. This spike test verifies that,
for a small deterministic GeoTIFF, terrio's Python API reports the same
shape, dtype, and CRS as rasterio and returns bit-identical band data.

The test is optional: it is skipped unless terrio is installed
(pip install "eo-mcp[terrio]"). It changes no default behaviour.
"""

import hashlib

import numpy as np
import pytest

rasterio = pytest.importorskip("rasterio")
terrio = pytest.importorskip("terrio")

from rasterio.transform import from_origin  # noqa: E402

HEIGHT, WIDTH = 40, 50
EPSG = 32633


@pytest.fixture()
def probe_tif(tmp_path):
    """Write a small deterministic single-band uint16 GeoTIFF with rasterio."""
    data = (np.arange(HEIGHT * WIDTH, dtype=np.uint32).reshape(HEIGHT, WIDTH) * 7) % 4096
    data = data.astype(np.uint16)
    path = tmp_path / "terrio_probe.tif"
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        height=HEIGHT,
        width=WIDTH,
        count=1,
        dtype="uint16",
        crs=f"EPSG:{EPSG}",
        transform=from_origin(500000, 4100000, 10, 10),
    ) as ds:
        ds.write(data, 1)
    return path, data


def _sha256(arr: np.ndarray) -> str:
    return hashlib.sha256(np.ascontiguousarray(arr).tobytes()).hexdigest()


def test_terrio_matches_rasterio(probe_tif):
    path, expected = probe_tif

    with rasterio.open(path) as ds:
        ref_shape = (ds.count, ds.height, ds.width)
        ref_dtype = ds.dtypes[0]
        ref_epsg = ds.crs.to_epsg()
        ref_band = ds.read(1)

    r = terrio.open_raster(str(path))

    # Shape and dtype parity
    assert tuple(r.shape) == ref_shape
    assert str(r.dtype) == str(ref_dtype)

    # CRS parity (terrio reports an authority string such as "EPSG:32633")
    assert str(r.crs).upper().endswith(f":{ref_epsg}")

    # Bit-identical band data
    arr = np.asarray(r.read())
    assert arr.shape == (1, HEIGHT, WIDTH)
    assert _sha256(arr[0]) == _sha256(ref_band)
    assert np.array_equal(arr[0], expected)
