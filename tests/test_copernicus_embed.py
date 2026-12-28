"""Comprehensive tests for ThinkingEarth / Copernicus-Embed integration."""

from __future__ import annotations

import json
import math
import struct
import zlib
from pathlib import Path
from typing import Tuple

import numpy as np
import pytest
from PIL import Image

from eo_mcp.core.copernicus_embed import (
    CopernicusEmbedClient,
    decode_float32_predictor3,
    decode_tiff_segment,
    encode_float32_predictor3,
    haversine_km,
    spherical_cell_area_km2,
)
from eo_mcp.registry import discover_tools, get_allowed_tools
from eo_mcp.server import (
    compare_copernicus_regions,
    find_similar_copernicus_landscapes,
    map_copernicus_embedding_structure,
    query_copernicus_embedding,
)


def _write_tiled_predictor3_geotiff(
    path: Path,
    array: np.ndarray,
    tile_h: int = 8,
    tile_w: int = 8,
    origin_lon: float = -180.125,
    origin_lat: float = 90.125,
    scale_x: float = 0.25,
    scale_y: float = 0.25,
) -> Path:
    """Write a genuine little-endian tiled DEFLATE Predictor=3 float32 GeoTIFF."""
    arr = np.asarray(array, dtype=np.float32)
    h, w, s = arr.shape
    tiles_down = math.ceil(h / tile_h)
    tiles_across = math.ceil(w / tile_w)

    tile_blobs = []
    for tr in range(tiles_down):
        for tc in range(tiles_across):
            padded = np.zeros((tile_h, tile_w, s), dtype=np.float32)
            r0, c0 = tr * tile_h, tc * tile_w
            vh = min(tile_h, h - r0)
            vw = min(tile_w, w - c0)
            padded[:vh, :vw, :] = arr[r0 : r0 + vh, c0 : c0 + vw, :]
            pred = encode_float32_predictor3(padded)
            comp = zlib.compress(pred, level=6)
            tile_blobs.append(comp)

    n_tiles = len(tile_blobs)
    # Place IFD at byte 8; compute payload offsets after IFD + external tag arrays
    # 18 IFD entries * 12 bytes + 2 (count) + 4 (next_ifd) = 222 bytes
    n_entries = 18
    ifd_offset = 8
    data_cursor = ifd_offset + 2 + n_entries * 12 + 4

    def _alloc(raw: bytes) -> int:
        nonlocal data_cursor
        off = data_cursor
        data_cursor += len(raw)
        if data_cursor % 2:
            data_cursor += 1
        return off

    extra_chunks = []

    def _put_extra(raw: bytes) -> int:
        off = _alloc(raw)
        extra_chunks.append((off, raw))
        return off

    bps_raw = struct.pack(f"<{s}H", *([32] * s))
    bps_off = _put_extra(bps_raw)

    sf_raw = struct.pack(f"<{s}H", *([3] * s))
    sf_off = _put_extra(sf_raw)

    pixel_scale_raw = struct.pack("<3d", scale_x, scale_y, 0.0)
    ps_off = _put_extra(pixel_scale_raw)

    tiepoint_raw = struct.pack("<6d", 0.0, 0.0, 0.0, origin_lon, origin_lat, 0.0)
    tp_off = _put_extra(tiepoint_raw)

    geokeys = (
        1, 1, 0, 2,
        1024, 0, 1, 2,
        2048, 0, 1, 4326,
    )
    gk_raw = struct.pack(f"<{len(geokeys)}H", *geokeys)
    gk_off = _put_extra(gk_raw)

    tile_bytecounts = [len(b) for b in tile_blobs]
    tile_offsets = []
    for blob in tile_blobs:
        tile_offsets.append(_put_extra(blob))

    if n_tiles > 1:
        to_off = _put_extra(struct.pack(f"<{n_tiles}I", *tile_offsets))
        tbc_off = _put_extra(struct.pack(f"<{n_tiles}I", *tile_bytecounts))
    else:
        to_off = tile_offsets[0]
        tbc_off = tile_bytecounts[0]

    # TIFF type codes: 3=SHORT, 4=LONG, 12=DOUBLE
    def _entry(tag: int, ttype: int, count: int, val_or_off: int) -> bytes:
        if ttype == 3 and count == 1:
            return struct.pack("<HHIH2x", tag, ttype, count, val_or_off)
        return struct.pack("<HHII", tag, ttype, count, val_or_off)

    entries = [
        _entry(256, 4, 1, w),               # ImageWidth
        _entry(257, 4, 1, h),               # ImageLength
        _entry(258, 3, s, bps_off),         # BitsPerSample
        _entry(259, 3, 1, 8),               # Compression = DEFLATE
        _entry(262, 3, 1, 1),               # Photometric = MinIsBlack
        _entry(277, 3, 1, s),               # SamplesPerPixel
        _entry(284, 3, 1, 1),               # PlanarConfiguration = Contig
        _entry(317, 3, 1, 3),               # Predictor = FloatingPoint (3)
        _entry(322, 4, 1, tile_w),          # TileWidth
        _entry(323, 4, 1, tile_h),          # TileLength
        _entry(324, 4, n_tiles, to_off),    # TileOffsets
        _entry(325, 4, n_tiles, tbc_off),   # TileByteCounts
        _entry(339, 3, s, sf_off),          # SampleFormat = IEEEFP (3)
        _entry(33550, 12, 3, ps_off),       # ModelPixelScaleTag
        _entry(33922, 12, 6, tp_off),       # ModelTiepointTag
        _entry(34735, 3, len(geokeys), gk_off),  # GeoKeyDirectoryTag
        # Keep strictly sorted ascending tags for TIFF 6.0 spec compliance
        _entry(34736, 12, 1, _put_extra(struct.pack("<d", 0.0))),  # GeoDoubleParamsTag (filler)
        _entry(34737, 2, 1, 0),             # GeoAsciiParamsTag (NUL)
    ]
    assert len(entries) == n_entries

    buf = bytearray(data_cursor)
    buf[0:8] = struct.pack("<2sHI", b"II", 42, ifd_offset)
    buf[ifd_offset : ifd_offset + 2] = struct.pack("<H", n_entries)
    pos = ifd_offset + 2
    for e in entries:
        buf[pos : pos + 12] = e
        pos += 12
    buf[pos : pos + 4] = struct.pack("<I", 0)
    for off, raw in extra_chunks:
        buf[off : off + len(raw)] = raw

    path.write_bytes(bytes(buf))
    return path


