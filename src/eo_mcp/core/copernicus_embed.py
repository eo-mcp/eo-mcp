"""ThinkingEarth / Copernicus-FM Global Embedding Engine (Pure Python, SAC-Safe).

Streams, caches, and analyzes the CC-BY-4.0 Copernicus-Embed-025deg global 768-D
foundation model embedding map (embed_map_310k.tif, 721 x 1440 x 768, EPSG:4326,
0.25-deg ERA5-aligned grid) produced by TUM zhu-xlab under the EU Horizon Europe
ThinkingEarth project (Grant Agreement 101130544).

Architecture:
- Pure Python + NumPy + zlib + tifffile + httpx + Pillow.
- Zero PyTorch, zero GPU, zero GDAL/rasterio, zero imagecodecs dependency.
- Windows Smart App Control (SAC) safe out of the box.
- Custom pure-NumPy IEEE-754 TIFF Predictor=3 (floating-point horizontal
  differencing) decoder for tiled DEFLATE GeoTIFFs streamed via HTTP 206.
- Zero mock data or synthetic fallback embeddings.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import math
import os
import zlib
from collections import OrderedDict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

import httpx
import numpy as np
from PIL import Image

from eo_mcp.core.raster import HttpRangeReader
from eo_mcp.utils.geo import geocode_place_name
from eo_mcp.utils.visualizer import (
    DEFAULT_OUTPUT_DIR,
    export_geojson,
    export_geotiff,
    export_visual_artifacts,
    generate_standalone_map_html,
    get_output_dir,
    path_to_uri,
)

try:
    import tifffile
    HAS_TIFFFILE = True
except (ImportError, OSError):
    tifffile = None
    HAS_TIFFFILE = False

logger = logging.getLogger(__name__)

EARTH_RADIUS_KM = 6371.0088

DEFAULT_COPERNICUS_EMBED_URL = (
    "https://huggingface.co/datasets/torchgeo/copernicus_embed/resolve/main/embed_map_310k.tif"
)

COPERNICUS_EMBED_PROVENANCE: Dict[str, Any] = {
    "model": "Copernicus-FM (ViT-Base, 768-D, varlang e100)",
    "dataset": "Copernicus-Embed-025deg (embed_map_310k.tif)",
    "project": "ThinkingEarth (Horizon Europe / EUSPA Grant Agreement 101130544)",
    "authors": "TUM Data Science in Earth Observation (zhu-xlab)",
    "repository": "https://github.com/zhu-xlab/Copernicus-FM",
    "source_hf": "https://huggingface.co/datasets/torchgeo/copernicus_embed",
    "upstream_hf": "https://huggingface.co/datasets/wangyi111/Copernicus-Embed-025deg",
    "license": "CC-BY-4.0",
    "modalities": ["Sentinel-1", "Sentinel-2", "Sentinel-3", "Sentinel-5P", "DEM"],
    "grid": "0.25-deg global ERA5-aligned EPSG:4326 (721 x 1440 x 768 float32)",
    "nodata_convention": "exact zero-norm vector across all 768 dimensions (ocean/uncovered)",
}

# Deterministic cluster palette for GeoJSON feature styling (RGBA hex colors)
CLUSTER_HEX_PALETTE = [
    "#38bdf8",
    "#34d399",
    "#fbbf24",
    "#f87171",
    "#a78bfa",
    "#fb923c",
    "#2dd4bf",
    "#f472b6",
    "#818cf8",
    "#a3e635",
]


def get_cache_dir() -> Path:
    """Resolve and create local disk cache directory for embedding tiles and metadata."""
    env_dir = os.environ.get("EO_COPERNICUS_EMBED_CACHE_DIR", "").strip()
    if env_dir:
        cache_dir = Path(env_dir).expanduser().resolve()
    else:
        cache_dir = (Path.home() / ".cache" / "eo-mcp" / "copernicus_embed").resolve()
    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir


def resolve_embed_source(source_path: Optional[str] = None) -> str:
    """Resolve embedding GeoTIFF source: explicit arg -> env local path -> env URL -> default HF URL."""
    if source_path and str(source_path).strip():
        return str(source_path).strip()
    env_path = os.environ.get("EO_COPERNICUS_EMBED_PATH", "").strip()
    if env_path:
        return env_path
    env_url = os.environ.get("EO_COPERNICUS_EMBED_URL", "").strip()
    if env_url:
        return env_url
    return DEFAULT_COPERNICUS_EMBED_URL


def _is_http_url(src: str) -> bool:
    low = src.lower()
    return low.startswith("http://") or low.startswith("https://")


# ---------------------------------------------------------------------------
# Pure-NumPy TIFF Segment Decoders (Zero imagecodecs / Zero GDAL)
# ---------------------------------------------------------------------------

def decode_float32_predictor3(
    raw_bytes: bytes, height: int, width: int, samples: int
) -> np.ndarray:
    """Decode IEEE-754 float32 TIFF horizontal floating-point differencing (Predictor=3)."""
    expected = height * width * samples * 4
    if len(raw_bytes) != expected:
        raise ValueError(
            f"Unexpected decompressed Predictor=3 byte length: got {len(raw_bytes)}, expected {expected}"
        )
    buf = np.frombuffer(raw_bytes, dtype=np.uint8).reshape(height, 4 * width * samples)
    unpred = np.cumsum(buf.reshape(height, 4 * width, samples), axis=1, dtype=np.uint8)
    dt_be = np.dtype("f4").newbyteorder("B")
    return (
        unpred.reshape(height, 4, width * samples)
        .transpose(0, 2, 1)
        .copy()
        .view(dt_be)
        .reshape(height, width, samples)
        .astype(np.float32)
    )


def encode_float32_predictor3(array: np.ndarray) -> bytes:
    """Encode a (H, W, S) float32 array using TIFF Predictor=3 (exact inverse of decoder)."""
    arr = np.asarray(array)
    if arr.ndim != 3:
        raise ValueError(f"Expected 3D (H, W, S) array for Predictor=3 encoding, got shape {arr.shape}")
    arr_be = np.ascontiguousarray(arr, dtype=np.dtype("f4").newbyteorder("B"))
    h, w, s = arr_be.shape
    byte_planes = (
        arr_be.view(np.uint8)
        .reshape(h, w * s, 4)
        .transpose(0, 2, 1)
        .reshape(h, 4 * w, s)
    )
    pred = np.empty_like(byte_planes)
    pred[:, 0, :] = byte_planes[:, 0, :]
    pred[:, 1:, :] = (
        byte_planes[:, 1:, :].astype(np.int16) - byte_planes[:, :-1, :].astype(np.int16)
    ).astype(np.uint8)
    return np.ascontiguousarray(pred).tobytes()


def decode_tiff_segment(
    raw_bytes: bytes,
    height: int,
    width: int,
    samples: int,
    compression: int,
    predictor: int,
    byteorder: str = "<",
) -> np.ndarray:
    """Decompress and un-predict a contiguous float32 TIFF tile or strip in pure Python."""
    if compression == 8:
        data = zlib.decompress(raw_bytes)
    elif compression == 1:
        data = raw_bytes
    else:
        raise ValueError(
            f"Unsupported TIFF compression tag {compression} (supported: 1=NONE, 8=DEFLATE)"
        )

    if predictor == 3:
        return decode_float32_predictor3(data, height, width, samples)

    bo_char = ">" if byteorder == ">" else "<"
    dt_f4 = np.dtype("f4").newbyteorder(bo_char)
    expected = height * width * samples * 4
    if len(data) != expected:
        raise ValueError(
            f"Unexpected decompressed segment byte length: got {len(data)}, expected {expected}"
        )

    if predictor == 1:
        return np.frombuffer(data, dtype=dt_f4).reshape(height, width, samples).astype(np.float32)

    if predictor == 2:
        dt_u4 = np.dtype("u4").newbyteorder(bo_char)
        u = np.frombuffer(data, dtype=dt_u4).reshape(height, width, samples)
        unpred = np.cumsum(u, axis=1, dtype=dt_u4)
        return unpred.view(dt_f4).astype(np.float32)

    raise ValueError(
        f"Unsupported TIFF predictor tag {predictor} (supported: 1=NONE, 2=HORIZONTAL, 3=FLOATINGPOINT)"
    )


# ---------------------------------------------------------------------------
# Geospatial Utility Functions
# ---------------------------------------------------------------------------

def haversine_km(
    lat1: float,
    lon1: float,
    lat2: Union[float, np.ndarray],
    lon2: Union[float, np.ndarray],
) -> Union[float, np.ndarray]:
    """Vectorized great-circle distance in km on a sphere of mean Earth radius."""
    phi1 = math.radians(lat1)
    lam1 = math.radians(lon1)
    phi2 = np.radians(lat2)
    lam2 = np.radians(lon2)
    dphi = phi2 - phi1
    dlam = lam2 - lam1
    a = np.sin(dphi / 2.0) ** 2 + math.cos(phi1) * np.cos(phi2) * np.sin(dlam / 2.0) ** 2
    c = 2.0 * np.arctan2(np.sqrt(a), np.sqrt(np.clip(1.0 - a, 0.0, 1.0)))
    return EARTH_RADIUS_KM * c


def spherical_cell_area_km2(
    lat_deg: Union[float, np.ndarray], scale_x: float = 0.25, scale_y: float = 0.25
) -> Union[float, np.ndarray]:
    """Exact spherical surface area of a lat/lon grid cell in km^2."""
    half_y = scale_y / 2.0
    lat_north = np.clip(np.asarray(lat_deg) + half_y, -90.0, 90.0)
    lat_south = np.clip(np.asarray(lat_deg) - half_y, -90.0, 90.0)
    area = (
        (EARTH_RADIUS_KM ** 2)
        * math.radians(scale_x)
        * (np.sin(np.radians(lat_north)) - np.sin(np.radians(lat_south)))
    )
    if np.ndim(lat_deg) == 0:
        return float(area)
    return area


def resolve_point_or_location(
    location: Optional[str] = None,
    lon: Optional[float] = None,
    lat: Optional[float] = None,
) -> Tuple[float, float, str]:
    """Resolve either explicit (lon, lat) or natural-language location via Nominatim."""
    if lon is not None and lat is not None:
        lon_f = float(lon)
        lat_f = float(lat)
        if not (-180.0 <= lon_f <= 180.0):
            raise ValueError(f"lon must be in [-180, 180], got {lon_f}")
        if not (-90.0 <= lat_f <= 90.0):
            raise ValueError(f"lat must be in [-90, 90], got {lat_f}")
        label = location.strip() if location and location.strip() else f"({lat_f:.4f}, {lon_f:.4f})"
        return lon_f, lat_f, label

    if location and location.strip():
        geo = geocode_place_name(location.strip())
        if geo is None:
            raise ValueError(f"Could not geocode location '{location}'")
        return float(geo["lon"]), float(geo["lat"]), str(geo.get("display_name") or location.strip())

    raise ValueError("Provide either (lon, lat) coordinates or a location place name.")


def _validate_bbox(bbox: List[float], name: str = "bbox") -> Tuple[float, float, float, float]:
    if not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
        raise ValueError(f"{name} must be a 4-element list [min_lon, min_lat, max_lon, max_lat]")
    min_lon, min_lat, max_lon, max_lat = (float(x) for x in bbox)
    if min_lon >= max_lon:
        raise ValueError(f"{name} min_lon ({min_lon}) must be less than max_lon ({max_lon})")
    if min_lat >= max_lat:
        raise ValueError(f"{name} min_lat ({min_lat}) must be less than max_lat ({max_lat})")
    if not (-180.0 <= min_lon <= 180.0 and -180.0 <= max_lon <= 180.0):
        raise ValueError(f"{name} longitudes must be in [-180, 180]")
    if not (-90.0 <= min_lat <= 90.0 and -90.0 <= max_lat <= 90.0):
        raise ValueError(f"{name} latitudes must be in [-90, 90]")
    return min_lon, min_lat, max_lon, max_lat


def _safe_slug(text: str) -> str:
    slug = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in text.lower()).strip("_")
    return slug[:48] or "copernicus_embed"


def _compute_valid_mask(arr: np.ndarray) -> np.ndarray:
    """Boolean (H, W) mask: True where all channels are finite and L2 norm > 1e-6."""
    finite_mask = np.isfinite(arr).all(axis=-1)
    norms = np.linalg.norm(np.where(finite_mask[..., None], arr, 0.0), axis=-1)
    return finite_mask & (norms > 1e-6)


# ---------------------------------------------------------------------------
# CopernicusEmbedClient: Range Streaming + Disk Cache + Local GeoTIFF Support
# ---------------------------------------------------------------------------

class CopernicusEmbedClient:
    """Pure-Python client for reading tiled/stripped float32 Copernicus-Embed GeoTIFFs."""

    def __init__(
        self,
        source: Optional[str] = None,
        cache_dir: Optional[Union[str, Path]] = None,
        timeout: float = 120.0,
        max_memory_tiles: int = 4,
    ):
        if not HAS_TIFFFILE:
            raise ImportError(
                "tifffile is required for Copernicus-Embed reading but is not available."
            )

        self.source = resolve_embed_source(source)
        self.is_remote = _is_http_url(self.source)
        self.timeout = float(timeout)
        self.max_memory_tiles = max(1, int(max_memory_tiles))
        self.cache_dir = Path(cache_dir).resolve() if cache_dir else get_cache_dir()
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._source_hash = hashlib.sha256(self.source.encode("utf-8")).hexdigest()[:12]
        self._tile_cache: OrderedDict[Tuple[int, int], np.ndarray] = OrderedDict()

        if not self.is_remote:
            p = Path(self.source)
            if not p.is_file():
                raise FileNotFoundError(f"Copernicus-Embed GeoTIFF not found: {self.source}")
            self._local_path: Optional[Path] = p.resolve()
        else:
            self._local_path = None

        self.meta = self._load_metadata()
        self.height: int = int(self.meta["height"])
        self.width: int = int(self.meta["width"])
        self.samples: int = int(self.meta["samples"])
        self.is_tiled: bool = bool(self.meta["is_tiled"])
        self.tile_height: int = int(self.meta["tile_height"])
        self.tile_width: int = int(self.meta["tile_width"])
        self.compression: int = int(self.meta["compression"])
        self.predictor: int = int(self.meta["predictor"])
        self.byteorder: str = str(self.meta["byteorder"])
        self.dataoffsets: List[int] = [int(x) for x in self.meta["dataoffsets"]]
        self.databytecounts: List[int] = [int(x) for x in self.meta["databytecounts"]]
        self.origin_lon: float = float(self.meta["origin_lon"])
        self.origin_lat: float = float(self.meta["origin_lat"])
        self.scale_x: float = float(self.meta["scale_x"])
        self.scale_y: float = float(self.meta["scale_y"])
        self.tiles_across: int = math.ceil(self.width / self.tile_width)
        self.tiles_down: int = math.ceil(self.height / self.tile_height)

    def _index_cache_path(self) -> Path:
        return self.cache_dir / f"index_{self._source_hash}.json"

    def _tile_cache_path(self, tile_row: int, tile_col: int) -> Path:
        folder = self.cache_dir / f"tiles_{self._source_hash}"
        folder.mkdir(parents=True, exist_ok=True)
        return folder / f"tile_{tile_row}_{tile_col}.seg"

    def _extract_metadata_from_tiff(self, tf: "tifffile.TiffFile") -> Dict[str, Any]:
        page = tf.pages[0]
        shape = page.shape
        if len(shape) == 2:
            height, width = int(shape[0]), int(shape[1])
            samples = 1
        elif len(shape) == 3:
            height, width, samples = int(shape[0]), int(shape[1]), int(shape[2])
        else:
            raise ValueError(f"Expected 2D or 3D GeoTIFF page shape, got {shape}")

        if int(page.planarconfig) != 1 and samples > 1:
            raise ValueError(
                f"Unsupported PlanarConfiguration={page.planarconfig}; expected contiguous (1)."
            )

        is_tiled = bool(page.is_tiled)
        if is_tiled:
            tile_width = int(page.tilewidth)
            tile_height = int(page.tilelength)
        else:
            tile_width = width
            tile_height = int(page.rowsperstrip) if page.rowsperstrip else height

        if "ModelPixelScaleTag" in page.tags:
            ps = page.tags["ModelPixelScaleTag"].value
            scale_x, scale_y = float(ps[0]), float(ps[1])
        else:
            scale_x, scale_y = 0.25, 0.25

        if "ModelTiepointTag" in page.tags:
            tp = page.tags["ModelTiepointTag"].value
            origin_lon, origin_lat = float(tp[3]), float(tp[4])
        else:
            origin_lon, origin_lat = -180.125, 90.125

        return {
            "source": self.source,
            "height": height,
            "width": width,
            "samples": samples,
            "is_tiled": is_tiled,
            "tile_height": tile_height,
            "tile_width": tile_width,
            "compression": int(page.compression),
            "predictor": int(page.predictor),
            "byteorder": str(tf.byteorder),
            "dataoffsets": [int(x) for x in page.dataoffsets],
            "databytecounts": [int(x) for x in page.databytecounts],
            "origin_lon": origin_lon,
            "origin_lat": origin_lat,
            "scale_x": scale_x,
            "scale_y": scale_y,
        }

    def _load_metadata(self) -> Dict[str, Any]:
        if self.is_remote:
            idx_path = self._index_cache_path()
            if idx_path.is_file():
                try:
                    cached = json.loads(idx_path.read_text(encoding="utf-8"))
                    if cached.get("source") == self.source and "dataoffsets" in cached:
                        return cached
                except Exception:
                    pass

            reader = HttpRangeReader(self.source, timeout=self.timeout)
            try:
                with tifffile.TiffFile(reader) as tf:
                    meta = self._extract_metadata_from_tiff(tf)
            finally:
                reader.close()

            tmp = idx_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(meta, indent=2), encoding="utf-8")
            os.replace(tmp, idx_path)
            return meta

        assert self._local_path is not None
        with tifffile.TiffFile(str(self._local_path)) as tf:
            return self._extract_metadata_from_tiff(tf)

    def _put_memory_tile(self, key: Tuple[int, int], arr: np.ndarray) -> None:
        if key in self._tile_cache:
            self._tile_cache.move_to_end(key)
        self._tile_cache[key] = arr
        while len(self._tile_cache) > self.max_memory_tiles:
            self._tile_cache.popitem(last=False)

    def _fetch_raw_segment(self, tile_row: int, tile_col: int) -> bytes:
        idx = tile_row * self.tiles_across + tile_col
        if idx < 0 or idx >= len(self.dataoffsets):
            raise IndexError(
                f"Tile index ({tile_row}, {tile_col}) -> {idx} out of range (count={len(self.dataoffsets)})"
            )
        offset = self.dataoffsets[idx]
        bytecount = self.databytecounts[idx]

        if not self.is_remote:
            assert self._local_path is not None
            with open(self._local_path, "rb") as fh:
                fh.seek(offset)
                raw = fh.read(bytecount)
            if len(raw) != bytecount:
                raise IOError(
                    f"Short local read for tile ({tile_row}, {tile_col}): got {len(raw)}, expected {bytecount}"
                )
            return raw

        seg_path = self._tile_cache_path(tile_row, tile_col)
        if seg_path.is_file():
            data = seg_path.read_bytes()
            if len(data) == bytecount:
                return data
            logger.warning("Cached tile %s size mismatch (%d != %d); re-fetching.", seg_path, len(data), bytecount)

        headers = {
            "Range": f"bytes={offset}-{offset + bytecount - 1}",
            "User-Agent": "eo-mcp/0.1.0 (Copernicus-Embed Pure-Python Streamer)",
        }
        with httpx.Client(follow_redirects=True, timeout=self.timeout) as client:
            resp = client.get(self.source, headers=headers)
            if resp.status_code not in (200, 206):
                raise IOError(
                    f"HTTP {resp.status_code} fetching Copernicus-Embed tile ({tile_row}, {tile_col})"
                )
            raw = resp.content
            if resp.status_code == 200 and len(raw) > bytecount:
                raw = raw[offset : offset + bytecount]

        if len(raw) != bytecount:
            raise IOError(
                f"Truncated HTTP response for tile ({tile_row}, {tile_col}): got {len(raw)}, expected {bytecount}"
            )

        tmp_path = seg_path.with_suffix(".seg.tmp")
        tmp_path.write_bytes(raw)
        os.replace(tmp_path, seg_path)
        return raw

    def fetch_tile(self, tile_row: int, tile_col: int) -> np.ndarray:
        """Fetch, cache, decode, and edge-clip a single tile or strip as (H, W, C) float32."""
        key = (tile_row, tile_col)
        if key in self._tile_cache:
            self._tile_cache.move_to_end(key)
            return self._tile_cache[key]

        raw = self._fetch_raw_segment(tile_row, tile_col)
        r0 = tile_row * self.tile_height
        c0 = tile_col * self.tile_width
        valid_h = min(self.tile_height, self.height - r0)
        valid_w = min(self.tile_width, self.width - c0)

        # Tiled GeoTIFFs pad edge tiles to full (tile_height, tile_width);
        # stripped GeoTIFFs store exact valid_h on the last strip.
        seg_h = self.tile_height if self.is_tiled else valid_h
        seg_w = self.tile_width if self.is_tiled else valid_w

        decoded = decode_tiff_segment(
            raw_bytes=raw,
            height=seg_h,
            width=seg_w,
            samples=self.samples,
            compression=self.compression,
            predictor=self.predictor,
            byteorder=self.byteorder,
        )
        clipped = decoded[:valid_h, :valid_w, :]
        self._put_memory_tile(key, clipped)
        return clipped

    def lonlat_to_rowcol(self, lon: float, lat: float) -> Tuple[int, int]:
        """Convert WGS84 (lon, lat) to clamped grid (row, col), wrapping lon=180.0 to -180.0."""
        lon_f = float(lon)
        lat_f = float(lat)
        if lon_f == 180.0:
            lon_f = -180.0
        col = int(math.floor((lon_f - self.origin_lon) / self.scale_x))
        row = int(math.floor((self.origin_lat - lat_f) / self.scale_y))
        col = max(0, min(self.width - 1, col))
        row = max(0, min(self.height - 1, row))
        return row, col

    def rowcol_to_lonlat(self, row: int, col: int) -> Tuple[float, float]:
        """Return exact WGS84 pixel-center (lon, lat) for grid index (row, col)."""
        lon = self.origin_lon + (col + 0.5) * self.scale_x
        lat = self.origin_lat - (row + 0.5) * self.scale_y
        return round(float(lon), 6), round(float(lat), 6)

    def rowcol_to_bbox(self, row: int, col: int) -> List[float]:
        """Return [min_lon, min_lat, max_lon, max_lat] bounding box for pixel (row, col)."""
        min_lon = self.origin_lon + col * self.scale_x
        max_lon = min_lon + self.scale_x
        max_lat = self.origin_lat - row * self.scale_y
        min_lat = max_lat - self.scale_y
        return [round(min_lon, 6), round(min_lat, 6), round(max_lon, 6), round(max_lat, 6)]

    def bbox_to_window(self, bbox: List[float]) -> Tuple[int, int, int, int]:
        """Convert WGS84 bbox to inclusive-exclusive (row_start, row_end, col_start, col_end)."""
        min_lon, min_lat, max_lon, max_lat = _validate_bbox(bbox)
        # Note: subtract tiny epsilon on upper edges so exact pixel borders do not spill over.
        row_start = int(math.floor((self.origin_lat - max_lat) / self.scale_y))
        row_end = int(math.ceil((self.origin_lat - min_lat) / self.scale_y))
        col_start = int(math.floor((min_lon - self.origin_lon) / self.scale_x))
        col_end = int(math.ceil((max_lon - self.origin_lon) / self.scale_x))

        row_start = max(0, min(self.height - 1, row_start))
        col_start = max(0, min(self.width - 1, col_start))
        row_end = max(row_start + 1, min(self.height, row_end))
        col_end = max(col_start + 1, min(self.width, col_end))
        return row_start, row_end, col_start, col_end

    def read_window(self, bbox: List[float]) -> Tuple[np.ndarray, Dict[str, Any]]:
        """Read a spatial window [min_lon, min_lat, max_lon, max_lat] across only needed tiles."""
        r0, r1, c0, c1 = self.bbox_to_window(bbox)
        win_h = r1 - r0
        win_w = c1 - c0
        out = np.empty((win_h, win_w, self.samples), dtype=np.float32)

        tr0 = r0 // self.tile_height
        tr1 = (r1 - 1) // self.tile_height
        tc0 = c0 // self.tile_width
        tc1 = (c1 - 1) // self.tile_width

        tiles_loaded: List[List[int]] = []
        for tr in range(tr0, tr1 + 1):
            for tc in range(tc0, tc1 + 1):
                tile = self.fetch_tile(tr, tc)
                tiles_loaded.append([tr, tc])
                tile_r_start = tr * self.tile_height
                tile_c_start = tc * self.tile_width
                tile_r_end = tile_r_start + tile.shape[0]
                tile_c_end = tile_c_start + tile.shape[1]

                ir0 = max(r0, tile_r_start)
                ir1 = min(r1, tile_r_end)
                ic0 = max(c0, tile_c_start)
                ic1 = min(c1, tile_c_end)

                out[ir0 - r0 : ir1 - r0, ic0 - c0 : ic1 - c0, :] = tile[
                    ir0 - tile_r_start : ir1 - tile_r_start,
                    ic0 - tile_c_start : ic1 - tile_c_start,
                    :,
                ]

        valid_mask = _compute_valid_mask(out)
        snapped_bbox = [
            round(self.origin_lon + c0 * self.scale_x, 6),
            round(self.origin_lat - r1 * self.scale_y, 6),
            round(self.origin_lon + c1 * self.scale_x, 6),
            round(self.origin_lat - r0 * self.scale_y, 6),
        ]
        meta: Dict[str, Any] = {
            "requested_bbox": [float(x) for x in bbox],
            "snapped_bbox": snapped_bbox,
            "row_start": r0,
            "row_end": r1,
            "col_start": c0,
            "col_end": c1,
            "rows": win_h,
            "cols": win_w,
            "channels": self.samples,
            "total_pixels": int(win_h * win_w),
            "valid_pixel_count": int(valid_mask.sum()),
            "tiles_loaded": tiles_loaded,
        }
        return out, meta

    def read_point(self, lon: float, lat: float, radius_deg: float = 0.0) -> Dict[str, Any]:
        """Read a single grid cell or valid-cell mean-pooled neighborhood around (lon, lat)."""
        if radius_deg < 0:
            raise ValueError(f"radius_deg must be >= 0, got {radius_deg}")

        row, col = self.lonlat_to_rowcol(lon, lat)
        center_lon, center_lat = self.rowcol_to_lonlat(row, col)
        cell_bbox = self.rowcol_to_bbox(row, col)

        if radius_deg > 0:
            min_lon = max(-180.0, float(lon) - radius_deg)
            max_lon = min(180.0, float(lon) + radius_deg)
            min_lat = max(-90.0, float(lat) - radius_deg)
            max_lat = min(90.0, float(lat) + radius_deg)
            arr, win_meta = self.read_window([min_lon, min_lat, max_lon, max_lat])
            valid_mask = _compute_valid_mask(arr)
            n_valid = int(valid_mask.sum())
            if n_valid == 0:
                return {
                    "valid": False,
                    "mode": "mean_pooled",
                    "requested_lon": float(lon),
                    "requested_lat": float(lat),
                    "radius_deg": float(radius_deg),
                    "grid_row": row,
                    "grid_col": col,
                    "cell_center_lon": center_lon,
                    "cell_center_lat": center_lat,
                    "cell_bbox": win_meta["snapped_bbox"],
                    "valid_cells_pooled": 0,
                    "total_cells_in_window": win_meta["total_pixels"],
                    "tiles_loaded": win_meta["tiles_loaded"],
                    "vector": None,
                }
            pooled = arr[valid_mask].mean(axis=0).astype(np.float32)
            return {
                "valid": True,
                "mode": "mean_pooled",
                "requested_lon": float(lon),
                "requested_lat": float(lat),
                "radius_deg": float(radius_deg),
                "grid_row": row,
                "grid_col": col,
                "cell_center_lon": center_lon,
                "cell_center_lat": center_lat,
                "cell_bbox": win_meta["snapped_bbox"],
                "valid_cells_pooled": n_valid,
                "total_cells_in_window": win_meta["total_pixels"],
                "tiles_loaded": win_meta["tiles_loaded"],
                "vector": pooled,
            }

        tr = row // self.tile_height
        tc = col // self.tile_width
        tile = self.fetch_tile(tr, tc)
        lr = row - tr * self.tile_height
        lc = col - tc * self.tile_width
        vec = tile[lr, lc, :]
        is_valid = bool(np.isfinite(vec).all() and float(np.linalg.norm(vec)) > 1e-6)

        result: Dict[str, Any] = {
            "valid": is_valid,
            "mode": "single_cell",
            "requested_lon": float(lon),
            "requested_lat": float(lat),
            "radius_deg": 0.0,
            "grid_row": row,
            "grid_col": col,
            "cell_center_lon": center_lon,
            "cell_center_lat": center_lat,
            "cell_bbox": cell_bbox,
            "tiles_loaded": [[tr, tc]],
            "vector": vec.astype(np.float32) if is_valid else None,
        }

        if not is_valid:
            # Search within 1 degree inside the already-loaded tile (no extra network fetch).
            pad_r = max(1, int(round(1.0 / self.scale_y)))
            pad_c = max(1, int(round(1.0 / self.scale_x)))
            sr0 = max(0, lr - pad_r)
            sr1 = min(tile.shape[0], lr + pad_r + 1)
            sc0 = max(0, lc - pad_c)
            sc1 = min(tile.shape[1], lc + pad_c + 1)
            sub_valid = _compute_valid_mask(tile[sr0:sr1, sc0:sc1, :])
            if np.any(sub_valid):
                rel_coords = np.argwhere(sub_valid)
                cand_rows = tr * self.tile_height + sr0 + rel_coords[:, 0]
                cand_cols = tc * self.tile_width + sc0 + rel_coords[:, 1]
                cand_lats = self.origin_lat - (cand_rows + 0.5) * self.scale_y
                cand_lons = self.origin_lon + (cand_cols + 0.5) * self.scale_x
                dists = haversine_km(center_lat, center_lon, cand_lats, cand_lons)
                best_i = int(np.argmin(dists))
                result["nearest_valid_cell"] = {
                    "lat": round(float(cand_lats[best_i]), 6),
                    "lon": round(float(cand_lons[best_i]), 6),
                    "distance_km": round(float(dists[best_i]), 2),
                }
            else:
                result["nearest_valid_cell"] = None

        return result


# ---------------------------------------------------------------------------
# Analytical Functions
# ---------------------------------------------------------------------------

def _summarize_vector(vec: np.ndarray, top_n: int = 10) -> Dict[str, Any]:
    l2_norm = float(np.linalg.norm(vec))
    abs_order = np.argsort(-np.abs(vec))[:top_n]
    top_dims = [{"dim": int(d), "value": round(float(vec[d]), 6)} for d in abs_order]
    return {
        "dim": int(vec.shape[0]),
        "l2_norm": round(l2_norm, 6),
        "min": round(float(vec.min()), 6),
        "max": round(float(vec.max()), 6),
        "mean": round(float(vec.mean()), 6),
        "std": round(float(vec.std()), 6),
        "top_dimensions": top_dims,
    }


def query_embedding(
    client: CopernicusEmbedClient,
    lon: float,
    lat: float,
    radius_deg: float = 0.0,
    include_vector: bool = False,
    label: Optional[str] = None,
) -> Dict[str, Any]:
    """Query a 768-D Copernicus-FM embedding vector and statistics at a location."""
    pt = client.read_point(lon=lon, lat=lat, radius_deg=radius_deg)
    vec = pt.pop("vector")
    payload: Dict[str, Any] = {
        "status": "success" if pt["valid"] else "nodata_ocean",
        "label": label or f"({lat:.4f}, {lon:.4f})",
        **pt,
        "provenance": COPERNICUS_EMBED_PROVENANCE,
    }
    if vec is not None:
        summary = _summarize_vector(vec)
        payload["l2_norm"] = summary["l2_norm"]
        payload["dim"] = summary["dim"]
        payload["stats"] = summary
        if include_vector:
            payload["vector"] = [round(float(x), 6) for x in vec]
    else:
        payload["l2_norm"] = 0.0
        payload["dim"] = client.samples
        payload["message"] = (
            "Grid cell has an exact zero-norm embedding (ocean or uncovered region). "
            "No synthetic vector is fabricated."
        )
    return payload


def find_similar_landscapes(
    client: CopernicusEmbedClient,
    ref_lon: float,
    ref_lat: float,
    search_bbox: List[float],
    top_k: int = 10,
    min_distance_km: float = 50.0,
    ref_radius_deg: float = 0.0,
    ref_label: Optional[str] = None,
) -> Dict[str, Any]:
    """Find top-K landscape analogs by cosine similarity to a reference point."""
    if top_k < 1:
        raise ValueError(f"top_k must be >= 1, got {top_k}")
    if min_distance_km < 0:
        raise ValueError(f"min_distance_km must be >= 0, got {min_distance_km}")

    ref_pt = client.read_point(lon=ref_lon, lat=ref_lat, radius_deg=ref_radius_deg)
    ref_vec = ref_pt.get("vector")
    if not ref_pt["valid"] or ref_vec is None:
        raise ValueError(
            f"Reference point ({ref_lat:.4f}, {ref_lon:.4f}) is ocean or uncovered (zero-norm embedding). "
            "Choose a land reference point."
        )
    ref_unit = ref_vec / float(np.linalg.norm(ref_vec))

    arr, win_meta = client.read_window(search_bbox)
    valid_mask = _compute_valid_mask(arr)
    win_h, win_w = arr.shape[:2]
    sim_raster = np.full((win_h, win_w), np.nan, dtype=np.float32)

    if not np.any(valid_mask):
        raise ValueError(
            f"No valid land embeddings found in search_bbox={search_bbox}."
        )

    valid_vecs = arr[valid_mask]
    valid_norms = np.linalg.norm(valid_vecs, axis=1, keepdims=True)
    valid_units = valid_vecs / valid_norms
    sims = (valid_units @ ref_unit).astype(np.float32)
    sim_raster[valid_mask] = sims

    r0 = win_meta["row_start"]
    c0 = win_meta["col_start"]
    coords = np.argwhere(valid_mask)
    abs_rows = r0 + coords[:, 0]
    abs_cols = c0 + coords[:, 1]
    cand_lats = client.origin_lat - (abs_rows + 0.5) * client.scale_y
    cand_lons = client.origin_lon + (abs_cols + 0.5) * client.scale_x
    dists = haversine_km(ref_pt["cell_center_lat"], ref_pt["cell_center_lon"], cand_lats, cand_lons)

    eligible_mask = dists >= min_distance_km
    eligible_idx = np.where(eligible_mask)[0]
    # Sort descending by cosine similarity (tie-break deterministically by row, col)
    if len(eligible_idx) > 0:
        order = np.argsort(-sims[eligible_idx], kind="mergesort")
        top_indices = eligible_idx[order[:top_k]]
    else:
        top_indices = np.array([], dtype=np.int64)

    matches: List[Dict[str, Any]] = []
    for rank, idx in enumerate(top_indices, start=1):
        rr = int(abs_rows[idx])
        cc = int(abs_cols[idx])
        m_lon, m_lat = client.rowcol_to_lonlat(rr, cc)
        matches.append({
            "rank": rank,
            "lat": m_lat,
            "lon": m_lon,
            "cosine_similarity": round(float(sims[idx]), 6),
            "distance_km": round(float(dists[idx]), 2),
            "grid_row": rr,
            "grid_col": cc,
            "cell_bbox": client.rowcol_to_bbox(rr, cc),
        })

    stats = {
        "valid_cells_searched": int(len(sims)),
        "eligible_cells": int(len(eligible_idx)),
        "mean_similarity": round(float(np.mean(sims)), 6),
        "std_similarity": round(float(np.std(sims)), 6),
        "p90_similarity": round(float(np.percentile(sims, 90)), 6),
        "max_similarity": round(float(np.max(sims)), 6),
        "min_similarity": round(float(np.min(sims)), 6),
    }

    return {
        "status": "success",
        "reference": {
            "label": ref_label or f"({ref_lat:.4f}, {ref_lon:.4f})",
            "requested_lon": float(ref_lon),
            "requested_lat": float(ref_lat),
            "cell_center_lon": ref_pt["cell_center_lon"],
            "cell_center_lat": ref_pt["cell_center_lat"],
            "grid_row": ref_pt["grid_row"],
            "grid_col": ref_pt["grid_col"],
            "cell_bbox": ref_pt["cell_bbox"],
        },
        "search_bbox": win_meta["snapped_bbox"],
        "min_distance_km": float(min_distance_km),
        "top_k": int(top_k),
        "matches": matches,
        "stats": stats,
        "window": win_meta,
        "similarity_raster": sim_raster,
        "provenance": COPERNICUS_EMBED_PROVENANCE,
    }


def similarity_to_geojson(result: Dict[str, Any]) -> Dict[str, Any]:
    """Convert landscape similarity search output to an RFC 7946 FeatureCollection."""
    ref = result["reference"]
    features: List[Dict[str, Any]] = [
        {
            "type": "Feature",
            "geometry": {
                "type": "Point",
                "coordinates": [ref["cell_center_lon"], ref["cell_center_lat"]],
            },
            "properties": {
                "role": "reference",
                "label": ref["label"],
                "cosine_similarity": 1.0,
                "distance_km": 0.0,
                "marker_color": "#38bdf8",
            },
        }
    ]
    for m in result.get("matches", []):
        features.append({
            "type": "Feature",
            "geometry": {
                "type": "Point",
                "coordinates": [m["lon"], m["lat"]],
            },
            "properties": {
                "role": "analog_match",
                "rank": m["rank"],
                "cosine_similarity": m["cosine_similarity"],
                "distance_km": m["distance_km"],
                "marker_color": "#34d399",
            },
        })
    return {"type": "FeatureCollection", "features": features}


def similarity_to_csv(result: Dict[str, Any]) -> str:
    """Convert top-K landscape similarity matches to CSV."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["rank", "lat", "lon", "cosine_similarity", "distance_km", "grid_row", "grid_col"])
    for m in result.get("matches", []):
        writer.writerow([
            m["rank"], m["lat"], m["lon"], m["cosine_similarity"],
            m["distance_km"], m["grid_row"], m["grid_col"],
        ])
    return buf.getvalue()


