"""Sentinel-2 L2A surface reflectance on a common metric grid.

Used where two dates must be compared pixel by pixel (change detection), so
both dates are warped onto the same UTM grid instead of being index-matched.

Processing, reported with every result:
- Earth Search sentinel-2-l2a; the scene with full box coverage and lowest
  cloud cover in the window is used.
- DN to reflectance with the asset's raster:bands scale and offset. The
  processing-baseline 04.00 offset (-0.1) is applied only when Earth Search has
  not already removed it (property earthsearch:boa_offset_applied) and the
  baseline is 04.00 or later (ESA, Sentinel-2 L2A product specification,
  processing baseline 04.00, January 2022).
- Pixels flagged by the Sen2Cor scene classification (SCL) as no data (0),
  saturated (1), cloud shadow (3), cloud medium/high probability (8, 9) or
  thin cirrus (10) are set to NaN (Main-Knorn, M. et al. 2017, Sen2Cor for
  Sentinel-2, Proc. SPIE 10427, doi:10.1117/12.2278218).
- Reflectance bands are warped with bilinear resampling and SCL with nearest
  neighbour.
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Sequence

import numpy as np

from eo_mcp.config import EARTH_SEARCH_STAC_URL
from eo_mcp.core.sar_rtc import read_on_grid, _bbox_coverage

# Awesome Spectral Indices band letters -> Earth Search asset keys.
ASI_TO_EARTH_SEARCH = {
    "B": "blue", "G": "green", "R": "red", "N": "nir", "N2": "nir08",
    "RE1": "rededge1", "RE2": "rededge2", "RE3": "rededge3",
    "S1": "swir16", "S2": "swir22", "WV": "nir09", "A": "coastal",
}
SCL_MASK_CLASSES = (0, 1, 3, 8, 9, 10)


def scale_offset(asset: Any, properties: Optional[Dict[str, Any]] = None):
    props = properties or {}
    bands = (getattr(asset, "extra_fields", None) or {}).get("raster:bands") or []
    b0 = bands[0] if bands else {}
    scale = float(b0.get("scale", 0.0001 if bands else 1.0))
    offset = float(b0.get("offset", 0.0))
    if props.get("earthsearch:boa_offset_applied") is True:
        return scale, 0.0
    baseline = props.get("s2:processing_baseline")
    try:
        if baseline is not None and float(baseline) < 4.0:
            return scale, 0.0
    except (TypeError, ValueError):
        pass
    return scale, offset


def choose_scene(bbox: Sequence[float], datetime_range: str, max_cloud: float = 60.0):
    from pystac_client import Client

    client = Client.open(EARTH_SEARCH_STAC_URL)
    items = list(client.search(
        collections=["sentinel-2-l2a"], bbox=list(bbox), datetime=datetime_range,
        query={"eo:cloud_cover": {"lt": max_cloud}}, max_items=60,
    ).items())
    if not items:
        return None
    def key(it):
        cov = _bbox_coverage(it.bbox, bbox)
        return (cov < 0.99, it.properties.get("eo:cloud_cover", 100.0), -cov)
    return sorted(items, key=key)[0]


def read_bands_on_grid(item, letters: Sequence[str], grid: Dict[str, Any], bbox: Sequence[float]) -> Dict[str, Any]:
    """Reflectance arrays keyed by ASI band letter, cloud-masked with SCL."""
    bands: Dict[str, np.ndarray] = {}
    for letter in letters:
        key = ASI_TO_EARTH_SEARCH.get(letter)
        if key is None or key not in item.assets:
            return {"status": "not_computed", "reason": f"Sentinel-2 has no asset for band '{letter}'."}
        asset = item.assets[key]
        scale, offset = scale_offset(asset, item.properties)
        dn = read_on_grid(asset.href, grid, resampling="bilinear", src_nodata=0.0)
        bands[letter] = (dn * scale + offset).astype(np.float32)
    masked_fraction = None
    if "scl" in item.assets:
        scl = read_on_grid(item.assets["scl"].href, grid, resampling="nearest", src_nodata=0.0)
        bad = ~np.isfinite(scl) | np.isin(np.nan_to_num(scl, nan=0).astype(int), SCL_MASK_CLASSES)
        for letter in bands:
            bands[letter] = np.where(bad, np.nan, bands[letter])
        masked_fraction = round(float(np.mean(bad)), 4)
    valid = np.all([np.isfinite(b) for b in bands.values()], axis=0)
    return {
        "status": "ok",
        "bands": bands,
        "provenance": {
            "source": "Earth Search sentinel-2-l2a",
            "scene_id": item.id,
            "datetime_utc": item.properties.get("datetime"),
            "cloud_cover_percent": item.properties.get("eo:cloud_cover"),
            "processing_baseline": item.properties.get("s2:processing_baseline"),
            "boa_offset_applied_by_provider": item.properties.get("earthsearch:boa_offset_applied"),
            "bbox_coverage_estimate": round(_bbox_coverage(item.bbox, bbox), 3),
            "scl_masked_fraction": masked_fraction,
            "valid_pixel_fraction": round(float(np.mean(valid)), 4),
            "processing": (
                f"DN*scale+offset to reflectance, warped to {grid['crs']} at {grid['pixel_size_m']} m "
                "(bilinear), SCL classes 0,1,3,8,9,10 masked"
            ),
        },
    }
