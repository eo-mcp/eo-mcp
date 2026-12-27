"""
Sentinel-1 Synthetic Aperture Radar (SAR) Backscatter & Flood Detection Engine.

References:
- Twele, A., Cao, W., Plank, S., & Martinis, S. (2016). Sentinel-1-based flood mapping:
  A fully automated processing chain. International Journal of Remote Sensing, 37(13),
  2990-3004. DOI: 10.1080/01431161.2016.1192304
- Bioresita, F., Puissant, A., Stumpf, A., & Malet, J.-P. (2018). A method for automatic
  and rapid mapping of water surfaces from Sentinel-1 imagery. Remote Sensing, 10(2),
  217. DOI: 10.3390/rs10020217
"""

from typing import Dict, Any, Tuple
import numpy as np


def linear_to_db(linear_amplitude: np.ndarray) -> np.ndarray:
    """
    Convert SAR linear amplitude or intensity to decibels (dB):
    sigma0_dB = 10 * log10(intensity + epsilon)
    """
    linear = np.maximum(linear_amplitude.astype(np.float32), 1e-6)
    return 10.0 * np.log10(linear)


def detect_water_mask(
    sar_db: np.ndarray,
    threshold_db: float = -16.0
) -> Tuple[np.ndarray, Dict[str, Any]]:
    """
    Threshold SAR backscatter to identify specular water reflection (calm water).
    Calm open water reflects radar pulses specularly away from the sensor, appearing dark (typically < -16 dB).

    Returns:
        (water_mask_boolean, summary_stats)

    References:
    - Twele et al. (2016). International Journal of Remote Sensing, 37(13), 2990-3004.
      DOI: 10.1080/01431161.2016.1192304
    - Bioresita et al. (2018). Remote Sensing, 10(2), 217.
      DOI: 10.3390/rs10020217
    """
    water_mask = (sar_db < threshold_db) & (~np.isnan(sar_db))
    total_valid = np.sum(~np.isnan(sar_db))
    water_pixels = np.sum(water_mask)

    water_percent = (water_pixels / total_valid * 100.0) if total_valid > 0 else 0.0

    return water_mask, {
        "threshold_db": threshold_db,
        "water_pixel_count": int(water_pixels),
        "total_valid_pixels": int(total_valid),
        "water_coverage_percentage": round(float(water_percent), 2),
        "mean_backscatter_db": round(float(np.nanmean(sar_db)), 2)
    }


# ---------------------------------------------------------------------------
# Calibrated backscatter source
# ---------------------------------------------------------------------------
# Public Sentinel-1 GRD COGs (Earth Search, CDSE) hold uncalibrated digital
# numbers. Thresholding those in "dB" is meaningless, so water is only mapped
# from radiometrically calibrated data: the Planetary Computer sentinel-1-rtc
# collection (gamma0, radiometric terrain corrected, linear power, float32),
# read keyless through the public SAS signing endpoint.

PC_STAC_SEARCH = "https://planetarycomputer.microsoft.com/api/stac/v1/search"
PC_SAS_SIGN = "https://planetarycomputer.microsoft.com/api/sas/v1/sign"
RTC_COLLECTION = "sentinel-1-rtc"
RTC_NODATA = -32768.0


def _bbox_coverage(scene_bbox, aoi_bbox) -> float:
    try:
        ix = max(0.0, min(scene_bbox[2], aoi_bbox[2]) - max(scene_bbox[0], aoi_bbox[0]))
        iy = max(0.0, min(scene_bbox[3], aoi_bbox[3]) - max(scene_bbox[1], aoi_bbox[1]))
        area = (aoi_bbox[2] - aoi_bbox[0]) * (aoi_bbox[3] - aoi_bbox[1])
        return float(ix * iy / area) if area > 0 else 0.0
    except Exception:
        return 0.0


def rtc_linear_to_db(values: np.ndarray, nodata: float = RTC_NODATA) -> np.ndarray:
    """Convert calibrated linear backscatter (power) to dB, keeping nodata and
    non-positive values as NaN instead of clamping them to a fake floor."""
    arr = np.ma.filled(values.astype(np.float32), np.nan) if np.ma.isMaskedArray(values) else values.astype(np.float32)
    arr = np.where((arr == nodata) | ~np.isfinite(arr) | (arr <= 0.0), np.nan, arr)
    with np.errstate(divide="ignore", invalid="ignore"):
        return (10.0 * np.log10(arr)).astype(np.float32)


