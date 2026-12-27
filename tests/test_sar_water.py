"""detect_water_sar: CDSE request format, calibrated-only water mapping, honest failure.

Scene records are real catalog metadata (CDSE / Planetary Computer, Storm
Daniel, Thessaly, Sept 2023), recorded on 2026-11-30. No imagery is used.
"""

import json

import numpy as np

from eo_mcp import server
from eo_mcp.core import sar
from eo_mcp.providers import cdse
from eo_mcp.providers.cdse import to_rfc3339_interval

BBOX = [21.95, 39.40, 22.20, 39.55]


def test_rfc3339_interval_from_bare_dates():
    assert to_rfc3339_interval("2023-09-08/2023-09-15") == "2023-09-08T00:00:00Z/2023-09-15T23:59:59Z"
    assert to_rfc3339_interval("2023-09-08") == "2023-09-08T00:00:00Z/2023-09-08T23:59:59Z"
    assert to_rfc3339_interval("2023-09-08/..") == "2023-09-08T00:00:00Z/.."
    assert to_rfc3339_interval("2023-09-08T06:00:00Z/2023-09-09T06:00:00Z") == "2023-09-08T06:00:00Z/2023-09-09T06:00:00Z"


class _Resp:
    def __init__(self, status, payload=None, text=""):
        self.status_code = status
        self._payload = payload or {}
        self.text = text

    def json(self):
        return self._payload


def test_cdse_search_sends_valid_collection_and_datetime(monkeypatch):
    sent = {}

    def fake_post(url, json=None, timeout=None):
        sent["url"], sent["json"] = url, json
        return _Resp(200, {"features": [{
            "id": "S1A_IW_GRDH_1SDV_20230912T163224_20230912T163249_050297_060E1D_6107_COG",
            "bbox": [20.9, 38.9, 24.1, 40.8],
            "properties": {"datetime": "2023-09-12T16:32:24.059385Z", "platform": "sentinel-1a",
                           "sat:orbit_state": "ascending", "sar:polarizations": ["VV", "VH"]},
            "assets": {"vv": {}, "vh": {}},
        }]})

    monkeypatch.setattr(cdse.httpx, "post", fake_post)
    items = cdse.search_cdse_sentinel1(BBOX, "2023-09-08/2023-09-15", limit=2)
    assert sent["url"].endswith("/search")
    assert sent["json"]["collections"] == ["sentinel-1-grd"]
    assert sent["json"]["datetime"] == "2023-09-08T00:00:00Z/2023-09-15T23:59:59Z"
    assert items[0]["orbit_state"] == "ascending"


def test_cdse_search_reports_http_errors(monkeypatch):
    monkeypatch.setattr(cdse.httpx, "post", lambda *a, **k: _Resp(400, text='{"detail":"bad"}'))
    items = cdse.search_cdse_sentinel1(BBOX, "2023-09-08/2023-09-15")
    assert "HTTP 400" in items[0]["error"]


def test_rtc_linear_to_db_keeps_nodata_as_nan():
    linear = np.array([[0.1, 0.01, -32768.0, 0.0]], dtype=np.float32)
    db = sar.rtc_linear_to_db(linear)
    assert np.allclose(db[0, :2], [-10.0, -20.0], atol=1e-4)
    assert np.isnan(db[0, 2]) and np.isnan(db[0, 3])


def test_choose_rtc_scene_prefers_full_coverage():
    feats = [
        {"id": "S1A_IW_GRDH_1SDV_20230913T043157_20230913T043222_050304_060E62_rtc",
         "bbox": [21.60475078210795, 37.91904879212907, 24.801323646217273, 39.81505480266716],
         "properties": {"datetime": "2023-09-13T04:32:10.326688Z"}, "assets": {"vv": {}}},
        {"id": "partial-footprint", "bbox": [22.10, 39.0, 23.0, 40.0],
         "properties": {"datetime": "2023-09-09T04:32:10Z"}, "assets": {"vv": {}}},
    ]
    assert sar.choose_rtc_scene(feats, BBOX)["id"].endswith("060E62_rtc")


def test_detect_water_sar_fails_honestly_without_calibrated_data(monkeypatch):
    monkeypatch.setattr(server, "search_cdse_sentinel1", lambda **k: [{
        "id": "S1A_IW_GRDH_1SDV_20230913T043157_20230913T043222_050304_060E62_9308_COG",
        "datetime": "2023-09-13T04:31:57.827516Z", "orbit_state": "descending", "polarizations": ["VV", "VH"]}])
    monkeypatch.setattr(server, "read_sentinel1_rtc_db", lambda *a, **k: {"error": "Planetary Computer unreachable"})
    out = json.loads(server.detect_water_sar(BBOX, "2023-09-08/2023-09-15"))
    assert out["status"] == "not_computed"
    assert "water_coverage_percentage" not in out
    assert out["copernicus_data_space"]["scene_count"] == 1
