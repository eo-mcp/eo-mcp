"""Tests for NASA OPERA provider and query_nasa_opera tool."""

import json
import pytest
from eo_mcp.providers.opera import (
    search_opera_products,
    list_opera_product_types,
    OPERA_COLLECTIONS
)
from eo_mcp.server import query_nasa_opera


def test_list_opera_product_types():
    coll = list_opera_product_types()
    assert "dswx" in coll
    assert "dist" in coll
    assert "rtc" in coll
    assert coll["dswx"]["id"] == "OPERA_L3_DSWX-HLS_V1_1.0"
    assert coll["dswx"]["provider"] == "POCLOUD"


def test_search_opera_products():
    bbox = [-0.42, 39.42, -0.32, 39.50]
    date_range = "2024-06-01/2024-06-30"

    products = search_opera_products(
        product_type="dswx",
        bbox=bbox,
        datetime_range=date_range,
        limit=2
    )
    assert len(products) > 0
    prod = products[0]
    assert prod.product_type == "dswx"
    assert "B01_WTR" in prod.assets or len(prod.assets) > 0
    assert len(prod.bbox) == 4


def test_query_nasa_opera_tool_summary():
    bbox = [-0.42, 39.42, -0.32, 39.50]
    res_str = query_nasa_opera(
        bbox=bbox,
        datetime_range="2024-06-01/2024-06-30",
        product_type="dist",
        format="summary"
    )
    data = json.loads(res_str)
    assert data["provider"] == "NASA JPL OPERA via NASA CMR"
    assert data["product_type"] == "dist"
    assert data["granules_found"] >= 1
    assert "items" in data


def test_query_nasa_opera_tool_geojson():
    bbox = [-0.42, 39.42, -0.32, 39.50]
    res_str = query_nasa_opera(
        bbox=bbox,
        datetime_range="2024-06-01/2024-06-30",
        product_type="rtc",
        format="geojson"
    )
    data = json.loads(res_str)
    assert data["type"] == "FeatureCollection"
    assert len(data["features"]) >= 1
    assert data["features"][0]["geometry"]["type"] == "Polygon"


def test_search_opera_products_no_simulated_granule(monkeypatch):
    import eo_mcp.providers.opera as opera
    monkeypatch.setattr(opera, "NASA_CMR_STAC_URL", "http://127.0.0.1:9/stac")
    products = opera.search_opera_products(
        product_type="dswx",
        bbox=[-0.42, 39.42, -0.32, 39.50],
        datetime_range="2024-06-01/2024-06-30",
        limit=2,
        timeout_sec=2.0,
    )
    assert products == []


def test_rfc3339_range_expands_bare_dates():
    from eo_mcp.providers.opera import _rfc3339_range
    assert _rfc3339_range("2024-06-01/2024-06-30") == "2024-06-01T00:00:00Z/2024-06-30T23:59:59Z"


def test_cloud_filter_applied_before_limit(monkeypatch):
    """Cloudy items in the first page must not starve the result set."""
    from eo_mcp.providers import opera
    feats = [{"id": f"cloudy{i}", "properties": {"eo:cloud_cover": 90}} for i in range(5)]
    feats += [{"id": f"clear{i}", "properties": {"eo:cloud_cover": 5}} for i in range(5)]
    sent = {}

    class R:
        status_code = 200
        def json(self):
            return {"features": feats[: sent["limit"]]}

    class C:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def post(self, url, json=None, headers=None):
            sent["limit"] = json["limit"]
            return R()

    monkeypatch.setattr(opera.httpx, "Client", C)
    items = opera.search_opera_products(product_type="dswx", bbox=[0, 0, 1, 1], datetime_range="2024-06-01/2024-06-30",
                                        max_cloud_cover=20, limit=3)
    assert sent["limit"] > 3
    assert [i.id for i in items] == ["clear0", "clear1", "clear2"]