def _make_biome_fixture(tmp_path: Path) -> Tuple[Path, np.ndarray]:
    """Create a 14 x 18 x 16 tiled GeoTIFF spanning lon [0.0, 4.5], lat [46.5, 50.0]."""
    rng = np.random.default_rng(42)
    h, w, s = 14, 18, 16
    arr = np.zeros((h, w, s), dtype=np.float32)

    # Distinct unit biome prototypes
    proto_forest = np.zeros(s, dtype=np.float32)
    proto_forest[:4] = [3.0, 2.5, -1.5, 1.0]
    proto_urban = np.zeros(s, dtype=np.float32)
    proto_urban[4:8] = [3.2, -2.1, 2.8, 0.7]
    proto_desert = np.zeros(s, dtype=np.float32)
    proto_desert[8:12] = [-2.5, 3.5, 1.8, -1.2]
    proto_tundra = np.zeros(s, dtype=np.float32)
    proto_tundra[12:16] = [2.2, 1.9, -2.9, 2.4]

    # Populate land patches; leave bottom-right corner as exact-zero ocean
    for r in range(h):
        for c in range(w):
            if r >= 10 and c >= 12:
                continue  # ocean (exact zero vector)
            if r < 7 and c < 9:
                base = proto_forest
            elif r < 7 and c >= 9:
                base = proto_urban
            elif r >= 7 and c < 9:
                base = proto_desert
            else:
                base = proto_tundra
            noise = rng.normal(0.0, 0.12, size=s).astype(np.float32)
            arr[r, c, :] = base + noise

    # Note: pixel center of (0,0) = (origin_lon + 0.125, origin_lat - 0.125) = (0.0, 50.0)
    tif_path = tmp_path / "test_copernicus_embed.tif"
    _write_tiled_predictor3_geotiff(
        tif_path,
        arr,
        tile_h=8,
        tile_w=8,
        origin_lon=-0.125,
        origin_lat=50.125,
        scale_x=0.25,
        scale_y=0.25,
    )
    return tif_path, arr