def _deterministic_cosine_kmeans(
    unit_vecs: np.ndarray, k: int, max_iter: int = 30
) -> Tuple[np.ndarray, np.ndarray]:
    """Deterministic cosine K-Means initialized via greedy farthest-cosine seeding."""
    n = unit_vecs.shape[0]
    k = max(1, min(k, n))

    # Deterministic seed 0: vector closest to mean unit direction (most central)
    mean_dir = unit_vecs.mean(axis=0)
    mean_norm = float(np.linalg.norm(mean_dir))
    if mean_norm > 1e-8:
        seed0 = int(np.argmin(unit_vecs @ (mean_dir / mean_norm)))
    else:
        seed0 = 0

    chosen = [seed0]
    max_sim_to_chosen = unit_vecs @ unit_vecs[seed0]
    for _ in range(1, k):
        # Pick point with minimum max cosine similarity to existing centroids
        cand_mask = np.ones(n, dtype=bool)
        cand_mask[chosen] = False
        masked_sim = np.where(cand_mask, max_sim_to_chosen, np.inf)
        nxt = int(np.argmin(masked_sim))
        chosen.append(nxt)
        nxt_sim = unit_vecs @ unit_vecs[nxt]
        max_sim_to_chosen = np.maximum(max_sim_to_chosen, nxt_sim)

    centroids = unit_vecs[chosen].copy()
    labels = np.zeros(n, dtype=np.int32)

    for _ in range(max_iter):
        sims = unit_vecs @ centroids.T  # (n, k)
        new_labels = np.argmax(sims, axis=1).astype(np.int32)
        if np.array_equal(new_labels, labels):
            break
        labels = new_labels

        for ci in range(k):
            members = unit_vecs[labels == ci]
            if len(members) == 0:
                # Re-seed empty cluster to the globally worst-fitting point
                assigned_sims = sims[np.arange(n), labels]
                worst = int(np.argmin(assigned_sims))
                centroids[ci] = unit_vecs[worst]
            else:
                c_vec = members.mean(axis=0)
                c_norm = float(np.linalg.norm(c_vec))
                if c_norm > 1e-8:
                    centroids[ci] = c_vec / c_norm

    return labels, centroids


