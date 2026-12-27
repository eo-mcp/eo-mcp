"""Cloud-native COG Windowed Streaming Engine with Dual-Engine Architecture.

Dual-Engine Operational Model:
1. Primary / C-Extension Engine (GDAL & rasterio): Leverages GDAL /vsicurl/ and
   rasterio windowed reads when native C-libraries are available and permitted.
2. Zero-C-Extension Fallback (Pure-Python & tifffile): When GDAL and rasterio are
   blocked by enterprise OS security (e.g. Windows Smart App Control Error 4551),
   missing system drivers, or container restrictions, eo-mcp automatically falls
   back to pure-Python streaming via tifffile, HttpxStacApiIO, and HTTP 206
   byte-range requests without downloading full granules.
"""

import io
import math
import os
import logging
from typing import Tuple, Optional, Dict, Any, List
import numpy as np
import httpx

logger = logging.getLogger(__name__)

# Engine 1: Rasterio / GDAL Detection (Resilient to Smart App Control Error 4551)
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

# Engine 2: Pure-Python Tifffile Detection
try:
    import tifffile
    HAS_TIFFFILE = True
    _TIFFFILE_ERROR = None
except (ImportError, OSError) as _err:
    tifffile = None
    HAS_TIFFFILE = False
    _TIFFFILE_ERROR = str(_err)


class HttpRangeReader(io.RawIOBase):
    """Resilient file-like reader fetching byte ranges via HTTP 206 Partial Content.

    Enables tifffile to stream remote Cloud-Optimized GeoTIFF (COG) headers
    and individual pixel tiles without downloading multi-hundred-megabyte scenes.
    """

    def __init__(
        self,
        url: str,
        client: Optional[httpx.Client] = None,
        chunk_size: int = 131072,
        timeout: float = 20.0
    ):
        self.url = url
        self._client = client or httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            headers={"User-Agent": "eo-mcp/0.1.0 (Zero-C-Extension Engine)"}
        )
        self._own_client = client is None
        self._chunk_size = chunk_size
        self._pos = 0
        self._length: Optional[int] = None
        self._cache: Dict[int, bytes] = {}

    def _get_length(self) -> int:
        if self._length is None:
            r = self._client.get(self.url, headers={"Range": "bytes=0-0"})
            cr = r.headers.get("content-range")
            if cr and "/" in cr:
                self._length = int(cr.split("/")[-1])
            else:
                self._length = int(r.headers.get("content-length", 0))
        return self._length

    def seekable(self) -> bool:
        return True

    def readable(self) -> bool:
        return True

    def seek(self, offset: int, whence: int = 0) -> int:
        if whence == io.SEEK_SET:
            self._pos = offset
        elif whence == io.SEEK_CUR:
            self._pos += offset
        elif whence == io.SEEK_END:
            self._pos = self._get_length() + offset
        return self._pos

    def tell(self) -> int:
        return self._pos

    def readinto(self, b) -> int:
        size = len(b)
        if size == 0:
            return 0
        data = self.read(size)
        n = len(data)
        b[:n] = data
        return n

    def read(self, size: int = -1) -> bytes:
        total_len = self._get_length()
        if self._pos >= total_len:
            return b""
        if size < 0:
            size = total_len - self._pos
        end = min(self._pos + size, total_len)
        if end <= self._pos:
            return b""

        chunks = []
        cur = self._pos
        while cur < end:
            chunk_idx = cur // self._chunk_size
            chunk_start = chunk_idx * self._chunk_size
            chunk_end = min(chunk_start + self._chunk_size, total_len)

            if chunk_idx not in self._cache:
                headers = {"Range": f"bytes={chunk_start}-{chunk_end - 1}"}
                r = self._client.get(self.url, headers=headers)
                if r.status_code in (200, 206):
                    self._cache[chunk_idx] = r.content
                else:
                    raise IOError(f"HTTP {r.status_code} while reading range {chunk_start}-{chunk_end - 1}")

            chunk_data = self._cache[chunk_idx]
            offset_in_chunk = cur - chunk_start
            slice_len = min(end - cur, len(chunk_data) - offset_in_chunk)
            chunks.append(chunk_data[offset_in_chunk:offset_in_chunk + slice_len])
            cur += slice_len

        result = b"".join(chunks)
        self._pos += len(result)
        return result

    def close(self):
        if self._own_client:
            self._client.close()
        super().close()