def test_predictor3_roundtrip_bit_exact():
    rng = np.random.default_rng(123)
    arr = rng.normal(0.0, 5.0, size=(7, 11, 32)).astype(np.float32)
    arr[0, 0, :] = 0.0
    arr[3, 5, :4] = [-123.456, 0.0, 1e-5, 9876.54]
    encoded = encode_float32_predictor3(arr)
    decoded = decode_float32_predictor3(encoded, 7, 11, 32)
    assert np.array_equal(arr, decoded)

    comp = zlib.compress(encoded)
    decoded_seg = decode_tiff_segment(comp, 7, 11, 32, compression=8, predictor=3, byteorder="<")
    assert np.array_equal(arr, decoded_seg)


def test_predictor1_and_errors():
    arr = np.arange(2 * 3 * 4, dtype=np.float32).reshape(2, 3, 4)
    raw = arr.astype("<f4").tobytes()
    dec = decode_tiff_segment(raw, 2, 3, 4, compression=1, predictor=1, byteorder="<")
    assert np.array_equal(arr, dec)

    with pytest.raises(ValueError, match="compression"):
        decode_tiff_segment(raw, 2, 3, 4, compression=99, predictor=1)
    with pytest.raises(ValueError, match="predictor"):
        decode_tiff_segment(raw, 2, 3, 4, compression=1, predictor=99)


def test_coordinate_transforms_and_edge_clipping(tmp_path: Path):
    tif_path, arr = _make_biome_fixture(tmp_path)
    client = CopernicusEmbedClient(source=str(tif_path), cache_dir=tmp_path / "cache")

    # Pixel (0, 0) center is (0.0, 50.0)
    r, c = client.lonlat_to_rowcol(0.0, 50.0)
    assert (r, c) == (0, 0)
    lon, lat = client.rowcol_to_lonlat(0, 0)
    assert (lon, lat) == (0.0, 50.0)

    # Full-world coordinate wrapping check (standard 1440-col grid)
    gclient = object.__new__(CopernicusEmbedClient)
    gclient.origin_lon, gclient.origin_lat = -180.125, 90.125
    gclient.scale_x, gclient.scale_y = 0.25, 0.25
    gclient.width, gclient.height = 1440, 721
    assert gclient.lonlat_to_rowcol(180.0, 0.0) == gclient.lonlat_to_rowcol(-180.0, 0.0)

    # Multi-tile + edge-tile read matches source array bit-exactly
    win, meta = client.read_window([-0.125, 46.625, 4.375, 50.125])
    assert win.shape == arr.shape
    assert np.array_equal(win, arr)
    assert len(meta["tiles_loaded"]) == 6  # 2 tile rows x 3 tile cols
    assert meta["valid_pixel_count"] == 14 * 18 - (4 * 6)


def test_ocean_masking_and_query_tool(tmp_path: Path):
    tif_path, arr = _make_biome_fixture(tmp_path)

    # Land pixel with include_vector=True
    res = json.loads(
        query_copernicus_embedding(
            lon=0.5, lat=49.5, include_vector=True, source_path=str(tif_path)
        )
    )
    assert res["status"] == "success"
    assert res["valid"] is True
    assert res["dim"] == 16
    assert len(res["vector"]) == 16
    assert res["l2_norm"] > 1.0
    assert np.allclose(res["vector"], arr[2, 2, :], atol=1e-5)

    # Mean-pooled neighborhood
    pooled = json.loads(
        query_copernicus_embedding(
            lon=0.5, lat=49.5, radius_deg=0.5, source_path=str(tif_path)
        )
    )
    assert pooled["status"] == "success"
    assert pooled["mode"] == "mean_pooled"
    assert pooled["valid_cells_pooled"] >= 9

    # Ocean pixel (row=12, col=15 -> lon=3.75, lat=47.0)
    ocean = json.loads(
        query_copernicus_embedding(lon=3.75, lat=47.0, source_path=str(tif_path))
    )
    assert ocean["status"] == "nodata_ocean"
    assert ocean["valid"] is False
    assert ocean["l2_norm"] == 0.0
    assert "vector" not in ocean
    assert ocean["nearest_valid_cell"] is not None
    assert ocean["nearest_valid_cell"]["distance_km"] > 0

    # Missing arguments returns clean error JSON
    err = json.loads(query_copernicus_embedding(source_path=str(tif_path)))
    assert "error" in err


