"""Unit tests for real pre-event Sentinel-2 permanent water baseline in detect_flood_inundation."""

from __future__ import annotations

import json
from datetime import datetime

import numpy as np
import pytest

from eo_mcp import workflows
from eo_mcp.core.models import STACSearchResultItem
from eo_mcp.workflows import (
    _compute_flood_masks,
    _resolve_pre_event_window,
    select_pre_event_scene,
)

AOI = [21.95, 39.40, 22.20, 39.55]
FLOOD_DATE = datetime(2023, 9, 7)

_PRE_RECORDS = [
    ("S2B_34SEJ_20230910_0_L2A", "2023-09-10 09:29:43.629000+00:00", 1.2, [20.9998, 38.754, 22.2813, 39.7503]),
    ("S2A_34SEJ_20230907_0_L2A", "2023-09-07 09:29:43.000000+00:00", 0.5, [20.9998, 38.754, 22.2813, 39.7503]),
    ("S2B_34SFJ_20230831_0_L2A", "2023-08-31 09:29:41.013000+00:00", 1.2, [22.1509, 38.7359, 23.4479, 39.7444]),
    ("S2B_34SEJ_20230831_0_L2A", "2023-08-31 09:29:44.494000+00:00", 13.1, [20.9998, 38.754, 22.2813, 39.7503]),
    ("S2B_34SEJ_20230722_0_L2A", "2023-07-22 09:29:45.717000+00:00", 0.0, [20.9998, 38.754, 22.2813, 39.7503]),
]


def _scenes(records=_PRE_RECORDS):
    return [
        STACSearchResultItem(
            id=i, collection="sentinel-2-l2a", datetime=d, cloud_cover=c, bbox=b, assets=["green", "swir16", "scl"]
        )
        for i, d, c, b in records
    ]


def test_select_pre_event_scene_excludes_event_day_and_after():
    post_and_event = [r for r in _PRE_RECORDS if r[1].startswith("2023-09")]
    assert select_pre_event_scene(_scenes(post_and_event), FLOOD_DATE, AOI) is None


def test_select_pre_event_scene_prefers_full_coverage_matching_tile_and_lowest_cloud():
    chosen = select_pre_event_scene(_scenes(), FLOOD_DATE, AOI, preferred_mgrs_tile="34SEJ")
    assert chosen is not None
    assert chosen.id == "S2B_34SEJ_20230722_0_L2A"


def test_resolve_pre_event_window_defaults_and_clamps_before_event():
    assert _resolve_pre_event_window(FLOOD_DATE, None) == "2023-07-09/2023-09-06"
    assert _resolve_pre_event_window(FLOOD_DATE, "2023-08-01/2023-08-31") == "2023-08-01/2023-08-31"
    # End date on or after flood_date is clamped to flood_date - 1 day
    assert _resolve_pre_event_window(FLOOD_DATE, "2023-08-01/2023-09-10") == "2023-08-01/2023-09-06"
    # Single date expands to a 30-day lookback window ending on that date
    assert _resolve_pre_event_window(FLOOD_DATE, "2023-08-20") == "2023-07-21/2023-08-20"


def test_compute_flood_masks_subtracts_baseline_water_and_keeps_deep_floodwater():
    # 10x10 grid:
    # Rows 0..1: permanent river (MNDWI 0.6 pre and post)
    # Rows 2..5: deep new floodwater (MNDWI -0.3 pre -> 0.85 post; must NOT be called permanent!)
    # Row 6: steep mountain shadow (MNDWI 0.5 post, slope 12 deg > 5 deg -> shadow false positive)
    # Rows 7..9: dry land (MNDWI -0.3 pre and post)
    pre_mndwi = np.full((10, 10), -0.3, dtype=np.float32)
    post_mndwi = np.full((10, 10), -0.3, dtype=np.float32)
    slope = np.full((10, 10), 1.0, dtype=np.float32)

    pre_mndwi[0:2, :] = 0.6
    post_mndwi[0:2, :] = 0.6
    post_mndwi[2:6, :] = 0.85
    post_mndwi[6:7, :] = 0.5
    slope[6:7, :] = 12.0

    valid = np.ones((10, 10), dtype=bool)
    masks = _compute_flood_masks(post_mndwi, valid, pre_mndwi, valid, slope, slope_threshold_deg=5.0)

    assert int(np.sum(masks["permanent_water"])) == 20
    assert int(np.sum(masks["baseline_water"])) == 20
    assert int(np.sum(masks["inundated_land"])) == 40
    assert int(np.sum(masks["shadow_false_positives"])) == 10


def test_detect_flood_inundation_returns_no_data_when_no_pre_event_scene(monkeypatch):
    def fake_search(**kwargs):
        if kwargs["collections"] == ["cop-dem-glo-30"]:
            return [STACSearchResultItem(id="DEM_1", collection="cop-dem-glo-30", datetime="2021-01-01Z", bbox=AOI, assets=["data"])]
        if kwargs["datetime_range"].startswith("2023-09-07/"):
            return [_scenes()[0]]  # post-event scene exists
        return []  # no pre-event baseline scene

    monkeypatch.setattr(workflows, "search_stac_catalog", fake_search)
    out = json.loads(workflows.detect_flood_inundation(location=AOI, flood_date="2023-09-07"))
    assert out["status"] == "no_data"
    assert "pre-event" in out["reason"].lower()
    assert "inundated_land_area_ha" not in out


def test_detect_flood_inundation_uses_custom_pre_event_date_range(monkeypatch):
    seen_ranges = []

    def fake_search(**kwargs):
        if kwargs["collections"] == ["sentinel-2-l2a"]:
            seen_ranges.append(kwargs["datetime_range"])
            if kwargs["datetime_range"].startswith("2023-09-07/"):
                return [_scenes()[0]]
            return []
        if kwargs["collections"] == ["cop-dem-glo-30"]:
            return [STACSearchResultItem(id="DEM_1", collection="cop-dem-glo-30", datetime="2021-01-01Z", bbox=AOI, assets=["data"])]
        return []

    monkeypatch.setattr(workflows, "search_stac_catalog", fake_search)
    out = json.loads(workflows.detect_flood_inundation(
        location=AOI,
        flood_date="2023-09-07",
        pre_event_date_range="2023-08-01/2023-08-25",
    ))
    assert "2023-08-01/2023-08-25" in seen_ranges
    assert out["baseline_window"] == "2023-08-01/2023-08-25"
