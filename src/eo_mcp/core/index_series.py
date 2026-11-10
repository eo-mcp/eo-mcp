"""Annual spectral-index series from Sentinel-2 L2A for trend analysis.

For each year, the least-cloudy Sentinel-2 L2A scenes whose footprint covers the
area of interest inside a fixed seasonal window are read as Cloud-Optimized
GeoTIFF windows. Pixels are kept only where the Scene Classification Layer (SCL)
labels them vegetation, bare soil or unclassified (classes 4, 5, 7; plus water, 6,
for NDWI) and both reflectances are physical (0 < rho <= 1.5), which
drops no-data, saturated, dark/shadow, cloud shadow, cloud and cirrus pixels
(ESA Sentinel-2 L2A Product Specification; Main-Knorn et al. 2017). Reflectance is
scaled with each asset's own ``raster:bands`` scale and offset. A scene's value is
the mean index over its valid pixels; a year's value is the median of its scenes'
values, which resists one residual cloudy scene.

Taking one statistic per year over a fixed season, then a Theil-Sen /
Mann-Kendall trend over the years, is the annual-aggregate approach used for
greening/browning studies (de Jong et al. 2011; Forkel et al. 2013) and mirrors
RustGIS's data-cube summary-then-trend workflow (cube.reduce by year, cube.trend;
https://github.com/opengeos/RustGIS, Apache-2.0). Independent implementation.

References:
- Main-Knorn, M., et al. (2017). Sen2Cor for Sentinel-2. Proc. SPIE 10427, 1042704.
  DOI: 10.1117/12.2278218
- de Jong, R., et al. (2011). Remote Sensing of Environment, 115(2), 692-702.
  DOI: 10.1016/j.rse.2010.10.011
- Forkel, M., et al. (2013). Trend change detection in NDVI time series. Remote Sensing,
  5(5), 2113-2144. DOI: 10.3390/rs5052113
- Rouse, J. W., et al. (1974). NASA SP-351, 309-317 (NDVI).
- Gao, B.-C. (1996). Remote Sensing of Environment, 58(3), 257-266 (NDMI/NDWI-Gao).
- McFeeters, S. K. (1996). Int. J. Remote Sensing, 17(7), 1425-1432 (NDWI).
- Key, C. H., & Benson, N. C. (2006). USDA RMRS-GTR-164-CD (NBR).
"""

from __future__ import annotations

import calendar
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np

# Normalized-difference indices: name -> (band A, band B), index = (A - B) / (A + B).
INDEX_BANDS: Dict[str, Tuple[str, str]] = {
    "NDVI": ("nir", "red"),
    "NDMI": ("nir", "swir16"),
    "NBR": ("nir", "swir22"),
    "NDWI": ("green", "nir"),
}

# SCL classes kept: 4 vegetation, 5 not vegetated, 6 water, 7 unclassified.
SCL_VALID_CLASSES = (4, 5, 6, 7)
# Vegetation/moisture/burn indices also drop water (6), so a lake or sea edge in the
# AOI does not dilute a land trend; NDWI keeps it.
SCL_VALID_BY_INDEX = {
    "NDVI": (4, 5, 7),
    "NDMI": (4, 5, 7),
    "NBR": (4, 5, 7),
    "NDWI": (4, 5, 6, 7),
}
# Surface reflectance outside (0, 1.5] is not physical (dark-object noise below the
# BOA offset, saturation above); such pixels would push a normalized difference past +-1.
REFLECTANCE_VALID_RANGE = (0.0, 1.5)

MIN_VALID_FRACTION = 0.5


def scl_valid_mask(scl: np.ndarray, classes: Sequence[int] = SCL_VALID_CLASSES) -> np.ndarray:
    """True where the SCL class is one of ``classes`` (default SCL_VALID_CLASSES)."""
    return np.isin(np.asarray(scl), classes)


def resample_nearest(arr: np.ndarray, shape: Tuple[int, int]) -> np.ndarray:
    """Nearest-neighbour resize by index selection (no new values are invented)."""
    if arr.shape == tuple(shape):
        return arr
    rows = np.linspace(0, arr.shape[0] - 1, shape[0]).round().astype(int)
    cols = np.linspace(0, arr.shape[1] - 1, shape[1]).round().astype(int)
    return arr[np.ix_(rows, cols)]


