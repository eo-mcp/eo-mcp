"""Regression guard for the GDAL version bundled with rasterio.

eo-mcp's raster core runs on the GDAL build that ships inside the
rasterio wheel. The dependency floor is rasterio>=1.5.2, whose wheels
bundle GDAL 3.12.2. GDAL 3.13.4 was released on 2026-12-11, but no
rasterio wheel bundles GDAL >= 3.13 yet; the xfail test below flips to
XPASS as soon as one does, which is the signal to raise the floor again.
"""

import pytest

rasterio = pytest.importorskip("rasterio")


def _gdal_version_tuple() -> tuple[int, ...]:
    return tuple(int(part) for part in rasterio.__gdal_version__.split("."))


def test_bundled_gdal_at_least_312():
    """The installed rasterio must bundle GDAL >= 3.12 (rasterio 1.5.2 floor)."""
    assert _gdal_version_tuple() >= (3, 12), (
        f"rasterio {rasterio.__version__} bundles GDAL "
        f"{rasterio.__gdal_version__}; expected >= 3.12. "
        "Install rasterio>=1.5.2."
    )


@pytest.mark.xfail(
    reason=(
        "No rasterio wheel bundles GDAL >= 3.13 yet (newest, 1.5.2, bundles "
        "3.12.2). XPASS means a GDAL 3.13 wheel has shipped and the "
        "rasterio floor in pyproject.toml should be raised."
    ),
    strict=False,
)
def test_bundled_gdal_at_least_313():
    assert _gdal_version_tuple() >= (3, 13)