def choose_rtc_scene(features, aoi_bbox):
    """Pick the scene covering most of the box; ties go to the earliest acquisition."""
    ranked = []
    for feat in features or []:
        cov = _bbox_coverage(feat.get("bbox") or [0, 0, 0, 0], aoi_bbox)
        if cov <= 0.0 or "vv" not in (feat.get("assets") or {}):
            continue
        ranked.append((-round(cov, 3), str(feat.get("properties", {}).get("datetime", "")), feat))
    if not ranked:
        return None
    ranked.sort(key=lambda r: (r[0], r[1]))
    return ranked[0][2]


def read_sentinel1_rtc_db(
    bbox,
    datetime_range: str,
    polarization: str = "vv",
    max_side_px: int = 2000,
    http_timeout: float = 40.0,
) -> Dict[str, Any]:
    """Read calibrated Sentinel-1 RTC backscatter (dB) over bbox from Planetary Computer.

    Returns {"db": array, "scene": {...}} on success, or {"error": "..."}.
    Never returns invented pixels.
    """
    import httpx
    from eo_mcp.providers.cdse import to_rfc3339_interval
    from eo_mcp.core.raster import stream_cog_window

    try:
        resp = httpx.post(
            PC_STAC_SEARCH,
            json={
                "collections": [RTC_COLLECTION],
                "bbox": list(bbox),
                "datetime": to_rfc3339_interval(datetime_range),
                "limit": 20,
            },
            timeout=http_timeout,
        )
        if resp.status_code != 200:
            return {"error": f"Planetary Computer {RTC_COLLECTION} search returned HTTP {resp.status_code}: {resp.text[:200]}"}
        feat = choose_rtc_scene(resp.json().get("features", []), bbox)
        if feat is None:
            return {"error": f"No Planetary Computer {RTC_COLLECTION} scene covers this box in {datetime_range}."}

        asset = feat["assets"][polarization]
        signed = httpx.get(PC_SAS_SIGN, params={"href": asset["href"]}, timeout=http_timeout)
        signed.raise_for_status()
        href = signed.json()["href"]

        # Keep the read bounded: ~0.1 deg is ~1000 px at 10 m.
        span_deg = max(bbox[2] - bbox[0], bbox[3] - bbox[1])
        approx_px = span_deg * 111_000.0 / 10.0
        factor = min(1.0, max_side_px / approx_px) if approx_px > 0 else 1.0
        raw, profile = stream_cog_window(href, tuple(bbox), resampling_factor=factor)
        if profile.get("fallback") or profile.get("not_read"):
            return {"error": f"No RTC pixels were read: {profile.get('reason', 'raster read fallback')}"}
        if raw.ndim == 3:
            raw = raw[0]
        nodata = ((asset.get("raster:bands") or [{}])[0] or {}).get("nodata", RTC_NODATA)
        db = rtc_linear_to_db(raw, nodata=float(nodata) if nodata is not None else RTC_NODATA)
        props = feat.get("properties", {})
        pixel_m = 10.0 / factor if factor > 0 else None
        transform = profile.get("transform")
        crs = profile.get("crs")
        if transform is not None and crs is not None and getattr(crs, "is_projected", False):
            # stream_cog_window returns the full-resolution window transform
            # even when it reads a decimated out_shape, so scale by the factor.
            pixel_m = float((abs(transform.a) * abs(transform.e)) ** 0.5) / factor
        return {
            "db": db,
            "scene": {
                "id": feat.get("id"),
                "datetime": props.get("datetime"),
                "orbit_state": props.get("sat:orbit_state"),
                "polarization": polarization.upper(),
                "aoi_coverage": round(_bbox_coverage(feat.get("bbox"), bbox), 3),
                "pixel_size_m": round(pixel_m, 1) if pixel_m else None,
            },
        }
    except Exception as exc:
        return {"error": f"Calibrated RTC read failed: {exc}"}