def test_similarity_search_all_formats_and_visuals(tmp_path: Path):
    tif_path, _ = _make_biome_fixture(tmp_path)
    out_dir = tmp_path / "vis_sim"
    bbox = [-0.125, 46.625, 4.375, 50.125]

    raw_sum = find_similar_copernicus_landscapes(
        search_bbox=bbox,
        reference_lon=0.25,
        reference_lat=49.75,
        top_k=5,
        min_distance_km=50.0,
        format="summary",
        export_visuals=True,
        output_dir=str(out_dir),
        source_path=str(tif_path),
    )
    data = json.loads(raw_sum)
    assert data["status"] == "success"
    assert len(data["matches"]) == 5
    # Matches must obey min_distance_km and rank descending by cosine similarity
    sims = [m["cosine_similarity"] for m in data["matches"]]
    assert sims == sorted(sims, reverse=True)
    assert all(m["distance_km"] >= 50.0 for m in data["matches"])
    # Top matches should come from the forest quadrant (lat >= 48.25, lon <= 2.25)
    assert all(m["lat"] >= 48.25 and m["lon"] <= 2.25 for m in data["matches"])
    assert sims[0] > 0.95

    vis = data["visual_artifacts"]
    for key in ("preview_path", "geotiff_path", "geojson_path", "map_path"):
        assert vis[key] is not None
        assert Path(vis[key]).is_file()

    # GeoJSON format
    gj = json.loads(
        find_similar_copernicus_landscapes(
            search_bbox=bbox,
            reference_lon=0.25,
            reference_lat=49.75,
            top_k=3,
            min_distance_km=40.0,
            format="geojson",
            source_path=str(tif_path),
        )
    )
    assert gj["type"] == "FeatureCollection"
    assert len(gj["features"]) == 4  # 1 reference + 3 matches

    # CSV format
    csv_out = find_similar_copernicus_landscapes(
        search_bbox=bbox,
        reference_lon=0.25,
        reference_lat=49.75,
        top_k=3,
        min_distance_km=40.0,
        format="csv",
        source_path=str(tif_path),
    )
    assert "rank,lat,lon,cosine_similarity" in csv_out

    # Ocean reference raises clear error JSON
    bad = json.loads(
        find_similar_copernicus_landscapes(
            search_bbox=bbox,
            reference_lon=3.75,
            reference_lat=47.0,
            source_path=str(tif_path),
        )
    )
    assert "error" in bad


