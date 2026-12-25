"""Unit tests for calibrated Sentinel-1 RTC SAR workflows and helpers."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from unittest.mock import patch

import numpy as np
import pytest

from eo_mcp.core import sar_rtc
from eo_mcp.core.s2_grid import scale_offset
from eo_mcp import workflows


def _fake_feature(
    fid: str,
    dt: str,
    bbox,
    orbit: int = 175,
    orbit_state: str = "ascending",
    platform: str = "SENTINEL-1A",
    has_vv: bool = True,
):
    assets = {"vv": {"href": f"https://example.invalid/{fid}.tif"}} if has_vv else {}
    return {
        "id": fid,
        "bbox": list(bbox),
        "properties": {
            "datetime": dt,
            "platform": platform,
            "sat:relative_orbit": orbit,
            "sat:orbit_state": orbit_state,
        },
        "assets": assets,
    }


def test_to_rfc3339_interval_and_epoch_window():
    assert sar_rtc.to_rfc3339_interval("2023-09-07/2023-09-19") == (
        "2023-09-07T00:00:00Z/2023-09-19T23:59:59Z"
    )
    assert sar_rtc.epoch_window("2023-09-07", "post", days=12) == "2023-09-07/2023-09-19"
    assert sar_rtc.epoch_window("2023-09-07", "pre", days=12) == "2023-08-26/2023-09-07"
    assert sar_rtc.epoch_window("2023-08-01/2023-08-31", "pre") == "2023-08-01/2023-08-31"


def test_utm_epsg_and_make_grid():
    assert sar_rtc.utm_epsg_for_bbox([21.95, 39.40, 22.20, 39.55]) == 32634
    assert sar_rtc.utm_epsg_for_bbox([-58.5, -34.7, -58.3, -34.5]) == 32721
    grid = sar_rtc.make_grid([21.95, 39.40, 22.20, 39.55], resolution_m=20.0)
    assert grid["crs"] == "EPSG:32634"
    assert grid["pixel_size_m"] == 20.0
    assert grid["width"] > 0 and grid["height"] > 0


def test_linear_to_db_nan():
    arr = np.array([1.0, 0.01, 0.0, -5.0, np.nan], dtype=np.float32)
    out = sar_rtc.linear_to_db_nan(arr)
    assert np.isclose(out[0], 0.0, atol=1e-5)
    assert np.isclose(out[1], -20.0, atol=1e-4)
    assert np.isnan(out[2]) and np.isnan(out[3]) and np.isnan(out[4])


def test_choose_pre_pass_prefers_same_viewing_geometry():
    aoi = [21.95, 39.40, 22.20, 39.55]
    full = [21.0, 39.0, 23.0, 40.0]
    post_feats = [
        _fake_feature("post_175", "2023-09-12T16:32:36Z", full, orbit=175, orbit_state="ascending"),
    ]
    pre_feats = [
        _fake_feature("pre_102_newer", "2023-09-05T04:30:00Z", full, orbit=102, orbit_state="descending"),
        _fake_feature("pre_175_same", "2023-08-19T16:32:35Z", full, orbit=175, orbit_state="ascending"),
    ]
    post_pass = sar_rtc.choose_post_pass(sar_rtc.group_passes(post_feats, aoi))
    pre_pass = sar_rtc.choose_pre_pass(sar_rtc.group_passes(pre_feats, aoi), post_pass)
    assert post_pass is not None and pre_pass is not None
    assert pre_pass["relative_orbit"] == 175
    assert pre_pass["orbit_state"] == "ascending"


def test_read_rtc_pair_no_data_never_invents_pixels():
    with patch.object(sar_rtc, "search_rtc", return_value={"features": []}):
        res = sar_rtc.read_rtc_pair([21.95, 39.40, 22.20, 39.55], "2023-08-20", "2023-09-12")
    assert res["status"] == "no_data"
    assert "pre_db" not in res and "post_db" not in res


def test_read_rtc_pair_error_returns_not_computed():
    with patch.object(sar_rtc, "search_rtc", return_value={"error": "HTTP 503"}):
        res = sar_rtc.read_rtc_pair([21.95, 39.40, 22.20, 39.55], "2023-08-20", "2023-09-12")
    assert res["status"] == "not_computed"
    assert "HTTP 503" in res["reason"]


def test_s2_grid_scale_offset_respects_boa_offset_applied():
    class _Asset:
        extra_fields = {"raster:bands": [{"scale": 0.0001, "offset": -0.1}]}

    s1, o1 = scale_offset(_Asset(), {"earthsearch:boa_offset_applied": True, "s2:processing_baseline": "05.09"})
    assert s1 == pytest.approx(0.0001)
    assert o1 == pytest.approx(0.0)

    s2, o2 = scale_offset(_Asset(), {"earthsearch:boa_offset_applied": False, "s2:processing_baseline": "05.09"})
    assert s2 == pytest.approx(0.0001)
    assert o2 == pytest.approx(-0.1)


def _mock_rtc_pair():
    # 10x10 grid at 20 m -> 0.04 ha per pixel, total 4.0 ha.
    # Top 2 rows: permanent water (-22 dB pre and post).
    # Rows 2..4: flooded land (-10 dB pre -> -21 dB post, drop = -11 dB).
    # Rows 5..9: unaffected land (-10 dB pre and post).
    pre_db = np.full((10, 10), -10.0, dtype=np.float32)
    post_db = np.full((10, 10), -10.0, dtype=np.float32)
    pre_db[0:2, :] = -22.0
    post_db[0:2, :] = -22.0
    post_db[2:5, :] = -21.0
    return {
        "status": "ok",
        "pre_db": pre_db,
        "post_db": post_db,
        "grid": {
            "crs": "EPSG:32634",
            "pixel_size_m": 20.0,
            "width": 10,
            "height": 10,
            "bbox_wgs84": [21.95, 39.40, 22.00, 39.45],
        },
        "pre": {
            "source": sar_rtc.SOURCE_LABEL,
            "collection": "sentinel-1-rtc",
            "scene_ids": ["S1A_PRE"],
            "datetime_utc": "2023-08-26T16:24:24Z",
            "relative_orbit": 102,
            "orbit_state": "ascending",
            "polarization": "VV",
        },
        "post": {
            "source": sar_rtc.SOURCE_LABEL,
            "collection": "sentinel-1-rtc",
            "scene_ids": ["S1A_POST"],
            "datetime_utc": "2023-09-07T16:24:24Z",
            "relative_orbit": 102,
            "orbit_state": "ascending",
            "polarization": "VV",
        },
        "same_viewing_geometry": True,
        "common_valid_fraction": 1.0,
    }


def test_detect_flood_inundation_sar_computes_real_areas(tmp_path):
    flat_dem = {"status": "ok", "dem": np.full((10, 10), 100.0, dtype=np.float32), "tile_ids": ["DEM_1"]}
    with patch.object(sar_rtc, "read_rtc_pair", return_value=_mock_rtc_pair()),          patch.object(workflows, "_read_dem_on_grid", return_value=flat_dem):
        out = json.loads(workflows.detect_flood_inundation(
            location=[21.95, 39.40, 22.00, 39.45],
            flood_date="2023-09-07",
            sensor="sar",
            output_dir=str(tmp_path),
        ))
    assert out["status"] == "computed"
    assert out["sensor"] == "sar"
    # 30 pixels * 0.04 ha = 1.2 ha flooded; 20 pixels * 0.04 ha = 0.8 ha permanent water
    assert out["inundated_land_area_ha"] == pytest.approx(1.2, abs=0.01)
    assert out["permanent_water_area_ha"] == pytest.approx(0.8, abs=0.01)
    assert out["provenance"]["same_viewing_geometry"] is True


def test_detect_flood_inundation_sar_no_data_propagates(tmp_path):
    with patch.object(sar_rtc, "read_rtc_pair", return_value={"status": "no_data", "reason": "no pass"}):
        out = json.loads(workflows.detect_flood_inundation(
            location=[21.95, 39.40, 22.00, 39.45],
            flood_date="2023-09-07",
            sensor="sar",
            output_dir=str(tmp_path),
        ))
    assert out["status"] == "no_data"
    assert "inundated_land_area_ha" not in out


def test_detect_planetary_change_sar_ratio(tmp_path):
    with patch.object(sar_rtc, "read_rtc_pair", return_value=_mock_rtc_pair()):
        out = json.loads(workflows.detect_planetary_change(
            location=[21.95, 39.40, 22.00, 39.45],
            epoch1_date="2023-08-26",
            epoch2_date="2023-09-07",
            method="sar_ratio",
            output_dir=str(tmp_path),
        ))
    assert out["status"] == "computed"
    assert out["method"] == "sar_ratio"
    assert out["provenance"]["same_viewing_geometry"] is True


def test_assess_disaster_damage_sar_and_optical_not_computed(tmp_path):
    opt = json.loads(workflows.assess_disaster_damage(
        location=[21.95, 39.40, 22.00, 39.45],
        pre_event_date="2023-08-26",
        post_event_date="2023-09-07",
        sensor="optical",
        output_dir=str(tmp_path),
    ))
    assert opt["status"] == "not_computed"

    with patch.object(sar_rtc, "read_rtc_pair", return_value=_mock_rtc_pair()):
        sar = json.loads(workflows.assess_disaster_damage(
            location=[21.95, 39.40, 22.00, 39.45],
            pre_event_date="2023-08-26",
            post_event_date="2023-09-07",
            sensor="sentinel1_sar",
            output_dir=str(tmp_path),
        ))
    assert sar["status"] == "computed"
    # 30 pixels dropped by -11 dB (<= -6 dB -> destroyed) = 1.2 ha out of 4.0 ha (30%)
    assert sar["damage_scorecard"]["destroyed_ha"] == pytest.approx(1.2, abs=0.01)
    assert sar["damage_scorecard"]["destroyed_percent"] == pytest.approx(30.0, abs=0.1)
    assert sar["damage_scorecard"]["total_surveyed_ha"] == pytest.approx(4.0, abs=0.01)