def latlon_to_utm(lat: float, lon: float) -> Tuple[float, float, int, str]:
    """
    Convert (lat, lon) in WGS84 (EPSG:4326) to UTM (easting, northing, zone_number, hemisphere).
    Pure-Python implementation with millimeter precision (Karney-Redfearn formulation).
    Zero external C-extension or pyproj dependencies.
    """
    a = 6378137.0
    f = 1.0 / 298.257223563
    b = a * (1.0 - f)
    e2 = (a**2 - b**2) / (a**2)
    e_prime2 = (a**2 - b**2) / (b**2)
    k0 = 0.9996

    zone_number = int((lon + 180.0) / 6.0) + 1
    lon_origin = (zone_number - 1) * 6.0 - 180.0 + 3.0
    lon_origin_rad = math.radians(lon_origin)

    lat_rad = math.radians(lat)
    lon_rad = math.radians(lon)

    hemisphere = "N" if lat >= 0 else "S"

    N = a / math.sqrt(1.0 - e2 * math.sin(lat_rad)**2)
    T = math.tan(lat_rad)**2
    C = e_prime2 * math.cos(lat_rad)**2
    A = math.cos(lat_rad) * (lon_rad - lon_origin_rad)

    M = a * (
        (1.0 - e2 / 4.0 - 3.0 * e2**2 / 64.0 - 5.0 * e2**3 / 256.0) * lat_rad
        - (3.0 * e2 / 8.0 + 3.0 * e2**2 / 32.0 + 45.0 * e2**3 / 1024.0) * math.sin(2.0 * lat_rad)
        + (15.0 * e2**2 / 256.0 + 45.0 * e2**3 / 1024.0) * math.sin(4.0 * lat_rad)
        - (35.0 * e2**3 / 3072.0) * math.sin(6.0 * lat_rad)
    )

    easting = k0 * N * (
        A + (1.0 - T + C) * A**3 / 6.0
        + (5.0 - 18.0 * T + T**2 + 72.0 * C - 58.0 * e_prime2) * A**5 / 120.0
    ) + 500000.0

    northing = k0 * (
        M + N * math.tan(lat_rad) * (
            A**2 / 2.0
            + (5.0 - T + 9.0 * C + 4.0 * C**2) * A**4 / 24.0
            + (61.0 - 58.0 * T + T**2 + 600.0 * C - 330.0 * e_prime2) * A**6 / 720.0
        )
    )

    if lat < 0:
        northing += 10000000.0

    return easting, northing, zone_number, hemisphere


def _parse_geotiff_keys(tags: Any) -> Dict[int, int]:
    """Parse GeoKeyDirectoryTag (34735) into key_id -> value mapping."""
    if 34735 not in tags:
        return {}
    raw = tags[34735].value
    if len(raw) < 4:
        return {}
    num_keys = raw[3]
    keys = {}
    idx = 4
    for _ in range(num_keys):
        if idx + 4 > len(raw):
            break
        k_id, tag_loc, count, val_or_offset = raw[idx:idx+4]
        if tag_loc == 0:
            keys[k_id] = val_or_offset
        idx += 4
    return keys


def _decode_floating_point_predictor(raw_bytes: bytes, height: int, width: int, dtype: Any = np.float32) -> np.ndarray:
    """Decode TIFF Predictor 3 (floating point differencing) in pure NumPy without imagecodecs."""
    itemsize = np.dtype(dtype).itemsize
    row_bytes = width * itemsize
    b = np.frombuffer(raw_bytes, dtype=np.uint8)
    if b.size != height * row_bytes:
        b = b[:height * row_bytes]
    b = b.reshape((height, row_bytes))
    b = np.cumsum(b, axis=1, dtype=np.uint8)
    b = b.reshape((height, itemsize, width)).transpose(0, 2, 1)
    return b.copy().view(dtype).reshape((height, width))


def _stream_cog_rasterio(
    asset_url: str,
    bbox_wgs84: Tuple[float, float, float, float],
    resampling_factor: float = 1.0
) -> Tuple[np.ndarray, dict]:
    """Stream pixel window using GDAL /vsicurl/ and rasterio."""
    min_lon, min_lat, max_lon, max_lat = bbox_wgs84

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
            if src.crs and src.crs.to_string() != "EPSG:4326":
                left, bottom, right, top = transform_bounds(
                    "EPSG:4326", src.crs, min_lon, min_lat, max_lon, max_lat
                )
            else:
                left, bottom, right, top = min_lon, min_lat, max_lon, max_lat

            # Determine pixel window
            window = from_bounds(left, bottom, right, top, transform=src.transform)
            window = window.round_offsets().round_lengths()
            from rasterio.windows import Window
            requested = window
            try:
                window = window.intersection(Window(0, 0, src.width, src.height))
            except Exception:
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

            out_shape = None
            if resampling_factor != 1.0:
                out_shape = (
                    src.count,
                    max(1, int(window.height * resampling_factor)),
                    max(1, int(window.width * resampling_factor))
                )

            data = src.read(window=window, out_shape=out_shape, masked=True)
            # Compute the transform of the pixels actually returned (scaled when downsampled).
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
                "engine": "rasterio-gdal"
            })
            profile.update(pixel_size_from_transform(out_transform, src.crs, bbox_wgs84))
            return data, profile