def test_structure_mapping_pca_kmeans_and_transparent_ocean(tmp_path: Path):
    tif_path, _ = _make_biome_fixture(tmp_path)
    out_dir = tmp_path / "vis_struct"
    bbox = [-0.125, 46.625, 4.375, 50.125]

    raw = map_copernicus_embedding_structure(
        bbox=bbox,
        n_clusters=4,
        format="summary",
        export_visuals=True,
        output_dir=str(out_dir),
        source_path=str(tif_path),
    )
    data = json.loads(raw)
    assert data["status"] == "success"
    assert data["effective_clusters"] == 4
    pca = data["pca"]
    for key in (
        "pc1_explained_variance_ratio",
        "pc2_explained_variance_ratio",
        "pc3_explained_variance_ratio",
    ):
        assert 0.0 < pca[key] <= 1.0
    assert pca["cumulative_3pc_variance_ratio"] <= 1.0001
    assert all(cl["area_km2"] > 0 and cl["mean_intra_cosine"] > 0.9 for cl in data["clusters"])

    # Determinism check
    raw2 = map_copernicus_embedding_structure(
        bbox=bbox, n_clusters=4, format="summary", export_visuals=False, source_path=str(tif_path)
    )
    assert json.loads(raw2)["clusters"] == data["clusters"]

    # Check visual artifacts and ocean alpha==0 in RGBA PCA-RGB PNG
    vis = data["visual_artifacts"]
    for key in ("preview_path", "geotiff_path", "geojson_path", "map_path"):
        assert vis[key] is not None
        assert Path(vis[key]).is_file()
    rgba = np.array(Image.open(vis["preview_path"]))
    assert rgba.shape == (14, 18, 4)
    assert rgba[0, 0, 3] == 255      # land opaque
    assert np.all(rgba[10:, 12:, 3] == 0)  # ocean fully transparent

    # GeoJSON and CSV formats
    gj = json.loads(
        map_copernicus_embedding_structure(
            bbox=bbox, n_clusters=4, format="geojson", source_path=str(tif_path)
        )
    )
    assert gj["type"] == "FeatureCollection"
    assert len(gj["features"]) == 4

    csv_out = map_copernicus_embedding_structure(
        bbox=bbox, n_clusters=4, format="csv", source_path=str(tif_path)
    )
    assert "cluster_id,pixel_count,area_km2" in csv_out


def test_compare_regions_metrics(tmp_path: Path):
    tif_path, _ = _make_biome_fixture(tmp_path)
    forest_box = [-0.125, 48.5, 2.0, 50.125]
    urban_box = [2.25, 48.5, 4.375, 50.125]

    same = json.loads(
        compare_copernicus_regions(
            bbox_a=forest_box,
            bbox_b=forest_box,
            location_a="Forest A",
            location_b="Forest B",
            source_path=str(tif_path),
        )
    )
    assert same["status"] == "success"
    assert pytest.approx(same["metrics"]["centroid_cosine_similarity"], abs=1e-5) == 1.0
    assert pytest.approx(same["metrics"]["linear_mmd_squared"], abs=1e-5) == 0.0
    assert pytest.approx(same["metrics"]["mean_best_match_a_to_b"], abs=1e-5) == 1.0

    diff = json.loads(
        compare_copernicus_regions(
            bbox_a=forest_box,
            bbox_b=urban_box,
            location_a="Forest",
            location_b="Urban",
            source_path=str(tif_path),
        )
    )
    assert diff["metrics"]["centroid_cosine_similarity"] < 0.1
    assert diff["metrics"]["linear_mmd_squared"] > 1.0
    assert len(diff["top_divergent_dimensions"]) == 10


def test_registry_discovery_and_geodesy_helpers():
    disc = discover_tools(category="foundation_models")
    assert disc["categories_matched"] == 1
    tools = disc["results"]["foundation_models"]["tools"]
    assert set(tools) == {
        "query_copernicus_embedding",
        "find_similar_copernicus_landscapes",
        "map_copernicus_embedding_structure",
        "compare_copernicus_regions",
    }
    for prof in ("foundation_models", "embeddings"):
        allowed = get_allowed_tools(prof)
        for t in tools:
            assert t in allowed

    # Equator 0.25 x 0.25 cell area ~ 772 km^2; high-lat smaller
    eq_area = spherical_cell_area_km2(0.0)
    hi_area = spherical_cell_area_km2(60.0)
    assert 760.0 < eq_area < 785.0
    assert hi_area < eq_area * 0.55
    assert pytest.approx(haversine_km(0.0, 0.0, 0.0, 1.0), abs=0.5) == 111.19


def test_zero_em_dashes_in_new_files():
    root = Path(__file__).resolve().parent.parent
    for rel in ("src/eo_mcp/core/copernicus_embed.py", "tests/test_copernicus_embed.py"):
        text = (root / rel).read_text(encoding="utf-8")
        assert "\u2014" not in text, f"Found em dash in {rel}"