def normalized_difference(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    a = np.asarray(a, dtype=np.float64)
    b = np.asarray(b, dtype=np.float64)
    denom = a + b
    with np.errstate(divide="ignore", invalid="ignore"):
        out = np.where(denom != 0, (a - b) / denom, np.nan)
    out[~np.isfinite(out)] = np.nan
    return out


def scene_index_stat(
    band_a: np.ndarray,
    band_b: np.ndarray,
    scl: np.ndarray,
    min_valid_fraction: float = MIN_VALID_FRACTION,
    scl_classes: Sequence[int] = SCL_VALID_CLASSES,
) -> Dict[str, Any]:
    """Mean index over SCL-valid pixels of one scene window (reflectance inputs).

    Returns {'value': float | None, 'valid_fraction': float, 'valid_pixels': int}.
    'value' is None when fewer than min_valid_fraction of the pixels are valid.
    """
    shape = band_a.shape
    b = resample_nearest(band_b, shape)
    s = resample_nearest(scl, shape)
    lo, hi = REFLECTANCE_VALID_RANGE
    a = np.asarray(band_a, dtype=np.float64)
    phys = (a > lo) & (a <= hi) & (b > lo) & (b <= hi)
    idx = normalized_difference(a, b)
    valid = scl_valid_mask(s, scl_classes) & phys & np.isfinite(idx)
    total = int(np.prod(shape))
    n_valid = int(valid.sum())
    frac = n_valid / total if total else 0.0
    value = float(np.mean(idx[valid])) if n_valid and frac >= min_valid_fraction else None
    return {"value": value, "valid_fraction": round(frac, 4), "valid_pixels": n_valid}


def season_window(year: int, months: Sequence[int]) -> str:
    """RFC3339 datetime range from the first day of min(months) to the last of max(months)."""
    m0, m1 = min(months), max(months)
    last = calendar.monthrange(year, m1)[1]
    return f"{year}-{m0:02d}-01T00:00:00Z/{year}-{m1:02d}-{last:02d}T23:59:59Z"


def _item_covers(item: Any, bbox: Sequence[float]) -> bool:
    try:
        from shapely.geometry import box, shape

        geom = getattr(item, "geometry", None)
        if geom:
            return bool(shape(geom).buffer(1e-9).covers(box(*bbox)))
    except Exception:
        pass
    ib = getattr(item, "bbox", None)
    if not ib:
        return False
    return ib[0] <= bbox[0] and ib[1] <= bbox[1] and ib[2] >= bbox[2] and ib[3] >= bbox[3]


def _scale_offset(asset: Any, properties: Optional[Dict[str, Any]] = None) -> Tuple[float, float]:
    """Scale and offset turning a Sentinel-2 L2A DN into surface reflectance.

    Processing baseline 04.00+ (from 2022-01-25) adds +1000 DN to L2A reflectance, which
    ``raster:bands`` describes as offset -0.1. Earth Search re-wrote many COGs with that
    offset already removed and flags them ``earthsearch:boa_offset_applied: true`` while
    keeping offset -0.1 in ``raster:bands``; applying it again would bias every pixel by
    -0.1. So the offset is used only for baseline >= 04.00 items not flagged as applied,
    and baseline < 04.00 items get none.
    """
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


def read_scene_index(
    item: Any,
    bbox: Sequence[float],
    index: str,
    read_window: Callable[[str, Tuple[float, float, float, float], float], Tuple[np.ndarray, dict]],
    resampling: float = 0.5,
) -> Dict[str, Any]:
    """Read bands A, B and SCL for one STAC item and return scene_index_stat + ids."""
    a_key, b_key = INDEX_BANDS[index]
    arrays = {}
    for key, factor in ((a_key, resampling), (b_key, resampling), ("scl", 1.0)):
        asset = item.assets.get(key)
        if asset is None:
            return {"value": None, "reason": f"asset '{key}' missing"}
        arr, profile = read_window(asset.href, tuple(bbox), factor)
        if profile.get("fallback") or profile.get("not_read"):
            return {"value": None, "reason": profile.get("reason", "window not read")}
        arr = np.asarray(arr.squeeze() if getattr(arr, "ndim", 0) == 3 else arr)
        if np.ma.isMaskedArray(arr):
            arr = np.ma.filled(arr.astype(np.float64), np.nan)
        arr = np.asarray(arr, dtype=np.float64)
        if key != "scl":
            scale, offset = _scale_offset(asset, getattr(item, "properties", None))
            nodata = 0.0
            arr = np.where(arr == nodata, np.nan, arr * scale + offset)
        if arr.ndim != 2 or arr.size == 0:
            return {"value": None, "reason": f"empty window for '{key}'"}
        arrays[key] = arr
    scl = np.nan_to_num(arrays["scl"], nan=0).astype(np.int16)
    classes = SCL_VALID_BY_INDEX.get(index, SCL_VALID_CLASSES)
    stat = scene_index_stat(arrays[a_key], arrays[b_key], scl, scl_classes=classes)
    if stat["value"] is None:
        stat["reason"] = (
            f"only {stat['valid_fraction']:.0%} of pixels clear "
            f"(SCL {list(classes)}, reflectance in (0, 1.5])"
        )
    return stat


def annual_index_series(
    bbox: Sequence[float],
    years: Sequence[int],
    months: Sequence[int],
    index: str,
    search_items: Callable[[str], List[Any]],
    read_window: Callable,
    scenes_per_year: int = 3,
    max_attempts_per_year: Optional[int] = None,
    resampling: float = 0.5,
    workers: int = 6,
) -> List[Dict[str, Any]]:
    """Build one value per year: the median of up to scenes_per_year clear-scene means.

    search_items(datetime_range) must return STAC items (with .id, .properties,
    .assets, .geometry/.bbox). Items not covering the bbox are skipped; the rest are
    tried in ascending eo:cloud_cover, then id, so results are deterministic.
    """
    index = index.upper()
    if index not in INDEX_BANDS:
        raise ValueError(f"Unsupported index '{index}'. Use one of {sorted(INDEX_BANDS)}.")
    attempts_cap = max_attempts_per_year or scenes_per_year * 2

    plans: List[Tuple[int, List[Any], str]] = []
    for y in years:
        window = season_window(y, months)
        items = [it for it in search_items(window) if _item_covers(it, bbox)]
        # One item per acquisition date (same-day duplicates from overlapping tiles).
        by_day: Dict[str, Any] = {}
        for it in sorted(items, key=lambda i: (float(i.properties.get("eo:cloud_cover", 100.0)), i.id)):
            day = str(i_dt(it))[:10]
            by_day.setdefault(day, it)
        ranked = sorted(by_day.values(), key=lambda i: (float(i.properties.get("eo:cloud_cover", 100.0)), i.id))
        plans.append((y, ranked[:attempts_cap], window))

    def _read(item):
        try:
            return read_scene_index(item, bbox, index, read_window, resampling)
        except Exception as exc:  # network / decode errors: recorded, never substituted
            return {"value": None, "reason": f"read failed: {type(exc).__name__}: {exc}"}

    flat = [(y, it) for (y, ranked, _) in plans for it in ranked]
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        stats = list(pool.map(lambda p: _read(p[1]), flat))
    by_year: Dict[int, List[Tuple[Any, Dict[str, Any]]]] = {}
    for (y, it), st in zip(flat, stats):
        by_year.setdefault(y, []).append((it, st))

    series = []
    for y, ranked, window in plans:
        used, skipped = [], []
        for it, st in by_year.get(y, []):
            rec = {
                "scene_id": it.id,
                "date": str(i_dt(it))[:10],
                "cloud_cover": it.properties.get("eo:cloud_cover"),
            }
            if st.get("value") is not None and len(used) < scenes_per_year:
                rec.update({"index_mean": round(st["value"], 5), "clear_fraction": st["valid_fraction"]})
                used.append(rec)
            elif st.get("value") is None:
                rec["skipped"] = st.get("reason", "no value")
                skipped.append(rec)
        values = [u["index_mean"] for u in used]
        series.append({
            "year": y,
            "window": window,
            "value": round(float(np.median(values)), 5) if values else None,
            "n_scenes": len(values),
            "scenes": used,
            "skipped_scenes": skipped,
            "candidates_covering_aoi": len(ranked),
        })
    return series


def i_dt(item: Any) -> str:
    dt = getattr(item, "datetime", None)
    if dt is not None:
        return dt.isoformat() if hasattr(dt, "isoformat") else str(dt)
    return str(item.properties.get("datetime", ""))
