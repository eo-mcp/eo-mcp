"""Unit and security tests for the local EO Spatial Workbench HTTP bridge."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import pytest

from eo_mcp.workbench_server import create_workbench_server, normalize_origin

TEST_TOKEN = "test-bridge-token-123456"


def _http_req(
    base_url: str,
    path: str,
    method: str = "GET",
    body: Optional[Dict[str, Any]] = None,
    token: Optional[str] = TEST_TOKEN,
    headers: Optional[Dict[str, str]] = None,
) -> Tuple[int, Dict[str, str], str]:
    hdrs: Dict[str, str] = {}
    if token is not None:
        hdrs["Authorization"] = f"Bearer {token}"
    data: Optional[bytes] = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(base_url + path, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as err:
        return err.code, {k.lower(): v for k, v in err.headers.items()}, err.read().decode("utf-8", errors="replace")


@pytest.fixture()
def bridge_env(tmp_path: Path):
    sample_png = tmp_path / "sample.png"
    sample_png.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    server = create_workbench_server(
        host="127.0.0.1",
        port=0,
        output_dir=str(tmp_path),
        token=TEST_TOKEN,
        allow_origins=["https://example.org"],
    )
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", port, tmp_path
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_normalize_origin_rejects_wildcards():
    assert normalize_origin("https://example.org/") == "https://example.org"
    with pytest.raises(ValueError):
        normalize_origin("*")
    with pytest.raises(ValueError):
        normalize_origin("https://example.org/path")


def test_health_public_vs_authenticated(bridge_env):
    base_url, _port, _tmp = bridge_env
    code, hdrs, raw = _http_req(base_url, "/api/health", token=None)
    assert code == 200
    assert hdrs.get("x-content-type-options") == "nosniff"
    data = json.loads(raw)
    assert data["status"] == "ok"
    assert data["auth_required"] is True
    assert "layers" not in data

    code2, _h2, raw2 = _http_req(base_url, "/api/health", token=TEST_TOKEN)
    assert code2 == 200
    data2 = json.loads(raw2)
    assert "layers" in data2
    assert "output_dir" in data2


def test_security_guards_token_origin_host_content_type(bridge_env):
    base_url, _port, _tmp = bridge_env

    # Missing or wrong Bearer token -> 401
    assert _http_req(base_url, "/api/tools", token=None)[0] == 401
    assert _http_req(base_url, "/api/tools", token="wrong-token-value-000")[0] == 401

    # Disallowed Origin -> 403
    code, _h, _r = _http_req(base_url, "/api/health", token=None, headers={"Origin": "https://evil.example"})
    assert code == 403

    # Allowed Origin gets CORS + PNA headers
    code_ok, hdrs_ok, _r_ok = _http_req(
        base_url,
        "/api/health",
        token=None,
        headers={"Origin": "https://eo-mcp.github.io"},
    )
    assert code_ok == 200
    assert hdrs_ok.get("access-control-allow-origin") == "https://eo-mcp.github.io"
    assert hdrs_ok.get("access-control-allow-private-network") == "true"

    # Extra allowed origin works
    code_ex, hdrs_ex, _r_ex = _http_req(
        base_url,
        "/api/health",
        token=None,
        headers={"Origin": "https://example.org"},
    )
    assert code_ex == 200
    assert hdrs_ex.get("access-control-allow-origin") == "https://example.org"

    # Disallowed Host (DNS rebinding guard) -> 403
    code_host, _hh, _rh = _http_req(base_url, "/api/health", token=None, headers={"Host": "attacker.test:8765"})
    assert code_host == 403

    # POST without application/json -> 415
    req = urllib.request.Request(
        base_url + "/api/route",
        data=b"hello",
        headers={"Authorization": f"Bearer {TEST_TOKEN}", "Content-Type": "text/plain"},
        method="POST",
    )
    with pytest.raises(urllib.error.HTTPError) as exc_info:
        urllib.request.urlopen(req, timeout=10)
    assert exc_info.value.code == 415


def test_tools_route_and_invoke_pure_python(bridge_env):
    base_url, _port, _tmp = bridge_env

    code, _h, raw = _http_req(base_url, "/api/tools")
    assert code == 200
    tools_resp = json.loads(raw)
    assert tools_resp["tool_count"] >= 50
    tool_names = {t["name"] for t in tools_resp["tools"]}
    assert "discover_eo_tools" in tool_names
    assert "query_spectral_indices" in tool_names
    assert "gee_init" in tool_names

    # Route wildfire prompt
    code_r, _hr, raw_r = _http_req(
        base_url,
        "/api/route",
        method="POST",
        body={"q": "wildfire burn severity dnbr", "top_k": 5},
    )
    assert code_r == 200
    routed = json.loads(raw_r)
    routed_names = [t["name"] for t in routed["tools"]]
    assert len(routed_names) == 5
    assert any("wildfire" in n or "burn" in n for n in routed_names)

    # Route Earth Engine prompt
    code_g, _hg, raw_g = _http_req(
        base_url,
        "/api/route",
        method="POST",
        body={"q": "google earth engine composite", "top_k": 5},
    )
    assert code_g == 200
    assert any(t["name"].startswith("gee_") for t in json.loads(raw_g)["tools"])

    # Invoke pure-Python tools
    for tool_name, args in [
        ("discover_eo_tools", {"category": "hazards"}),
        ("query_spectral_indices", {"domain": "water"}),
        ("list_pipeline_recipes", {}),
    ]:
        ci, _hi, ri = _http_req(
            base_url,
            "/api/invoke",
            method="POST",
            body={"tool": tool_name, "args": args},
        )
        assert ci == 200
        payload = json.loads(ri)
        assert payload["ok"] is True
        assert payload["tool"] == tool_name
        assert isinstance(payload["elapsed_ms"], (int, float))


def test_layers_lifecycle_and_artifact_traversal(bridge_env):
    base_url, _port, _tmp = bridge_env
    fc = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [-0.37, 39.47]},
                "properties": {"name": "Valencia"},
            }
        ],
    }
    cu, _hu, ru = _http_req(
        base_url,
        "/api/layers/upload",
        method="POST",
        body={"name": "valencia_aoi", "geojson": fc},
    )
    assert cu == 200
    uploaded = json.loads(ru)
    assert uploaded["layer_handle"] == "@valencia_aoi"

    cl, _hl, rl = _http_req(base_url, "/api/layers")
    assert cl == 200
    assert len(json.loads(rl)["layers"]) == 1

    cg, _hg, rg = _http_req(base_url, "/api/layers/@valencia_aoi")
    assert cg == 200
    assert json.loads(rg)["meta"]["feature_count"] == 1

    cd, _hd, rd = _http_req(base_url, "/api/layers/@valencia_aoi", method="DELETE")
    assert cd == 200
    assert json.loads(rd)["removed"] == "@valencia_aoi"

    # Artifacts list & path traversal rejection
    ca, _ha, ra = _http_req(base_url, "/api/artifacts")
    assert ca == 200
    assert any(a["name"] == "sample.png" for a in json.loads(ra)["artifacts"])

    assert _http_req(base_url, "/api/artifacts/sample.png")[0] == 200
    assert _http_req(base_url, "/api/artifacts/..%2Fpyproject.toml")[0] == 403


def test_raster_overlay_handle_and_stack(tmp_path: Path):
    """Date-stamped single overlays and multi-frame raster stacks encode inline PNGs cleanly."""
    from eo_mcp.workbench_server import _extract_inline_raster_overlay, _extract_inline_raster_stack

    png_bytes = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x06\x00\x00\x00\x1f\x15c4\x00\x00\x00\rIDATx\x9cc`\xf8\xff\xff?"
        b"\x00\x05\xfe\x02\xfe\xa7V\xbd\xf0\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    p1 = tmp_path / "mndwi_2024_06.png"
    p2 = tmp_path / "mndwi_2024_07.png"
    p1.write_bytes(png_bytes)
    p2.write_bytes(png_bytes)

    single = _extract_inline_raster_overlay(
        {
            "index": "MNDWI",
            "scene_date": "2024-06-15T15:00:00Z",
            "bbox": [-74.55, -8.72, -74.35, -8.52],
            "visual_artifacts": {"preview_png": str(p1)},
        },
        tmp_path,
        {},
    )
    assert single is not None
    assert single["handle"] == "mndwi_2024_06_15"
    assert single["data_url"].startswith("data:image/png;base64,")

    stack = _extract_inline_raster_stack(
        {
            "bbox": [-74.55, -8.72, -74.35, -8.52],
            "frames": [
                {"handle": "mndwi_2024_06", "month": "2024-06", "scene_id": "S2A_1", "scene_date": "2024-06-15", "cloud_cover": 2.1, "preview_png": str(p1), "statistics": {"water_pct": 18.4}},
                {"handle": "mndwi_2024_07", "month": "2024-07", "scene_id": "S2B_2", "scene_date": "2024-07-10", "cloud_cover": 0.4, "preview_png": str(p2), "statistics": {"water_pct": 16.9}},
            ],
        },
        tmp_path,
        {},
    )
    assert stack is not None and len(stack) == 2
    assert stack[0]["handle"] == "mndwi_2024_06"
    assert stack[1]["month"] == "2024-07"
    assert stack[1]["statistics"]["water_pct"] == 16.9
    assert all(fr["data_url"].startswith("data:image/png;base64,") for fr in stack)
