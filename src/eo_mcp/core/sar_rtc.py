"""Calibrated Sentinel-1 backscatter on a common metric grid.

Every SAR result in the workflow tools comes from this module or is reported
as not computed. Source: Microsoft Planetary Computer "sentinel-1-rtc"
(Sentinel-1 GRD, radiometrically terrain corrected gamma0, linear power,
float32, 10 m UTM COGs), read keyless through the public SAS signing
endpoint. Sounny approved this collection as the EO-MCP SAR source
(30 Nov 2026).

Processing (all of it is reported as provenance with each result):
1. Search the collection over the box and date window (RFC 3339 interval).
2. Pick one acquisition pass: all items that share platform, relative orbit,
   orbit state and acquisition day are mosaicked (adjacent frames of one pass).
3. Warp each item onto one UTM grid covering the box with "average"
   resampling of linear power. Averaging power before the dB conversion is a
   multilook that reduces speckle (Oliver and Quegan 2004, Understanding
   Synthetic Aperture Radar Images, SciTech, ISBN 978-1891121319).
4. Convert to dB as 10 * log10(gamma0). Nodata and non-positive values stay
   NaN; nothing is filled.

References
- Small, D. (2011). Flattening gamma: Radiometric terrain correction for SAR
  imagery. IEEE TGRS 49(8), 3081-3093. doi:10.1109/TGRS.2011.2120616
- Torres, R. et al. (2012). GMES Sentinel-1 mission. Remote Sensing of
  Environment 120, 9-24. doi:10.1016/j.rse.2011.05.028
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

PC_STAC_SEARCH = "https://planetarycomputer.microsoft.com/api/stac/v1/search"
PC_SAS_SIGN = "https://planetarycomputer.microsoft.com/api/sas/v1/sign"
RTC_COLLECTION = "sentinel-1-rtc"
RTC_NODATA = -32768.0
SOURCE_LABEL = "Microsoft Planetary Computer sentinel-1-rtc (Sentinel-1 GRD, RTC gamma0, calibrated)"


# ---------------------------------------------------------------------------
# Dates and windows
# ---------------------------------------------------------------------------

def _parse_day(value: str) -> datetime:
    return datetime.fromisoformat(str(value).strip().replace("Z", "").split("T")[0])


def to_rfc3339_interval(datetime_range: str) -> str:
    """'2023-09-01/2023-09-12' or '2023-09-07' -> RFC 3339 interval in UTC."""
    text = str(datetime_range).strip()
    if "/" in text:
        start, end = text.split("/", 1)
    else:
        start, end = text, text
    s = _parse_day(start).strftime("%Y-%m-%dT00:00:00Z")
    e = _parse_day(end).strftime("%Y-%m-%dT23:59:59Z")
    return f"{s}/{e}"


def epoch_window(date_or_range: str, side: str, days: int = 12) -> str:
    """Search window for one epoch.

    A range is used as given. A single date becomes [date, date + days] for the
    post-event side and [date - days, date] for the pre-event side. Twelve days
    is the Sentinel-1A repeat cycle (Torres et al. 2012); Sentinel-1B stopped
    in December 2021, so later pairs usually need the full cycle.
    """
    text = str(date_or_range).strip()
    if "/" in text:
        return text
    d = _parse_day(text)
    if side == "post":
        return f"{d:%Y-%m-%d}/{(d + timedelta(days=days)):%Y-%m-%d}"
    return f"{(d - timedelta(days=days)):%Y-%m-%d}/{d:%Y-%m-%d}"


# ---------------------------------------------------------------------------
# Grid
# ---------------------------------------------------------------------------

def utm_epsg_for_bbox(bbox: Sequence[float]) -> int:
    lon = (float(bbox[0]) + float(bbox[2])) / 2.0
    lat = (float(bbox[1]) + float(bbox[3])) / 2.0
    zone = int(math.floor((lon + 180.0) / 6.0)) + 1
    zone = min(max(zone, 1), 60)
    return (32600 if lat >= 0 else 32700) + zone


def make_grid(bbox: Sequence[float], resolution_m: float = 20.0, max_side_px: int = 2500) -> Dict[str, Any]:
    """A north-up UTM grid that covers bbox. Pixel size grows if the box would
    exceed max_side_px on its longer side."""
    from rasterio.warp import transform_bounds
    from affine import Affine

    epsg = utm_epsg_for_bbox(bbox)
    left, bottom, right, top = transform_bounds("EPSG:4326", f"EPSG:{epsg}", *[float(v) for v in bbox])
    res = float(resolution_m)
    longest = max(right - left, top - bottom)
    if longest / res > max_side_px:
        res = math.ceil(longest / max_side_px)
    left = math.floor(left / res) * res
    top = math.ceil(top / res) * res
    width = int(math.ceil((right - left) / res))
    height = int(math.ceil((top - bottom) / res))
    gl, gb, gr, gt = transform_bounds(f"EPSG:{epsg}", "EPSG:4326", left, top - height * res, left + width * res, top)
    return {
        "bbox_wgs84": (gl, gb, gr, gt),
        "crs": f"EPSG:{epsg}",
        "transform": Affine(res, 0.0, left, 0.0, -res, top),
        "width": width,
        "height": height,
        "pixel_size_m": res,
        "pixel_area_m2": res * res,
    }


def read_on_grid(href: str, grid: Dict[str, Any], resampling: str = "average",
                 src_nodata: Optional[float] = None) -> np.ndarray:
    """Warp one remote COG onto grid. Pixels outside the source are NaN."""
    import rasterio
    from rasterio.vrt import WarpedVRT
    from rasterio.enums import Resampling

    url = f"/vsicurl/{href}" if href.startswith(("http://", "https://")) else href
    with rasterio.Env(
        AWS_NO_SIGN_REQUEST="YES",
        GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR",
        GDAL_HTTP_MERGE_CONSECUTIVE_RANGES="YES",
        GDAL_HTTP_MAX_RETRY="3",
        GDAL_HTTP_RETRY_DELAY="2",
        VSI_CACHE="TRUE",
    ):
        with rasterio.open(url) as src:
            nod = src_nodata if src_nodata is not None else src.nodata
            with WarpedVRT(
                src,
                crs=grid["crs"],
                transform=grid["transform"],
                width=grid["width"],
                height=grid["height"],
                resampling=getattr(Resampling, resampling),
                src_nodata=nod,
                nodata=np.nan,
                dtype="float32",
            ) as vrt:
                arr = vrt.read(1).astype(np.float32)
    if nod is not None and np.isfinite(nod):
        arr = np.where(arr == nod, np.nan, arr)
    return arr


# ---------------------------------------------------------------------------
# Catalog
# ---------------------------------------------------------------------------

def _bbox_coverage(scene_bbox, aoi_bbox) -> float:
    try:
        ix = max(0.0, min(scene_bbox[2], aoi_bbox[2]) - max(scene_bbox[0], aoi_bbox[0]))
        iy = max(0.0, min(scene_bbox[3], aoi_bbox[3]) - max(scene_bbox[1], aoi_bbox[1]))
        area = (aoi_bbox[2] - aoi_bbox[0]) * (aoi_bbox[3] - aoi_bbox[1])
        return float(ix * iy / area) if area > 0 else 0.0
    except Exception:
        return 0.0


def search_rtc(bbox: Sequence[float], datetime_range: str, limit: int = 100,
               timeout: float = 60.0) -> Dict[str, Any]:
    """Search Planetary Computer sentinel-1-rtc. Returns {"features": [...]} or {"error": ...}."""
    import httpx

    try:
        resp = httpx.post(
            PC_STAC_SEARCH,
            json={
                "collections": [RTC_COLLECTION],
                "bbox": [float(v) for v in bbox],
                "datetime": to_rfc3339_interval(datetime_range),
                "limit": int(limit),
            },
            timeout=timeout,
        )
    except Exception as exc:
        return {"error": f"Planetary Computer search failed: {exc}"}
    if resp.status_code != 200:
        return {"error": f"Planetary Computer {RTC_COLLECTION} search returned HTTP {resp.status_code}: {resp.text[:200]}"}
    return {"features": resp.json().get("features", [])}


def _pass_key(feat: Dict[str, Any]) -> Tuple:
    p = feat.get("properties", {}) or {}
    return (
        str(p.get("platform", "")),
        p.get("sat:relative_orbit"),
        str(p.get("sat:orbit_state", "")),
        str(p.get("datetime", ""))[:10],
    )


def group_passes(features: List[Dict[str, Any]], aoi_bbox: Sequence[float], polarization: str = "vv") -> List[Dict[str, Any]]:
    """Group items into acquisition passes (same platform, relative orbit,
    orbit state and UTC day) and score each pass by box coverage."""
    groups: Dict[Tuple, List[Dict[str, Any]]] = {}
    for feat in features or []:
        if polarization not in (feat.get("assets") or {}):
            continue
        groups.setdefault(_pass_key(feat), []).append(feat)
    passes = []
    for key, items in groups.items():
        # Coverage of the union of item boxes, bounded by 1.
        cov = min(1.0, sum(_bbox_coverage(it.get("bbox") or [0, 0, 0, 0], aoi_bbox) for it in items))
        if cov <= 0.0:
            continue
        times = sorted(str((it.get("properties") or {}).get("datetime", "")) for it in items)
        passes.append({
            "key": key,
            "items": items,
            "coverage": round(cov, 3),
            "datetime": times[0],
            "platform": key[0],
            "relative_orbit": key[1],
            "orbit_state": key[2],
        })
    return passes


def choose_post_pass(passes: List[Dict[str, Any]], not_before: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
    """Earliest pass that covers (nearly) the whole box; partial passes only if none does."""
    cands = []
    for p in passes:
        when = _parse_day(p["datetime"])
        if not_before is not None and when.date() < not_before.date():
            continue
        cands.append(((p["coverage"] < 0.99, p["datetime"], -p["coverage"]), p))
    if not cands:
        return None
    cands.sort(key=lambda c: c[0])
    return cands[0][1]


def choose_pre_pass(passes: List[Dict[str, Any]], post: Optional[Dict[str, Any]],
                    not_after: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
    """Latest pass before the event, preferring the post pass's relative orbit
    and orbit state so both dates share the viewing geometry (repeat-pass
    change detection; Bazi et al. 2005, IEEE TGRS 43(4), 874-887,
    doi:10.1109/TGRS.2004.842441)."""
    cands = []
    for p in passes:
        when = _parse_day(p["datetime"])
        if not_after is not None and when.date() > not_after.date():
            continue
        same_geom = post is not None and p["relative_orbit"] == post["relative_orbit"] and p["orbit_state"] == post["orbit_state"]
        # Sort key: same geometry first, full coverage first, then latest.
        cands.append(((not same_geom, p["coverage"] < 0.99, -_parse_day(p["datetime"]).timestamp()), p))
    if not cands:
        return None
    cands.sort(key=lambda c: c[0])
    return cands[0][1]


def _sign(href: str, timeout: float = 60.0) -> str:
    import httpx

    r = httpx.get(PC_SAS_SIGN, params={"href": href}, timeout=timeout)
    r.raise_for_status()
    return r.json()["href"]


def linear_to_db_nan(arr: np.ndarray) -> np.ndarray:
    a = np.asarray(arr, dtype=np.float32)
    a = np.where(~np.isfinite(a) | (a <= 0.0), np.nan, a)
    with np.errstate(divide="ignore", invalid="ignore"):
        return (10.0 * np.log10(a)).astype(np.float32)


def read_pass_db(pass_: Dict[str, Any], grid: Dict[str, Any], polarization: str = "vv") -> Dict[str, Any]:
    """Mosaic all items of one pass onto grid and return gamma0 in dB with provenance."""
    mosaic = np.full((grid["height"], grid["width"]), np.nan, dtype=np.float32)
    ids = []
    for feat in sorted(pass_["items"], key=lambda f: str((f.get("properties") or {}).get("datetime", ""))):
        asset = feat["assets"][polarization]
        nod = ((asset.get("raster:bands") or [{}])[0] or {}).get("nodata", RTC_NODATA)
        lin = read_on_grid(_sign(asset["href"]), grid, resampling="average",
                           src_nodata=float(nod) if nod is not None else RTC_NODATA)
        fill = ~np.isfinite(mosaic) & np.isfinite(lin) & (lin > 0)
        mosaic[fill] = lin[fill]
        ids.append(feat.get("id"))
    db = linear_to_db_nan(mosaic)
    valid = float(np.mean(np.isfinite(db))) if db.size else 0.0
    return {
        "db": db,
        "provenance": {
            "source": SOURCE_LABEL,
            "collection": RTC_COLLECTION,
            "scene_ids": ids,
            "datetime_utc": pass_["datetime"],
            "platform": pass_["platform"],
            "relative_orbit": pass_["relative_orbit"],
            "orbit_state": pass_["orbit_state"],
            "polarization": polarization.upper(),
            "bbox_coverage_estimate": pass_["coverage"],
            "valid_pixel_fraction": round(valid, 4),
            "processing": (
                f"RTC gamma0 linear power warped to {grid['crs']} at {grid['pixel_size_m']} m "
                "with average resampling (multilook), mosaicked per pass, then 10*log10; nodata kept as NaN"
            ),
        },
    }


def read_rtc_pair(bbox: Sequence[float], pre: str, post: str, polarization: str = "vv",
                  resolution_m: float = 20.0) -> Dict[str, Any]:
    """Calibrated pre/post backscatter on one grid.

    Returns {"status": "ok", "pre_db", "post_db", "grid", "pre", "post"} or
    {"status": "no_data" | "not_computed", "reason": ...}. Never invents pixels.
    """
    post_win = epoch_window(post, "post")
    pre_win = epoch_window(pre, "pre")
    post_search = search_rtc(bbox, post_win)
    if "error" in post_search:
        return {"status": "not_computed", "reason": post_search["error"], "post_window": post_win}
    pre_search = search_rtc(bbox, pre_win)
    if "error" in pre_search:
        return {"status": "not_computed", "reason": pre_search["error"], "pre_window": pre_win}

    post_start = _parse_day(post_win.split("/")[0])
    pre_end = _parse_day(pre_win.split("/")[1])
    post_pass = choose_post_pass(group_passes(post_search["features"], bbox, polarization), not_before=post_start)
    if post_pass is None:
        return {"status": "no_data", "reason": f"No {RTC_COLLECTION} {polarization.upper()} scene covers this box in {post_win}.", "post_window": post_win}
    pre_pass = choose_pre_pass(group_passes(pre_search["features"], bbox, polarization), post_pass, not_after=pre_end)
    if pre_pass is None:
        return {"status": "no_data", "reason": f"No {RTC_COLLECTION} {polarization.upper()} scene covers this box in {pre_win}.", "pre_window": pre_win}
    if pre_pass["datetime"] >= post_pass["datetime"]:
        return {"status": "not_computed", "reason": "The pre-event pass is not earlier than the post-event pass.",
                "pre_datetime_utc": pre_pass["datetime"], "post_datetime_utc": post_pass["datetime"]}

    try:
        grid = make_grid(bbox, resolution_m=resolution_m)
        pre_r = read_pass_db(pre_pass, grid, polarization)
        post_r = read_pass_db(post_pass, grid, polarization)
    except Exception as exc:
        return {"status": "not_computed", "reason": f"Calibrated RTC pixels could not be read: {exc}"}

    both = np.isfinite(pre_r["db"]) & np.isfinite(post_r["db"])
    if not np.any(both):
        return {"status": "no_data", "reason": "The pre and post passes share no valid pixels over this box.",
                "pre": pre_r["provenance"], "post": post_r["provenance"]}
    same_geom = (pre_pass["relative_orbit"] == post_pass["relative_orbit"]
                 and pre_pass["orbit_state"] == post_pass["orbit_state"])
    return {
        "status": "ok",
        "pre_db": pre_r["db"],
        "post_db": post_r["db"],
        "grid": grid,
        "pre": pre_r["provenance"],
        "post": post_r["provenance"],
        "same_viewing_geometry": bool(same_geom),
        "common_valid_fraction": round(float(np.mean(both)), 4),
        "pre_window": pre_win,
        "post_window": post_win,
    }
