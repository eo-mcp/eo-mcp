"""Post-event scene selection for detect_flood_inundation.

The scene records below are real Earth Search sentinel-2-l2a search results
(ids, acquisition times, cloud cover, footprints) for the Palamas / Thessaly
plain box during the Storm Daniel flood (rain 4-7 Sep 2023), recorded on
2026-11-30. Only catalog metadata is used; no imagery is involved.
"""

import json
from datetime import datetime

from eo_mcp import workflows
from eo_mcp.core.models import STACSearchResultItem
from eo_mcp.workflows import select_post_event_scene

AOI = [22.25, 39.40, 22.45, 39.55]
FLOOD_DATE = datetime(2023, 9, 7)

_RECORDED = [
    ("S2A_34SEJ_20230915_0_L2A", "2023-09-15 09:29:43.736000+00:00", 21.7, [20.9998, 38.754, 22.2813, 39.7503]),
    ("S2A_34SFJ_20230915_0_L2A", "2023-09-15 09:29:40.250000+00:00", 15.1, [22.1509, 38.7359, 23.4479, 39.7444]),
    ("S2B_34SEJ_20230910_0_L2A", "2023-09-10 09:29:43.629000+00:00", 1.2, [20.9998, 38.754, 22.2813, 39.7503]),
    ("S2B_34SFJ_20230910_0_L2A", "2023-09-10 09:29:40.232000+00:00", 6.0, [22.1509, 38.7359, 23.4455, 39.7444]),
    ("S2B_34SEJ_20230831_0_L2A", "2023-08-31 09:29:44.494000+00:00", 13.1, [20.9998, 38.754, 22.2813, 39.7503]),
    ("S2B_34SFJ_20230831_0_L2A", "2023-08-31 09:29:41.013000+00:00", 1.2, [22.1509, 38.7359, 23.4479, 39.7444]),
]


def _scenes(records=_RECORDED):
    return [
        STACSearchResultItem(id=i, collection="sentinel-2-l2a", datetime=d, cloud_cover=c, bbox=b, assets=["green", "swir16"])
        for i, d, c, b in records
    ]


def test_pre_event_scene_is_never_chosen():
    # The 31 Aug FJ scene is the clearest (1.2 %) and covers the box, but it
    # predates the flood, so it must not be picked.
    chosen = select_post_event_scene(_scenes(), FLOOD_DATE, AOI)
    assert chosen is not None
    assert chosen.id == "S2B_34SFJ_20230910_0_L2A"


def test_only_pre_event_scenes_returns_none():
    pre_only = [r for r in _RECORDED if r[1].startswith("2023-08")]
    assert select_post_event_scene(_scenes(pre_only), FLOOD_DATE, AOI) is None


def test_full_coverage_preferred_over_partial_tile():
    # The EJ tile reaches only 22.28 E, i.e. ~15 % of the box. The FJ tile
    # from the same pass covers it all and must win even with more cloud.
    same_day = [r for r in _RECORDED if "20230910" in r[0]]
    chosen = select_post_event_scene(_scenes(same_day), FLOOD_DATE, AOI)
    assert chosen.id == "S2B_34SFJ_20230910_0_L2A"


def test_scene_on_event_day_counts_as_post_event():
    chosen = select_post_event_scene(_scenes(), datetime(2023, 9, 10), AOI)
    assert chosen.id == "S2B_34SFJ_20230910_0_L2A"


def test_workflow_searches_from_event_date_forward(monkeypatch):
    calls = []

    def fake_search(**kwargs):
        calls.append(kwargs)
        if kwargs["collections"] == ["sentinel-2-l2a"]:
            pre_only = [r for r in _RECORDED if r[1].startswith("2023-08")]
            return _scenes(pre_only)
        return []

    monkeypatch.setattr(workflows, "search_stac_catalog", fake_search)
    out = json.loads(workflows.detect_flood_inundation(location="22.25, 39.40, 22.45, 39.55", flood_date="2023-09-07"))

    s2_call = next(c for c in calls if c["collections"] == ["sentinel-2-l2a"])
    assert s2_call["datetime_range"].startswith("2023-09-07/")
    assert "error" in out and "post-event" in out["error"]
    assert "scene_id" not in out
