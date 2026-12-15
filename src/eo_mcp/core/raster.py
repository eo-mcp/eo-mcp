"""Cloud-native COG Windowed Streaming Engine.

Leverages GDAL /vsicurl/ and rasterio windowed reads to fetch ONLY the pixels
intersecting the requested bounding box, without downloading full granules.
"""

import math
from typing import Tuple, Optional
import numpy as np
try:
    import rasterio
    from rasterio.windows import from_bounds
    from rasterio.warp import transform_bounds
    HAS_RASTERIO = True
    _RASTERIO_ERROR = None
except (ImportError, OSError) as _err:
    rasterio = None
    from_bounds = None
    transform_bounds = None
    HAS_RASTERIO = False
    _RASTERIO_ERROR = str(_err)



def stream_cog_window(
    asset_url: str,
    bbox_wgs84: Tuple[float, float, float, float],
    resampling_factor: float = 1.0
) -> Tuple[np.ndarray, dict]:
    """
    Stream only the pixel window intersecting bbox_wgs84 from a remote Cloud-Optimized GeoTIFF.

    Args:
        asset_url: Remote HTTP/S3 URL to the Cloud Optimized GeoTIFF.
        bbox_wgs84: (min_lon, min_lat, max_lon, max_lat) in EPSG:4326.
        resampling_factor: Optional downsampling factor (e.g. 0.5 for fast preview).

    Returns:
        (data_array, profile_dict)
    """
    min_lon, min_lat, max_lon, max_lat = bbox_wgs84

    if not HAS_RASTERIO:
        # rasterio is unavailable, so nothing can be read. Return an all-NaN
        # window (never invented values) and flag it so callers can reject it.
        rows, cols = 40, 50
        data = np.full((1, rows, cols), np.nan, dtype=np.float32)

        profile = {
            "driver": "GTiff",
            "height": rows,
            "width": cols,
            "count": 1,
            "dtype": "float32",
            "fallback": True,
            "not_read": True,
            "reason": f"rasterio unavailable, no pixels read: {_RASTERIO_ERROR}"
        }
        return data, profile

    # Ensure URL is accessible via GDAL /vsicurl/ if remote HTTP
    if asset_url.startswith("http://") or asset_url.startswith("https://"):
        vsicurl_url = f"/vsicurl/{asset_url}"
    else:
        vsicurl_url = asset_url

    with rasterio.Env(
        AWS_NO_SIGN_REQUEST="YES",
        GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR",
        GDAL_HTTP_MERGE_CONSECUTIVE_RANGES="YES",
        VSI_CACHE="TRUE",
        VSI_CACHE_SIZE="5000000"
    ):
        with rasterio.open(vsicurl_url) as src:
            # Reproject WGS84 bounding box to raster native CRS
            if src.crs and src.crs.to_string() != "EPSG:4326":
                left, bottom, right, top = transform_bounds(
                    "EPSG:4326", src.crs, min_lon, min_lat, max_lon, max_lat
                )
            else:
                left, bottom, right, top = min_lon, min_lat, max_lon, max_lat

            # Determine pixel window
            window = from_bounds(left, bottom, right, top, transform=src.transform)
            # Snap the window to whole native pixels so the returned grid is
            # aligned with the source grid and its transform is exact.
            window = window.round_offsets().round_lengths()
            # Clip the window to the raster extent. A box that runs past the
            # edge of a tile would otherwise be read as a shorter array (at
            # full resolution) or stretched into out_shape (when downsampling),
            # and in both cases the transform would not match the pixels.
            from rasterio.windows import Window
            requested = window
            try:
                window = window.intersection(Window(0, 0, src.width, src.height))
            except Exception:
                # rasterio raises WindowError when the box misses the raster.
                window = Window(0, 0, 0, 0)
            if window.width <= 0 or window.height <= 0:
                data = np.ma.masked_all((src.count, 1, 1), dtype=np.float32)
                profile = src.profile.copy()
                profile.update({"height": 1, "width": 1, "not_read": True,
                                "reason": "bbox does not intersect this raster",
                                "bbox_coverage": 0.0})
                return data, profile
            req_px = float(requested.width) * float(requested.height)
            bbox_coverage = round(float(window.width) * float(window.height) / req_px, 4) if req_px > 0 else 0.0
            
            # Read only the subset
            out_shape = None
            if resampling_factor != 1.0:
                out_shape = (
                    src.count,
                    max(1, int(window.height * resampling_factor)),
                    max(1, int(window.width * resampling_factor))
                )

            data = src.read(window=window, out_shape=out_shape, masked=True)

            # Compute the transform of the pixels actually returned. When the
            # read is downsampled, each output pixel covers more ground than a
            # native pixel, so the window transform must be scaled by the
            # ratio of window size to output size. Without this, the
            # transform keeps the native pixel size and any area computed
            # from it comes out too small by that ratio squared.
            win_transform = src.window_transform(window)
            out_h, out_w = int(data.shape[1]), int(data.shape[2])
            out_transform = scale_window_transform(
                win_transform, float(window.width), float(window.height), out_w, out_h
            )
            profile = src.profile.copy()
            profile.update({
                "height": out_h,
                "width": out_w,
                "transform": out_transform,
                "native_transform": src.transform,
                "resampling_factor": resampling_factor,
                "bbox_coverage": bbox_coverage,
            })
            profile.update(pixel_size_from_transform(out_transform, src.crs, bbox_wgs84))

            return data, profile


def scale_window_transform(win_transform, window_width: float, window_height: float,
                           out_width: int, out_height: int):
    """Scale a window transform so it describes an out_width x out_height grid.

    The origin (upper-left corner) is kept. Pixel width and height are
    multiplied by window_width / out_width and window_height / out_height,
    which is what rasterio's own `Affine.scale` composition does for a
    decimated read (see the rasterio "Resampling" docs).
    """
    from affine import Affine

    sx = float(window_width) / max(1, int(out_width))
    sy = float(window_height) / max(1, int(out_height))
    return win_transform @ Affine.scale(sx, sy) if hasattr(Affine, "__matmul__") else win_transform * Affine.scale(sx, sy)


def pixel_size_from_transform(transform, crs=None, bbox_wgs84=None) -> dict:
    """Pixel size of a grid in CRS units and, approximately, in metres.

    Returns {"pixel_size": (xres, yres) in CRS units, "pixel_size_m": (x_m, y_m),
    "pixel_area_m2": x_m * y_m}. For a projected CRS in metres the values are
    exact. For a geographic CRS (degrees) the metre size uses the spherical
    approximation 111,320 m per degree of latitude and 111,320 * cos(lat) m per
    degree of longitude at the centre of bbox_wgs84 (Snyder 1987, USGS
    Professional Paper 1395).
    """
    xres = abs(float(transform.a))
    yres = abs(float(transform.e))
    out = {"pixel_size": (xres, yres)}
    is_geographic = False
    try:
        is_geographic = bool(crs is not None and getattr(crs, "is_geographic", False))
    except Exception:
        is_geographic = False
    if is_geographic:
        lat = 0.0
        if bbox_wgs84 is not None:
            lat = (float(bbox_wgs84[1]) + float(bbox_wgs84[3])) / 2.0
        x_m = xres * 111320.0 * math.cos(math.radians(lat))
        y_m = yres * 111320.0
    else:
        x_m, y_m = xres, yres
    out["pixel_size_m"] = (round(x_m, 4), round(y_m, 4))
    out["pixel_area_m2"] = round(x_m * y_m, 4)
    return out