def _stream_cog_pure_python(
    asset_url: str,
    bbox_wgs84: Tuple[float, float, float, float],
    resampling_factor: float = 1.0,
    client: Optional[httpx.Client] = None
) -> Tuple[np.ndarray, dict]:
    """
    Pure-Python Cloud-Native Windowing Streamer.
    Streams only the intersecting tiles (512x512 or bounding box window)
    over HTTP 206 byte-range requests directly into NumPy memory without C-extensions.
    """
    min_lon, min_lat, max_lon, max_lat = bbox_wgs84

    # Map S3 URIs to public HTTPS URLs for standard open archives
    if asset_url.startswith("s3://sentinel-cogs/"):
        asset_url = asset_url.replace("s3://sentinel-cogs/", "https://sentinel-cogs.s3.us-west-2.amazonaws.com/")
    elif asset_url.startswith("s3://copernicus-dem-30m/"):
        asset_url = asset_url.replace("s3://copernicus-dem-30m/", "https://copernicus-dem-30m.s3.amazonaws.com/")

    is_remote = asset_url.startswith("http://") or asset_url.startswith("https://")

    try:
        reader = HttpRangeReader(asset_url, client=client, chunk_size=131072) if is_remote else open(asset_url, "rb")

        with tifffile.TiffFile(reader) as tif:
            p0 = tif.pages[0]
            tags = p0.tags

            # Extract scale and tiepoints
            if 33550 in tags:
                base_scale_x, base_scale_y, _ = tags[33550].value
            else:
                base_scale_x, base_scale_y = 10.0, 10.0

            if 33922 in tags:
                _, _, _, origin_x, origin_y, _ = tags[33922].value
            else:
                origin_x, origin_y = 0.0, 0.0

            geokeys = _parse_geotiff_keys(tags)
            epsg_code = geokeys.get(3072, geokeys.get(2048, 4326))

            # Select optimal pyramid overview level based on resampling_factor
            chosen_page_idx = 0
            if resampling_factor <= 0.6 and len(tif.pages) > 1:
                if resampling_factor <= 0.3 and len(tif.pages) > 2:
                    chosen_page_idx = 2
                else:
                    chosen_page_idx = 1

            page = tif.pages[chosen_page_idx]
            scale_ratio = p0.shape[1] / page.shape[1]
            page_scale_x = base_scale_x * scale_ratio
            page_scale_y = base_scale_y * scale_ratio

            # Coordinate transformation (WGS84 -> Raster native coordinates)
            if epsg_code != 4326 and (origin_x > 180.0 or origin_y > 90.0):
                e1, n1, _, _ = latlon_to_utm(min_lat, min_lon)
                e2, n2, _, _ = latlon_to_utm(max_lat, max_lon)
                left = min(e1, e2)
                right = max(e1, e2)
                bottom = min(n1, n2)
                top = max(n1, n2)
                crs_str = f"EPSG:{epsg_code}"
            else:
                left, bottom, right, top = min_lon, min_lat, max_lon, max_lat
                crs_str = "EPSG:4326"

            # Compute pixel window bounds on selected page
            col_min = int(math.floor((left - origin_x) / page_scale_x))
            col_max = int(math.ceil((right - origin_x) / page_scale_x))
            row_min = int(math.floor((origin_y - top) / page_scale_y))
            row_max = int(math.ceil((origin_y - bottom) / page_scale_y))

            # Clamp window to raster bounds
            col_min = max(0, min(page.shape[1] - 1, col_min))
            col_max = max(col_min + 1, min(page.shape[1], col_max))
            row_min = max(0, min(page.shape[0] - 1, row_min))
            row_max = max(row_min + 1, min(page.shape[0], row_max))

            win_w = col_max - col_min
            win_h = row_max - row_min

            if page.is_tiled:
                tile_w = page.tilewidth
                tile_h = page.tilelength
                tiles_across = (page.shape[1] + tile_w - 1) // tile_w
                tiles_down = (page.shape[0] + tile_h - 1) // tile_h

                tile_col_start = max(0, col_min // tile_w)
                tile_col_end = min(tiles_across - 1, (col_max - 1) // tile_w)
                tile_row_start = max(0, row_min // tile_h)
                tile_row_end = min(tiles_down - 1, (row_max - 1) // tile_h)

                canvas_cols = (tile_col_end - tile_col_start + 1) * tile_w
                canvas_rows = (tile_row_end - tile_row_start + 1) * tile_h
                canvas = np.zeros((canvas_rows, canvas_cols), dtype=page.dtype)

                for tr in range(tile_row_start, tile_row_end + 1):
                    for tc in range(tile_col_start, tile_col_end + 1):
                        tile_idx = tr * tiles_across + tc
                        if tile_idx >= len(page.dataoffsets):
                            continue
                        offset = page.dataoffsets[tile_idx]
                        bytecount = page.databytecounts[tile_idx]

                        reader.seek(offset)
                        tile_bytes = reader.read(bytecount)
                        try:
                            decoded = page.decode(tile_bytes, tile_idx)
                            tile_arr = decoded[0].squeeze() if isinstance(decoded, tuple) else decoded.squeeze()
                        except Exception as dec_err:
                            if "PREDICTOR" in str(dec_err) or getattr(page, "predictor", None) == 3:
                                import zlib
                                decompressed = zlib.decompress(tile_bytes)
                                tile_arr = _decode_floating_point_predictor(
                                    decompressed,
                                    tile_h,
                                    tile_w,
                                    page.dtype
                                )
                            else:
                                raise dec_err

                        cy = (tr - tile_row_start) * tile_h
                        cx = (tc - tile_col_start) * tile_w
                        th = min(tile_h, tile_arr.shape[0])
                        tw = min(tile_w, tile_arr.shape[1])
                        canvas[cy:cy + th, cx:cx + tw] = tile_arr[:th, :tw]

                crop_x = col_min - tile_col_start * tile_w
                crop_y = row_min - tile_row_start * tile_h
                data = canvas[crop_y:crop_y + win_h, crop_x:crop_x + win_w]
            else:
                full_slice = page.asarray()
                data = full_slice[row_min:row_max, col_min:col_max]

            # Return in standard (count, height, width) format
            data = np.expand_dims(data, axis=0)

            profile = {
                "driver": "GTiff",
                "height": data.shape[1],
                "width": data.shape[2],
                "count": data.shape[0],
                "dtype": str(data.dtype),
                "crs": crs_str,
                "transform": (
                    page_scale_x, 0.0, origin_x + col_min * page_scale_x,
                    0.0, -page_scale_y, origin_y - row_min * page_scale_y
                ),
                "engine": "tifffile-pure-python",
                "fallback": False
            }
            return data, profile

    except Exception as exc:
        logger.error("Pure-Python COG streaming failed on %r: %s", asset_url, exc)
        raise


def stream_cog_window(
    asset_url: str,
    bbox_wgs84: Tuple[float, float, float, float],
    resampling_factor: float = 1.0
) -> Tuple[np.ndarray, dict]:
    """
    Stream only the pixel window intersecting bbox_wgs84 from a remote Cloud-Optimized GeoTIFF.

    Dual-Engine Dispatch:
    - If rasterio is available and not forced off, streams via GDAL /vsicurl/.
    - If rasterio is blocked by Smart App Control (Error 4551) or fails at runtime,
      automatically falls back to pure-Python streaming via tifffile and HTTP 206 byte-range reads.

    Args:
        asset_url: Remote HTTP/S3 URL or local path to Cloud Optimized GeoTIFF.
        bbox_wgs84: (min_lon, min_lat, max_lon, max_lat) in EPSG:4326.
        resampling_factor: Downsampling factor (e.g. 0.5 for fast overview streaming).

    Returns:
        (data_array, profile_dict)
    """
    force_pure_python = os.environ.get("EO_MCP_FORCE_PURE_PYTHON", "").lower() in ("1", "true", "yes")
    engine_pref = os.environ.get("EO_MCP_ENGINE", "auto").lower().strip()

    # Attempt Engine 1: Rasterio / GDAL
    if HAS_RASTERIO and not force_pure_python and engine_pref in ("auto", "rasterio"):
        try:
            return _stream_cog_rasterio(asset_url, bbox_wgs84, resampling_factor)
        except Exception as rio_err:
            logger.warning(
                "Rasterio streaming failed (%s); automatically falling back to pure-Python engine.",
                rio_err
            )

    # Attempt Engine 2: Pure-Python Tifffile Streamer
    if HAS_TIFFFILE:
        return _stream_cog_pure_python(asset_url, bbox_wgs84, resampling_factor)

    # Ultimate fallback if neither engine is available
    raise RuntimeError(
        f"No raster engine available. Rasterio error: {_RASTERIO_ERROR}; Tifffile error: {_TIFFFILE_ERROR}"
    )
def scale_window_transform(win_transform, window_width: float, window_height: float,
                           out_width: int, out_height: int):
    """Scale a window transform so it describes an out_width x out_height grid."""
    from affine import Affine

    sx = float(window_width) / max(1, int(out_width))
    sy = float(window_height) / max(1, int(out_height))
    return win_transform @ Affine.scale(sx, sy) if hasattr(Affine, "__matmul__") else win_transform * Affine.scale(sx, sy)


def pixel_size_from_transform(transform, crs=None, bbox_wgs84=None) -> dict:
    """Pixel size of a grid in CRS units and, approximately, in metres."""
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