def map_embedding_structure(
    client: CopernicusEmbedClient,
    bbox: List[float],
    n_clusters: int = 5,
    max_iter: int = 30,
) -> Dict[str, Any]:
    """Compute deterministic PCA-RGB visualization and cosine K-Means landscape clusters."""
    if n_clusters < 1:
        raise ValueError(f"n_clusters must be >= 1, got {n_clusters}")

    arr, win_meta = client.read_window(bbox)
    valid_mask = _compute_valid_mask(arr)
    win_h, win_w = arr.shape[:2]
    n_valid = int(valid_mask.sum())

    if n_valid < 3:
        raise ValueError(
            f"Need at least 3 valid land cells for PCA/clustering, found {n_valid} in bbox={bbox}."
        )

    effective_k = min(int(n_clusters), n_valid)
    warning: Optional[str] = None
    if effective_k < n_clusters:
        warning = (
            f"Requested n_clusters={n_clusters} exceeded valid land cell count ({n_valid}); "
            f"capped to effective_k={effective_k}."
        )

    valid_vecs = arr[valid_mask].astype(np.float64)
    centered = valid_vecs - valid_vecs.mean(axis=0, keepdims=True)
    _, singular_vals, vt = np.linalg.svd(centered, full_matrices=False)
    total_var = float(np.sum(singular_vals ** 2))
    var_ratios = (singular_vals ** 2) / max(total_var, 1e-12)

    n_pcs = min(3, vt.shape[0])
    # Fix sign deterministically: largest-magnitude loading in each PC is positive
    vt_top = vt[:n_pcs].copy()
    for i in range(n_pcs):
        max_j = int(np.argmax(np.abs(vt_top[i])))
        if vt_top[i, max_j] < 0:
            vt_top[i] *= -1.0

    scores = centered @ vt_top.T  # (n_valid, n_pcs)
    pc_raster = np.full((3, win_h, win_w), np.nan, dtype=np.float32)
    pca_rgba = np.zeros((win_h, win_w, 4), dtype=np.uint8)

    for ch in range(3):
        if ch < n_pcs:
            vals = scores[:, ch]
            pc_raster[ch][valid_mask] = vals.astype(np.float32)
            p2 = float(np.percentile(vals, 2))
            p98 = float(np.percentile(vals, 98))
            span = max(p98 - p2, 1e-8)
            norm = np.clip((vals - p2) / span * 255.0, 0.0, 255.0).astype(np.uint8)
            pca_rgba[valid_mask, ch] = norm
        else:
            pca_rgba[valid_mask, ch] = 0
    pca_rgba[valid_mask, 3] = 255

    # Cosine K-Means on L2-normalized valid vectors
    v32 = arr[valid_mask].astype(np.float32)
    unit_vecs = v32 / np.linalg.norm(v32, axis=1, keepdims=True)
    labels_zero, centroids = _deterministic_cosine_kmeans(unit_vecs, k=effective_k, max_iter=max_iter)

    cluster_raster = np.full((win_h, win_w), np.nan, dtype=np.float32)
    cluster_raster[valid_mask] = (labels_zero + 1).astype(np.float32)

    r0 = win_meta["row_start"]
    c0 = win_meta["col_start"]
    coords = np.argwhere(valid_mask)
    abs_rows = r0 + coords[:, 0]
    abs_cols = c0 + coords[:, 1]
    cell_lats = client.origin_lat - (abs_rows + 0.5) * client.scale_y
    cell_lons = client.origin_lon + (abs_cols + 0.5) * client.scale_x
    cell_areas = spherical_cell_area_km2(cell_lats, client.scale_x, client.scale_y)
    total_area_km2 = float(np.sum(cell_areas))

    clusters: List[Dict[str, Any]] = []
    for ci in range(effective_k):
        mask = labels_zero == ci
        cnt = int(mask.sum())
        if cnt == 0:
            continue
        c_vecs = unit_vecs[mask]
        c_sims = c_vecs @ centroids[ci]
        medoid_local = int(np.argmax(c_sims))
        m_global_idx = np.where(mask)[0][medoid_local]
        c_area = float(np.sum(cell_areas[mask]))
        clusters.append({
            "cluster_id": ci + 1,
            "color_hex": CLUSTER_HEX_PALETTE[ci % len(CLUSTER_HEX_PALETTE)],
            "pixel_count": cnt,
            "area_km2": round(c_area, 2),
            "area_pct": round(100.0 * c_area / max(total_area_km2, 1e-8), 2),
            "mean_intra_cosine": round(float(np.mean(c_sims)), 6),
            "medoid_lat": round(float(cell_lats[m_global_idx]), 6),
            "medoid_lon": round(float(cell_lons[m_global_idx]), 6),
        })

    pca_var = [round(float(var_ratios[i]), 6) if i < len(var_ratios) else 0.0 for i in range(3)]
    result: Dict[str, Any] = {
        "status": "success",
        "snapped_bbox": win_meta["snapped_bbox"],
        "window": win_meta,
        "requested_clusters": int(n_clusters),
        "effective_clusters": len(clusters),
        "total_valid_area_km2": round(total_area_km2, 2),
        "pca": {
            "pc1_explained_variance_ratio": pca_var[0],
            "pc2_explained_variance_ratio": pca_var[1],
            "pc3_explained_variance_ratio": pca_var[2],
            "cumulative_3pc_variance_ratio": round(float(sum(pca_var)), 6),
            "normalization": "2nd to 98th percentile per PC mapped to [0, 255] RGB; ocean alpha=0",
        },
        "clusters": clusters,
        "pca_rgba": pca_rgba,
        "pc_raster": pc_raster,
        "cluster_raster": cluster_raster,
        "provenance": COPERNICUS_EMBED_PROVENANCE,
    }
    if warning:
        result["warning"] = warning
    return result


def structure_to_geojson(result: Dict[str, Any]) -> Dict[str, Any]:
    """Convert cluster medoids from embedding structure mapping to RFC 7946 GeoJSON."""
    features: List[Dict[str, Any]] = []
    for cl in result.get("clusters", []):
        features.append({
            "type": "Feature",
            "geometry": {
                "type": "Point",
                "coordinates": [cl["medoid_lon"], cl["medoid_lat"]],
            },
            "properties": {
                "cluster_id": cl["cluster_id"],
                "color_hex": cl["color_hex"],
                "pixel_count": cl["pixel_count"],
                "area_km2": cl["area_km2"],
                "area_pct": cl["area_pct"],
                "mean_intra_cosine": cl["mean_intra_cosine"],
            },
        })
    return {"type": "FeatureCollection", "features": features}


def structure_to_csv(result: Dict[str, Any]) -> str:
    """Convert cluster summary statistics to CSV."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "cluster_id", "pixel_count", "area_km2", "area_pct",
        "mean_intra_cosine", "medoid_lat", "medoid_lon", "color_hex",
    ])
    for cl in result.get("clusters", []):
        writer.writerow([
            cl["cluster_id"], cl["pixel_count"], cl["area_km2"], cl["area_pct"],
            cl["mean_intra_cosine"], cl["medoid_lat"], cl["medoid_lon"], cl["color_hex"],
        ])
    return buf.getvalue()


def _write_geotiff_with_fallback(
    array: np.ndarray,
    bbox: List[float],
    output_path: Union[str, Path],
) -> Optional[Path]:
    """Export a 2D or 3D float GeoTIFF via visualizer.export_geotiff with pure-Python tifffile fallback."""
    res = export_geotiff(array=array, bbox=bbox, output_path=output_path)
    if res is not None:
        return Path(res).resolve()
    if not HAS_TIFFFILE:
        return None

    arr = np.asarray(array, dtype=np.float32)
    if arr.ndim == 2:
        height, width = arr.shape
        payload = arr
        extra_kw: Dict[str, Any] = {"photometric": "minisblack"}
    elif arr.ndim == 3:
        _, height, width = arr.shape
        payload = arr
        extra_kw = {"photometric": "minisblack", "planarconfig": "separate"}
    else:
        raise ValueError(f"Expected 2D or 3D array for GeoTIFF export, got shape {arr.shape}")

    min_lon, min_lat, max_lon, max_lat = bbox
    pixel_scale_x = (max_lon - min_lon) / max(1, width)
    pixel_scale_y = (max_lat - min_lat) / max(1, height)
    geokeys = (
        1, 1, 0, 2,
        1024, 0, 1, 2,
        2048, 0, 1, 4326,
    )
    extratags = [
        (33550, "d", 3, (pixel_scale_x, pixel_scale_y, 0.0), False),
        (33922, "d", 6, (0.0, 0.0, 0.0, min_lon, max_lat, 0.0), False),
        (34735, "H", len(geokeys), geokeys, False),
    ]
    out = Path(output_path).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    tifffile.imwrite(str(out), payload, extratags=extratags, **extra_kw)
    return out


def export_embedding_structure_visuals(
    result: Dict[str, Any],
    output_dir: Optional[Union[str, Path]] = None,
    name: str = "copernicus_embed_structure",
) -> Dict[str, Any]:
    """Write RGBA PCA-RGB PNG, 3-band PCA GeoTIFF, cluster GeoJSON, and interactive HTML map."""
    out_dir = get_output_dir(output_dir or DEFAULT_OUTPUT_DIR)
    bbox = result["snapped_bbox"]
    bbox_str = f"{bbox[0]:.4f}_{bbox[1]:.4f}_{bbox[2]:.4f}_{bbox[3]:.4f}"
    hash_tag = hashlib.sha256(f"{name}_{bbox_str}".encode("utf-8")).hexdigest()[:6]
    base_name = f"{_safe_slug(name)}_{hash_tag}"

    png_file = out_dir / f"{base_name}_pca_rgb.png"
    img = Image.fromarray(result["pca_rgba"], mode="RGBA")
    img.save(png_file, format="PNG", optimize=True)

    tif_file = out_dir / f"{base_name}_pca_3band.tif"
    tif_res = _write_geotiff_with_fallback(array=result["pc_raster"], bbox=bbox, output_path=tif_file)

    gj = structure_to_geojson(result)
    geojson_file = out_dir / f"{base_name}_clusters.geojson"
    export_geojson(gj, geojson_file)

    pca_meta = result["pca"]
    metrics = {
        "valid_pixels": result["window"]["valid_pixel_count"],
        "clusters": result["effective_clusters"],
        "area_km2": result["total_valid_area_km2"],
        "pc1_var": pca_meta["pc1_explained_variance_ratio"],
        "pc2_var": pca_meta["pc2_explained_variance_ratio"],
        "pc3_var": pca_meta["pc3_explained_variance_ratio"],
        "cum_3pc_var": pca_meta["cumulative_3pc_variance_ratio"],
    }
    html_file = out_dir / f"{base_name}_map.html"
    generate_standalone_map_html(
        preview_png_path=png_file,
        bbox=bbox,
        title="Copernicus-FM Embedding PCA-RGB & Clusters",
        vector_geojson=gj,
        colormap_legend={"name": "viridis", "min": "PC1/2/3 p2", "max": "PC1/2/3 p98"},
        metrics=metrics,
        output_path=html_file,
    )

    return {
        "preview_path": str(png_file.resolve()),
        "preview_uri": path_to_uri(png_file),
        "geotiff_path": str(tif_res.resolve()) if tif_res is not None else None,
        "geotiff_uri": path_to_uri(tif_res) if tif_res is not None else None,
        "geojson_path": str(geojson_file.resolve()),
        "geojson_uri": path_to_uri(geojson_file),
        "map_path": str(html_file.resolve()),
        "map_uri": path_to_uri(html_file),
    }


def _mean_best_match_cosine(src_unit: np.ndarray, dst_unit: np.ndarray, max_pairs: int = 2_000_000) -> float:
    """Compute mean max cosine similarity from each vector in src_unit to dst_unit."""
    n_src = src_unit.shape[0]
    n_dst = dst_unit.shape[0]
    if n_src * n_dst > max_pairs:
        max_side = max(1, int(math.sqrt(max_pairs)))
        if n_src > max_side:
            idx_s = np.linspace(0, n_src - 1, max_side, dtype=int)
            src_unit = src_unit[idx_s]
        if n_dst > max_side:
            idx_d = np.linspace(0, n_dst - 1, max_side, dtype=int)
            dst_unit = dst_unit[idx_d]
    # Process in chunks to keep memory small
    best_vals: List[np.ndarray] = []
    chunk = 256
    for i in range(0, src_unit.shape[0], chunk):
        sims = src_unit[i : i + chunk] @ dst_unit.T
        best_vals.append(np.max(sims, axis=1))
    return float(np.mean(np.concatenate(best_vals)))


def compare_regions(
    client: CopernicusEmbedClient,
    bbox_a: List[float],
    bbox_b: List[float],
    label_a: str = "Region A",
    label_b: str = "Region B",
) -> Dict[str, Any]:
    """Compare two geographic regions in Copernicus-FM 768-D latent embedding space."""
    arr_a, meta_a = client.read_window(bbox_a)
    arr_b, meta_b = client.read_window(bbox_b)

    mask_a = _compute_valid_mask(arr_a)
    mask_b = _compute_valid_mask(arr_b)
    n_a = int(mask_a.sum())
    n_b = int(mask_b.sum())

    if n_a == 0:
        raise ValueError(f"No valid land embeddings found in {label_a} bbox={bbox_a}.")
    if n_b == 0:
        raise ValueError(f"No valid land embeddings found in {label_b} bbox={bbox_b}.")

    va = arr_a[mask_a].astype(np.float32)
    vb = arr_b[mask_b].astype(np.float32)

    raw_mean_a = va.mean(axis=0)
    raw_mean_b = vb.mean(axis=0)
    centroid_l2_distance = float(np.linalg.norm(raw_mean_a - raw_mean_b))

    unit_a = va / np.linalg.norm(va, axis=1, keepdims=True)
    unit_b = vb / np.linalg.norm(vb, axis=1, keepdims=True)
    mean_unit_a = unit_a.mean(axis=0)
    mean_unit_b = unit_b.mean(axis=0)

    c_a = mean_unit_a / max(float(np.linalg.norm(mean_unit_a)), 1e-8)
    c_b = mean_unit_b / max(float(np.linalg.norm(mean_unit_b)), 1e-8)

    centroid_cosine = float(np.dot(c_a, c_b))
    cohesion_a = float(np.mean(unit_a @ c_a))
    cohesion_b = float(np.mean(unit_b @ c_b))
    best_a_to_b = _mean_best_match_cosine(unit_a, unit_b)
    best_b_to_a = _mean_best_match_cosine(unit_b, unit_a)
    linear_mmd_sq = float(np.sum((mean_unit_a - mean_unit_b) ** 2))

    diffs = np.abs(raw_mean_a - raw_mean_b)
    top_dims_idx = np.argsort(-diffs)[:10]
    top_divergent_dimensions = [
        {
            "dim": int(d),
            "mean_a": round(float(raw_mean_a[d]), 6),
            "mean_b": round(float(raw_mean_b[d]), 6),
            "abs_diff": round(float(diffs[d]), 6),
        }
        for d in top_dims_idx
    ]

    return {
        "status": "success",
        "region_a": {
            "label": label_a,
            "snapped_bbox": meta_a["snapped_bbox"],
            "valid_pixel_count": n_a,
            "intra_region_cohesion": round(cohesion_a, 6),
        },
        "region_b": {
            "label": label_b,
            "snapped_bbox": meta_b["snapped_bbox"],
            "valid_pixel_count": n_b,
            "intra_region_cohesion": round(cohesion_b, 6),
        },
        "metrics": {
            "centroid_cosine_similarity": round(centroid_cosine, 6),
            "centroid_l2_distance": round(centroid_l2_distance, 6),
            "intra_region_cohesion_a": round(cohesion_a, 6),
            "intra_region_cohesion_b": round(cohesion_b, 6),
            "mean_best_match_a_to_b": round(best_a_to_b, 6),
            "mean_best_match_b_to_a": round(best_b_to_a, 6),
            "linear_mmd_squared": round(linear_mmd_sq, 6),
        },
        "top_divergent_dimensions": top_divergent_dimensions,
        "provenance": COPERNICUS_EMBED_PROVENANCE,
    }


def export_similarity_visuals(
    result: Dict[str, Any],
    output_dir: Optional[Union[str, Path]] = None,
    name: str = "copernicus_embed_similarity",
) -> Dict[str, Any]:
    """Export cosine similarity PNG, GeoTIFF, GeoJSON, and interactive HTML map."""
    gj = similarity_to_geojson(result)
    ref = result["reference"]
    stats = result["stats"]
    metrics = {
        "reference": ref["label"],
        "matches_returned": len(result.get("matches", [])),
        "valid_cells": stats["valid_cells_searched"],
        "mean_cosine": stats["mean_similarity"],
        "max_cosine": stats["max_similarity"],
        "min_distance_km": result["min_distance_km"],
    }
    vis = export_visual_artifacts(
        array=result["similarity_raster"],
        bbox=result["search_bbox"],
        name=_safe_slug(name),
        colormap="viridis",
        vector_geojson=gj,
        output_dir=output_dir or DEFAULT_OUTPUT_DIR,
        title=f"Copernicus-FM Landscape Analogs: {ref['label']}",
        metrics=metrics,
        export_geotiff_raster=True,
    )
    if vis.get("geotiff_path") is None and vis.get("preview_path") is not None:
        tif_target = Path(vis["preview_path"]).with_suffix(".tif")
        tif_res = _write_geotiff_with_fallback(
            array=result["similarity_raster"],
            bbox=result["search_bbox"],
            output_path=tif_target,
        )
        if tif_res is not None:
            vis["geotiff_path"] = str(tif_res.resolve())
            vis["geotiff_uri"] = path_to_uri(tif_res)
            if isinstance(vis.get("visual_artifacts"), dict):
                vis["visual_artifacts"]["geotiff"] = vis["geotiff_path"]
                vis["visual_artifacts"]["geotiff_uri"] = vis["geotiff_uri"]
    return vis
