"""Zero-dependency local HTTP bridge connecting workbench.html to all eo-mcp tools.

Security defaults modeled on the hardened Humboldt GeoAI workbench bridge:
- Exact-match Origin allowlist (https://eo-mcp.github.io plus loopback origins and --allow-origin extras)
- Host header validation to prevent DNS rebinding
- Per-run Bearer token required on all /api/* routes except public GET /api/health
- Application/json Content-Type enforcement on POST routes
- Strict path traversal protection on /api/artifacts/* and static UI serving
- Pure stdlib startup (lazy-imports eo_mcp.server to avoid unsigned C-extension crashes on Windows SAC)
"""

from __future__ import annotations

import base64
import hmac
import ipaddress
import json
import logging
import math
import mimetypes
import os
import re
import secrets
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, Iterable, List, Optional, Tuple, cast

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
TOKEN_ENV = "EO_MCP_BRIDGE_TOKEN"
_MIN_TOKEN_LEN = 16
_MAX_BODY_BYTES = 10_485_760
_MAX_RASTER_INLINE_BYTES = 4_194_304
_MAX_STACK_INLINE_BYTES = 16_777_216
_DEFAULT_ROUTE_K = 12
_MIN_PORT = 0
_MAX_PORT = 65_535

_HTTP_OK = 200
_HTTP_NO_CONTENT = 204
_HTTP_BAD_REQUEST = 400
_HTTP_UNAUTHORIZED = 401
_HTTP_FORBIDDEN = 403
_HTTP_NOT_FOUND = 404
_HTTP_TOO_LARGE = 413
_HTTP_UNSUPPORTED_MEDIA_TYPE = 415
_HTTP_INTERNAL_ERROR = 500

_PUBLIC_ORIGINS = ("https://eo-mcp.github.io",)
_ORIGIN_RE = re.compile(
    r"^https?://[A-Za-z0-9.\-]+(?::\d{1,5})?$|^https?://\[[0-9A-Fa-f:]+\](?::\d{1,5})?$"
)
_LOOPBACK_NAMES = ("127.0.0.1", "localhost", "[::1]")
_ALLOWED_METHODS = "GET, POST, DELETE, OPTIONS"
_ALLOWED_HEADERS = "Authorization, Content-Type, Accept"
_PUBLIC_API_PATHS = frozenset({"/api/health"})
_LAYER_PREFIX = "/api/layers/"
_ARTIFACT_PREFIX = "/api/artifacts/"
_STATIC_HTML_ALLOWLIST = frozenset(
    {
        "index.html",
        "workbench.html",
        "docs.html",
        "methodology.html",
        "contact.html",
        "privacy.html",
        "terms.html",
    }
)
_SAFE_ARTIFACT_EXTS = frozenset({".png", ".jpg", ".jpeg", ".geojson", ".json", ".csv", ".html", ".svg"})


def generate_token() -> str:
    """Return a fresh random bearer token for one bridge run."""
    return secrets.token_urlsafe(32)


def normalize_origin(origin: str) -> str:
    """Validate an exact browser origin (scheme, host, optional port); refuse wildcards/paths."""
    cleaned = str(origin).strip().rstrip("/")
    if not _ORIGIN_RE.match(cleaned):
        raise ValueError(
            f"Invalid origin {origin!r}: use an exact origin such as https://example.org "
            "or http://localhost:8000 (no wildcard, path, or null)."
        )
    return cleaned


def build_allowed_origins(port: int, extra: Iterable[str] = ()) -> FrozenSet[str]:
    """Exact-match CORS origin allowlist."""
    origins = set(_PUBLIC_ORIGINS)
    origins.update(f"http://{name}:{port}" for name in _LOOPBACK_NAMES)
    origins.update(normalize_origin(item) for item in extra)
    return frozenset(origins)


def build_allowed_hosts(bound_host: str, port: int) -> FrozenSet[str]:
    """Accepted Host header values (defeats DNS rebinding)."""
    hosts = {f"{name}:{port}" for name in _LOOPBACK_NAMES}
    bound = str(bound_host).strip().lower()
    if bound and bound not in ("0.0.0.0", "::"):
        if ":" in bound and not bound.startswith("["):
            hosts.add(f"[{bound}]:{port}")
        else:
            hosts.add(f"{bound}:{port}")
    return frozenset(hosts)


def _resolve_token(token: Optional[str]) -> str:
    chosen = token if token is not None else (os.environ.get(TOKEN_ENV, "").strip() or generate_token())
    if len(chosen) < _MIN_TOKEN_LEN:
        raise ValueError(f"Bridge token must be at least {_MIN_TOKEN_LEN} characters.")
    return chosen


def _bearer_token(header_value: Optional[str]) -> str:
    parts = (header_value or "").split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    return ""


def _is_json_content_type(header_value: Optional[str]) -> bool:
    return (header_value or "").split(";", 1)[0].strip().lower() == "application/json"


def _normalize_handle(raw: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9_-]", "_", str(raw or "").strip().lstrip("@"))
    return "@" + (clean or "layer")


def _extract_coords(geom: Any, out: List[Tuple[float, float]]) -> None:
    if not isinstance(geom, dict):
        return
    gtype = geom.get("type")
    if gtype == "GeometryCollection":
        for child in geom.get("geometries") or []:
            _extract_coords(child, out)
        return
    coords = geom.get("coordinates")
    if coords is None:
        return

    def _walk(node: Any) -> None:
        if isinstance(node, (list, tuple)) and node:
            if isinstance(node[0], (int, float)) and len(node) >= 2 and isinstance(node[1], (int, float)):
                lon, lat = float(node[0]), float(node[1])
                if math.isfinite(lon) and math.isfinite(lat):
                    out.append((lon, lat))
            else:
                for child in node:
                    _walk(child)

    _walk(coords)


def _compute_geojson_meta(geojson: Dict[str, Any]) -> Tuple[int, List[str], Optional[List[float]]]:
    gtype = geojson.get("type")
    features: List[Dict[str, Any]] = []
    if gtype == "FeatureCollection":
        features = [f for f in (geojson.get("features") or []) if isinstance(f, dict)]
    elif gtype == "Feature":
        features = [geojson]
    elif gtype and "coordinates" in geojson:
        features = [{"type": "Feature", "geometry": geojson, "properties": {}}]

    geom_types: List[str] = []
    seen_types = set()
    pts: List[Tuple[float, float]] = []
    for feat in features:
        geom = feat.get("geometry")
        if isinstance(geom, dict):
            gt = geom.get("type")
            if gt and gt not in seen_types:
                seen_types.add(gt)
                geom_types.append(str(gt))
            _extract_coords(geom, pts)

    bbox: Optional[List[float]] = None
    if pts:
        lons = [p[0] for p in pts]
        lats = [p[1] for p in pts]
        bbox = [round(min(lons), 6), round(min(lats), 6), round(max(lons), 6), round(max(lats), 6)]
    return len(features), geom_types, bbox


def is_geojson_payload(obj: Any) -> bool:
    """Return True when obj looks like a GeoJSON FeatureCollection, Feature, or Geometry."""
    if not isinstance(obj, dict):
        return False
    gtype = obj.get("type")
    if gtype == "FeatureCollection" and isinstance(obj.get("features"), list):
        return True
    if gtype == "Feature" and isinstance(obj.get("geometry"), dict):
        return True
    if gtype in {
        "Point",
        "MultiPoint",
        "LineString",
        "MultiLineString",
        "Polygon",
        "MultiPolygon",
        "GeometryCollection",
    }:
        return True
    return False


class EOLayerStore:
    """Thread-safe in-memory store for GeoJSON layers addressed by @handle."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._layers: Dict[str, Dict[str, Any]] = {}
        self._seq = 0

    def save_layer(
        self,
        geojson: Dict[str, Any],
        name: Optional[str] = None,
        source_tool: str = "workbench",
    ) -> Dict[str, Any]:
        if not is_geojson_payload(geojson):
            raise ValueError("Payload is not a valid GeoJSON object.")
        if geojson.get("type") == "Feature":
            normalized = {"type": "FeatureCollection", "features": [geojson]}
        elif geojson.get("type") == "FeatureCollection":
            normalized = geojson
        else:
            normalized = {
                "type": "FeatureCollection",
                "features": [{"type": "Feature", "geometry": geojson, "properties": {}}],
            }

        feature_count, geom_types, bbox = _compute_geojson_meta(normalized)
        with self._lock:
            self._seq += 1
            handle = _normalize_handle(name or f"{source_tool}_{self._seq}")
            meta = {
                "layer_handle": handle,
                "name": handle.lstrip("@"),
                "source_tool": source_tool,
                "feature_count": feature_count,
                "geom_types": geom_types,
                "bbox": bbox,
                "updated_at": time.time(),
            }
            self._layers[handle] = {"meta": meta, "geojson": normalized}
            return dict(meta)

    def list_layers(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(item["meta"]) for item in self._layers.values()]

    def get_layer(self, key: str) -> Dict[str, Any]:
        handle = _normalize_handle(key)
        with self._lock:
            entry = self._layers.get(handle)
            if entry is None:
                raise KeyError(f"Unknown layer '{handle}'.")
            return {"meta": dict(entry["meta"]), "geojson": entry["geojson"]}

    def remove_layer(self, key: str) -> str:
        handle = _normalize_handle(key)
        with self._lock:
            if handle not in self._layers:
                raise KeyError(f"Unknown layer '{handle}'.")
            del self._layers[handle]
            return handle

    def clear(self) -> int:
        with self._lock:
            count = len(self._layers)
            self._layers.clear()
            return count


def _read_version() -> str:
    try:
        from eo_mcp import __version__

        return str(__version__)
    except Exception:
        return "0.1.0"


def _find_default_ui_root() -> Optional[Path]:
    candidates = [
        Path(__file__).resolve().parent.parent.parent,
        Path.cwd(),
    ]
    for cand in candidates:
        if (cand / "workbench.html").is_file():
            return cand.resolve()
    return None


class LazyToolBackend:
    """Lazy wrapper around eo_mcp.server.mcp to keep bridge startup fast and SAC-safe."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._loaded = False
        self._tools: Dict[str, Any] = {}
        self._categories: Dict[str, Dict[str, Any]] = {}
        self._catalog_list: List[Dict[str, Any]] = []

    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        with self._lock:
            if self._loaded:
                return
            from eo_mcp.registry import TOOL_CATEGORIES
            from eo_mcp.server import mcp

            self._categories = TOOL_CATEGORIES
            self._tools = dict(mcp._tool_manager._tools)

            tool_to_cats: Dict[str, List[str]] = {}
            for cat_key, cat_data in TOOL_CATEGORIES.items():
                for tname in cat_data.get("tools", []):
                    tool_to_cats.setdefault(tname, []).append(cat_key)

            catalog: List[Dict[str, Any]] = []
            for name in sorted(self._tools.keys()):
                tobj = self._tools[name]
                cats = tool_to_cats.get(name, ["advanced"])
                params = getattr(tobj, "parameters", None) or {"type": "object", "properties": {}}
                desc = str(getattr(tobj, "description", "") or "").replace("\u2014", " - ").strip()
                catalog.append(
                    {
                        "name": name,
                        "category": cats[0],
                        "categories": cats,
                        "description": desc,
                        "parameters": params,
                    }
                )
            self._catalog_list = catalog
            self._loaded = True

    def tool_count(self) -> int:
        # Fast count without forcing full server import if catalog json exists
        ui_root = _find_default_ui_root()
        if not self._loaded and ui_root is not None:
            cat_file = ui_root / "assets" / "tools-catalog.json"
            if cat_file.is_file():
                try:
                    data = json.loads(cat_file.read_text(encoding="utf-8"))
                    return int(data.get("tool_count", 0))
                except (OSError, ValueError):
                    pass
        self._ensure_loaded()
        return len(self._tools)

    def list_tools(self) -> Dict[str, Any]:
        self._ensure_loaded()
        return {
            "version": _read_version(),
            "tool_count": len(self._catalog_list),
            "categories": self._categories,
            "tools": self._catalog_list,
        }

    def get_tool(self, name: str) -> Optional[Any]:
        self._ensure_loaded()
        return self._tools.get(name)

    def route_tools(self, query: str, top_k: int = _DEFAULT_ROUTE_K) -> List[Dict[str, Any]]:
        """Weighted keyword/BM25-style routing over all registered eo-mcp tools."""
        self._ensure_loaded()
        q_clean = str(query or "").lower().strip()
        k = max(1, min(int(top_k or _DEFAULT_ROUTE_K), len(self._catalog_list) or 1))
        if not q_clean:
            return self._catalog_list[:k]

        tokens = [tok for tok in re.split(r"[^a-z0-9_]+", q_clean) if len(tok) >= 2]
        if not tokens:
            return self._catalog_list[:k]

        scored: List[Tuple[float, Dict[str, Any]]] = []
        for entry in self._catalog_list:
            name_l = entry["name"].lower()
            name_parts = set(name_l.split("_"))
            cats_text = " ".join(entry["categories"]).lower()
            cat_desc = " ".join(
                str(self._categories.get(c, {}).get("description", "")) for c in entry["categories"]
            ).lower()
            desc_l = entry["description"].lower()
            param_keys = " ".join((entry["parameters"].get("properties") or {}).keys()).lower()

            score = 0.0
            if q_clean in name_l:
                score += 10.0
            for tok in tokens:
                if tok in name_parts:
                    score += 5.0
                elif tok in name_l:
                    score += 3.0
                if tok in cats_text:
                    score += 2.5
                if tok in param_keys:
                    score += 1.5
                if tok in desc_l:
                    score += 1.2 + min(1.5, desc_l.count(tok) * 0.25)
                if tok in cat_desc:
                    score += 0.6
            if score > 0:
                scored.append((score, entry))

        scored.sort(key=lambda pair: (-pair[0], pair[1]["name"]))
        if not scored:
            return self._catalog_list[:k]
        return [item for _score, item in scored[:k]]


def _resolve_layer_args(args: Dict[str, Any], store: EOLayerStore) -> Dict[str, Any]:
    """Expand @layer handles into bbox lists or GeoJSON dicts when referenced in tool args."""
    resolved = dict(args)
    for key, val in list(resolved.items()):
        if isinstance(val, str) and val.strip().startswith("@"):
            try:
                entry = store.get_layer(val.strip())
            except KeyError:
                continue
            key_l = key.lower()
            if "bbox" in key_l and entry["meta"].get("bbox"):
                resolved[key] = entry["meta"]["bbox"]
            elif "geojson" in key_l or "feature" in key_l or "layer" in key_l:
                resolved[key] = entry["geojson"]
            elif "location" in key_l and entry["meta"].get("bbox"):
                b = entry["meta"]["bbox"]
                resolved[key] = f"{b[0]}, {b[1]}, {b[2]}, {b[3]}"
    return resolved


def _extract_bounds_for_leaflet(obj: Any) -> Optional[List[List[float]]]:
    """Convert [min_lon, min_lat, max_lon, max_lat] to Leaflet [[min_lat, min_lon], [max_lat, max_lon]]."""
    if not isinstance(obj, dict):
        return None
    for key in ("bbox", "bounds", "aoi_bbox"):
        val = obj.get(key)
        if isinstance(val, (list, tuple)) and len(val) == 4 and all(isinstance(n, (int, float)) for n in val):
            min_lon, min_lat, max_lon, max_lat = [float(n) for n in val]
            if -180 <= min_lon <= 180 and -180 <= max_lon <= 180 and -90 <= min_lat <= 90 and -90 <= max_lat <= 90:
                return [[min_lat, min_lon], [max_lat, max_lon]]
    nested_aoi = obj.get("aoi")
    if isinstance(nested_aoi, dict):
        return _extract_bounds_for_leaflet(nested_aoi)
    return None


def _extract_inline_raster_overlay(
    decoded: Any, output_dir: Path, fallback_args: Dict[str, Any]
) -> Optional[Dict[str, Any]]:
    """If a tool result points to a deterministic PNG inside output_dir, return an inline base64 overlay."""
    if not isinstance(decoded, dict):
        return None
    png_candidate: Optional[str] = None
    for container_key in ("visual_artifacts", "artifacts", "outputs"):
        sub = decoded.get(container_key)
        if isinstance(sub, dict):
            for pkey in ("png_path", "png", "preview_png", "image_path"):
                if isinstance(sub.get(pkey), str) and sub[pkey].lower().endswith(".png"):
                    png_candidate = sub[pkey]
                    break
        if png_candidate:
            break
    if not png_candidate:
        for pkey in ("png_path", "preview_png"):
            if isinstance(decoded.get(pkey), str) and decoded[pkey].lower().endswith(".png"):
                png_candidate = decoded[pkey]
                break
    if not png_candidate:
        return None

    try:
        resolved_out = output_dir.resolve()
        candidate_path = Path(png_candidate)
        if not candidate_path.is_absolute():
            candidate_path = (resolved_out / candidate_path).resolve()
        else:
            candidate_path = candidate_path.resolve()
        if not candidate_path.is_relative_to(resolved_out) or not candidate_path.is_file():
            return None
        if candidate_path.stat().st_size > _MAX_RASTER_INLINE_BYTES:
            return None
        bounds = _extract_bounds_for_leaflet(decoded) or _extract_bounds_for_leaflet(fallback_args)
        if not bounds:
            return None
        encoded = base64.b64encode(candidate_path.read_bytes()).decode("ascii")
        idx_name = str(decoded.get("index") or "").strip().lower()
        s_date = str(decoded.get("scene_date") or "").strip()[:10].replace("-", "_")
        handle: Optional[str] = None
        if idx_name and s_date:
            handle = re.sub(r"[^A-Za-z0-9_-]", "_", f"{idx_name}_{s_date}")
        elif decoded.get("handle"):
            handle = re.sub(r"[^A-Za-z0-9_-]", "_", str(decoded.get("handle")))
        out: Dict[str, Any] = {
            "filename": candidate_path.name,
            "bounds": bounds,
            "data_url": f"data:image/png;base64,{encoded}",
        }
        if handle:
            out["handle"] = handle
        return out
    except (OSError, ValueError):
        return None


def _extract_inline_raster_stack(
    decoded: Any, output_dir: Path, fallback_args: Dict[str, Any]
) -> Optional[List[Dict[str, Any]]]:
    """Encode chronological multi-frame tool results (frames[]) as inline base64 PNG overlays."""
    if not isinstance(decoded, dict):
        return None
    raw_frames = decoded.get("frames")
    if not isinstance(raw_frames, list) or not raw_frames:
        return None

    resolved_out = output_dir.resolve()
    stack: List[Dict[str, Any]] = []
    total_bytes = 0
    for item in raw_frames:
        if not isinstance(item, dict):
            continue
        png_cand = item.get("preview_png") or item.get("preview_path") or item.get("png_path")
        if not isinstance(png_cand, str) or not png_cand.lower().endswith(".png"):
            continue
        try:
            cp = Path(png_cand)
            cp = (resolved_out / cp).resolve() if not cp.is_absolute() else cp.resolve()
            if not cp.is_relative_to(resolved_out) or not cp.is_file():
                continue
            fsize = cp.stat().st_size
            if fsize > _MAX_RASTER_INLINE_BYTES or (total_bytes + fsize) > _MAX_STACK_INLINE_BYTES:
                continue
            bounds = (
                _extract_bounds_for_leaflet(item)
                or _extract_bounds_for_leaflet(decoded)
                or _extract_bounds_for_leaflet(fallback_args)
            )
            if not bounds:
                continue
            total_bytes += fsize
            encoded = base64.b64encode(cp.read_bytes()).decode("ascii")
            raw_handle = item.get("handle") or f"frame_{item.get('month') or len(stack) + 1}"
            stack.append(
                {
                    "handle": re.sub(r"[^A-Za-z0-9_-]", "_", str(raw_handle)),
                    "month": item.get("month"),
                    "label": item.get("label") or raw_handle,
                    "scene_id": item.get("scene_id"),
                    "scene_date": item.get("scene_date"),
                    "cloud_cover": item.get("cloud_cover"),
                    "statistics": item.get("statistics") or {},
                    "filename": cp.name,
                    "bounds": bounds,
                    "data_url": f"data:image/png;base64,{encoded}",
                }
            )
        except (OSError, ValueError):
            continue
    return stack or None


def _decode_tool_output(raw_output: Any) -> Tuple[Any, str, Optional[Dict[str, Any]]]:
    """Decode tool output to JSON when valid and detect embedded GeoJSON."""
    if isinstance(raw_output, (dict, list)):
        raw_text = json.dumps(raw_output, ensure_ascii=False, default=str)
        parsed = raw_output
    elif raw_output is None:
        raw_text = ""
        parsed = None
    else:
        raw_text = str(raw_output)
        stripped = raw_text.strip()
        if stripped.startswith("{") or stripped.startswith("["):
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                parsed = raw_text
        else:
            parsed = raw_text

    geojson: Optional[Dict[str, Any]] = None
    if is_geojson_payload(parsed):
        geojson = parsed
    elif isinstance(parsed, dict):
        for gkey in ("geojson", "features_geojson", "geometry"):
            if is_geojson_payload(parsed.get(gkey)):
                geojson = parsed[gkey]
                break
    return parsed, raw_text, geojson


def _list_safe_artifacts(output_dir: Path) -> List[Dict[str, Any]]:
    resolved = output_dir.resolve()
    if not resolved.exists():
        return []
    items: List[Dict[str, Any]] = []
    for child in sorted(resolved.iterdir(), key=lambda p: p.name.lower()):
        if not child.is_file():
            continue
        if child.suffix.lower() not in _SAFE_ARTIFACT_EXTS:
            continue
        try:
            st = child.stat()
            items.append(
                {
                    "name": child.name,
                    "ext": child.suffix.lower(),
                    "size_bytes": st.st_size,
                    "mtime": st.st_mtime,
                }
            )
        except OSError:
            continue
    return items


class EOWorkbenchHTTPServer(ThreadingHTTPServer):
    """Typed ThreadingHTTPServer carrying EO workbench runtime state."""

    wb_backend: LazyToolBackend
    wb_store: EOLayerStore
    wb_output_dir: Path
    wb_ui_root: Optional[Path]
    wb_token: str
    wb_allowed_origins: FrozenSet[str]
    wb_allowed_hosts: FrozenSet[str]
    wb_wildcard_bind: bool


class EOWorkbenchRequestHandler(BaseHTTPRequestHandler):
    """HTTP JSON handler for local eo-mcp tool execution and deterministic UI serving."""

    server: EOWorkbenchHTTPServer
    server_version = "EOMCPWorkbench/0.1.0"
    cors_origin: Optional[str] = None

    def log_message(self, fmt: str, *args: Any) -> None:
        logging.debug("eo-mcp-workbench %s - %s", self.address_string(), fmt % args)

    def _send_security_headers(self) -> None:
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Vary", "Origin")
        if self.cors_origin:
            self.send_header("Access-Control-Allow-Origin", self.cors_origin)
            self.send_header("Access-Control-Allow-Methods", _ALLOWED_METHODS)
            self.send_header("Access-Control-Allow-Headers", _ALLOWED_HEADERS)
            self.send_header("Access-Control-Allow-Private-Network", "true")

    def _write_json(
        self,
        status: int,
        body: Dict[str, Any],
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> None:
        encoded = json.dumps(body, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self._send_security_headers()
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def _write_empty(self, status: int) -> None:
        self.send_response(status)
        self._send_security_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _write_file(self, path: Path) -> None:
        data = path.read_bytes()
        ctype, _ = mimetypes.guess_type(str(path))
        if not ctype:
            ctype = "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype = f"{ctype}; charset=utf-8"
        self.send_response(_HTTP_OK)
        self._send_security_headers()
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _is_ip_literal_host_on_wildcard_bind(self, host: str) -> bool:
        if not getattr(self.server, "wb_wildcard_bind", False):
            return False
        name, _, port = host.rpartition(":")
        server_port = int(cast(Tuple[Any, ...], self.server.server_address)[1])
        if not name or port != str(server_port):
            return False
        try:
            ipaddress.ip_address(name.strip("[]"))
        except ValueError:
            return False
        return True

    def _guard_origin_and_host(self) -> bool:
        self.cors_origin = None
        host = (self.headers.get("Host") or "").strip().lower()
        if host not in self.server.wb_allowed_hosts and not self._is_ip_literal_host_on_wildcard_bind(host):
            self._write_json(_HTTP_FORBIDDEN, {"error": "Host header is not allowed for this bridge."})
            return False
        origin = self.headers.get("Origin")
        if origin is None:
            return True
        cleaned = origin.strip()
        if cleaned not in self.server.wb_allowed_origins:
            self._write_json(
                _HTTP_FORBIDDEN,
                {
                    "error": (
                        "Origin is not allowed. Restart `eo-mcp serve` with "
                        "--allow-origin to trust another origin."
                    )
                },
            )
            return False
        self.cors_origin = cleaned
        return True

    def _has_valid_token(self) -> bool:
        supplied = _bearer_token(self.headers.get("Authorization"))
        expected = self.server.wb_token
        return bool(supplied) and hmac.compare_digest(
            supplied.encode("utf-8"), expected.encode("utf-8")
        )

    def _reject_unauthorized(self) -> None:
        self._write_json(
            _HTTP_UNAUTHORIZED,
            {
                "error": (
                    "Missing or invalid bridge token. Send 'Authorization: Bearer <token>' "
                    "(printed by `eo-mcp serve`)."
                )
            },
            extra_headers={"WWW-Authenticate": "Bearer"},
        )

    def _read_json_body(self) -> Tuple[Optional[Dict[str, Any]], Optional[Tuple[int, str]]]:
        raw_len = self.headers.get("Content-Length") or "0"
        try:
            content_len = int(raw_len)
        except ValueError:
            return None, (_HTTP_BAD_REQUEST, "Invalid Content-Length header.")
        if content_len < 0:
            return None, (_HTTP_BAD_REQUEST, "Negative Content-Length header.")
        if content_len > _MAX_BODY_BYTES:
            return None, (_HTTP_TOO_LARGE, "Request payload exceeds 10 MB limit.")
        if not content_len:
            return {}, None
        raw_bytes = self.rfile.read(content_len)
        try:
            parsed = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return None, (_HTTP_BAD_REQUEST, f"Invalid JSON request body: {exc}")
        if not isinstance(parsed, dict):
            return None, (_HTTP_BAD_REQUEST, "Request body must be a JSON object.")
        return parsed, None

    def _serve_static(self, route: str) -> bool:
        ui_root = self.server.wb_ui_root
        if ui_root is None:
            return False
        rel = "workbench.html" if route == "/" else route.lstrip("/")
        if rel in _STATIC_HTML_ALLOWLIST:
            target = (ui_root / rel).resolve()
            if target.is_relative_to(ui_root) and target.is_file():
                self._write_file(target)
                return True
        if rel.startswith("assets/"):
            target = (ui_root / rel).resolve()
            assets_root = (ui_root / "assets").resolve()
            if target.is_relative_to(assets_root) and target.is_file():
                self._write_file(target)
                return True
        return False

    def _handle_get_api(self, route: str, raw_path: str, authenticated: bool) -> None:
        if route == "/api/health":
            body: Dict[str, Any] = {
                "status": "ok",
                "server": "eo-mcp-workbench",
                "version": _read_version(),
                "tool_count": self.server.wb_backend.tool_count(),
                "auth_required": True,
            }
            if authenticated:
                body["layers"] = self.server.wb_store.list_layers()
                body["output_dir"] = str(self.server.wb_output_dir)
            self._write_json(_HTTP_OK, body)
            return

        if route == "/api/tools":
            self._write_json(_HTTP_OK, self.server.wb_backend.list_tools())
            return

        if route == "/api/route":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(raw_path).query)
            query = (qs.get("q") or qs.get("query") or [""])[0]
            raw_k = (qs.get("top_k") or [str(_DEFAULT_ROUTE_K)])[0]
            try:
                top_k = max(1, int(raw_k))
            except ValueError:
                top_k = _DEFAULT_ROUTE_K
            selected = self.server.wb_backend.route_tools(query, top_k=top_k)
            self._write_json(_HTTP_OK, {"query": query, "top_k": top_k, "tools": selected})
            return

        if route == "/api/layers":
            self._write_json(_HTTP_OK, {"layers": self.server.wb_store.list_layers()})
            return

        if route.startswith(_LAYER_PREFIX):
            key = urllib.parse.unquote(route[len(_LAYER_PREFIX) :]).strip()
            try:
                self._write_json(_HTTP_OK, self.server.wb_store.get_layer(key))
            except KeyError as exc:
                self._write_json(_HTTP_NOT_FOUND, {"error": str(exc)})
            return

        if route == "/api/artifacts":
            self._write_json(
                _HTTP_OK,
                {
                    "output_dir": str(self.server.wb_output_dir),
                    "artifacts": _list_safe_artifacts(self.server.wb_output_dir),
                },
            )
            return

        if route.startswith(_ARTIFACT_PREFIX):
            raw_name = urllib.parse.unquote(route[len(_ARTIFACT_PREFIX) :])
            if ".." in raw_name or "/" in raw_name or "\\" in raw_name or not raw_name:
                self._write_json(_HTTP_FORBIDDEN, {"error": "Invalid artifact path."})
                return
            out_root = self.server.wb_output_dir.resolve()
            target = (out_root / raw_name).resolve()
            if not target.is_relative_to(out_root) or not target.is_file():
                self._write_json(_HTTP_NOT_FOUND, {"error": f"Artifact not found: {raw_name}"})
                return
            if target.suffix.lower() not in _SAFE_ARTIFACT_EXTS:
                self._write_json(_HTTP_FORBIDDEN, {"error": "Artifact file type is not permitted."})
                return
            self._write_file(target)
            return

        self._write_json(_HTTP_NOT_FOUND, {"error": f"Unknown endpoint: {route}"})

    def _handle_post_invoke(self, payload: Dict[str, Any]) -> None:
        tool_name = str(payload.get("tool") or "").strip()
        if not tool_name:
            self._write_json(_HTTP_BAD_REQUEST, {"error": "Missing required 'tool' field."})
            return
        tool_obj = self.server.wb_backend.get_tool(tool_name)
        if tool_obj is None:
            self._write_json(_HTTP_NOT_FOUND, {"error": f"Unknown tool: {tool_name}"})
            return
        args = payload.get("args")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            self._write_json(_HTTP_BAD_REQUEST, {"error": "'args' must be a JSON object."})
            return

        resolved_args = _resolve_layer_args(args, self.server.wb_store)
        fn = getattr(tool_obj, "fn", None)
        if not callable(fn):
            self._write_json(_HTTP_INTERNAL_ERROR, {"error": f"Tool '{tool_name}' is not callable."})
            return

        t0 = time.perf_counter()
        try:
            raw_output = fn(**resolved_args)
        except TypeError as exc:
            self._write_json(
                _HTTP_BAD_REQUEST,
                {"ok": False, "tool": tool_name, "error": f"Invalid arguments: {exc}"},
            )
            return
        except Exception as exc:
            elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
            self._write_json(
                _HTTP_OK,
                {
                    "ok": False,
                    "tool": tool_name,
                    "error": str(exc),
                    "elapsed_ms": elapsed_ms,
                    "layers": self.server.wb_store.list_layers(),
                },
            )
            return

        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        decoded, raw_text, geojson = _decode_tool_output(raw_output)
        is_error = isinstance(decoded, dict) and bool(decoded.get("error"))

        layer_handle: Optional[str] = None
        if geojson is not None:
            try:
                save_as = str(payload.get("save_as") or "").strip() or None
                meta = self.server.wb_store.save_layer(
                    geojson, name=save_as, source_tool=tool_name
                )
                layer_handle = meta["layer_handle"]
            except ValueError:
                layer_handle = None

        raster_stack = _extract_inline_raster_stack(
            decoded, self.server.wb_output_dir, resolved_args
        )
        raster_overlay = (
            None
            if raster_stack
            else _extract_inline_raster_overlay(
                decoded, self.server.wb_output_dir, resolved_args
            )
        )

        self._write_json(
            _HTTP_OK,
            {
                "ok": not is_error,
                "tool": tool_name,
                "result": decoded,
                "raw_text": raw_text,
                "geojson": geojson,
                "raster_overlay": raster_overlay,
                "raster_stack": raster_stack,
                "layer_handle": layer_handle,
                "layers": self.server.wb_store.list_layers(),
                "elapsed_ms": elapsed_ms,
            },
        )

    def _handle_post_api(self, route: str) -> None:
        body, err = self._read_json_body()
        if err is not None:
            self._write_json(err[0], {"error": err[1]})
            return
        payload = body or {}

        if route == "/api/invoke":
            self._handle_post_invoke(payload)
            return

        if route == "/api/route":
            query = str(payload.get("q") or payload.get("query") or "")
            try:
                top_k = max(1, int(payload.get("top_k") or _DEFAULT_ROUTE_K))
            except (TypeError, ValueError):
                top_k = _DEFAULT_ROUTE_K
            selected = self.server.wb_backend.route_tools(query, top_k=top_k)
            self._write_json(_HTTP_OK, {"query": query, "top_k": top_k, "tools": selected})
            return

        if route == "/api/layers/upload":
            geojson_obj = payload.get("geojson")
            if not is_geojson_payload(geojson_obj):
                self._write_json(
                    _HTTP_BAD_REQUEST,
                    {"error": "'geojson' must be a valid GeoJSON object."},
                )
                return
            raw_name = payload.get("name")
            layer_name = str(raw_name).strip() if raw_name else None
            meta = self.server.wb_store.save_layer(
                geojson_obj, name=layer_name, source_tool="workbench_upload"
            )
            self._write_json(
                _HTTP_OK,
                {
                    "ok": True,
                    "layer_handle": meta["layer_handle"],
                    "summary": meta,
                    "layers": self.server.wb_store.list_layers(),
                },
            )
            return

        self._write_json(_HTTP_NOT_FOUND, {"error": f"Unknown endpoint: {route}"})

    def _handle_delete_api(self, route: str) -> None:
        if route == "/api/layers":
            cleared = self.server.wb_store.clear()
            self._write_json(_HTTP_OK, {"cleared": cleared, "layers": []})
            return
        if route.startswith(_LAYER_PREFIX):
            key = urllib.parse.unquote(route[len(_LAYER_PREFIX) :]).strip()
            try:
                removed = self.server.wb_store.remove_layer(key)
            except KeyError as exc:
                self._write_json(_HTTP_NOT_FOUND, {"error": str(exc)})
                return
            self._write_json(
                _HTTP_OK,
                {"removed": removed, "layers": self.server.wb_store.list_layers()},
            )
            return
        self._write_json(_HTTP_NOT_FOUND, {"error": f"Unknown endpoint: {route}"})

    def handle_http_request(self) -> None:
        if not self._guard_origin_and_host():
            return
        if self.command == "OPTIONS":
            self._write_empty(_HTTP_NO_CONTENT)
            return
        if self.command not in ("GET", "POST", "DELETE"):
            self._write_json(_HTTP_NOT_FOUND, {"error": f"Unsupported method: {self.command}"})
            return
        if self.command == "POST" and not _is_json_content_type(self.headers.get("Content-Type")):
            self._write_json(
                _HTTP_UNSUPPORTED_MEDIA_TYPE,
                {"error": "Content-Type must be application/json."},
            )
            return

        route = urllib.parse.urlparse(self.path).path
        # Serve static UI files directly without requiring Bearer auth
        if self.command == "GET" and not route.startswith("/api/"):
            if self._serve_static(route):
                return
            self._write_json(_HTTP_NOT_FOUND, {"error": f"Not found: {route}"})
            return

        is_public = self.command == "GET" and route in _PUBLIC_API_PATHS
        authenticated = self._has_valid_token()
        if not authenticated and not is_public:
            self._reject_unauthorized()
            return

        if self.command == "GET":
            self._handle_get_api(route, self.path, authenticated)
        elif self.command == "POST":
            self._handle_post_api(route)
        else:
            self._handle_delete_api(route)

    do_OPTIONS = handle_http_request
    do_GET = handle_http_request
    do_POST = handle_http_request
    do_DELETE = handle_http_request


def create_workbench_server(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    output_dir: Optional[str] = None,
    token: Optional[str] = None,
    allow_origins: Iterable[str] = (),
    ui_root: Optional[str] = None,
    serve_ui: bool = True,
) -> EOWorkbenchHTTPServer:
    """Create a hardened ThreadingHTTPServer exposing eo-mcp tools over localhost HTTP."""
    if port < _MIN_PORT or port > _MAX_PORT:
        raise ValueError(f"Port must be between {_MIN_PORT} and {_MAX_PORT}, got {port}.")
    resolved_token = _resolve_token(token)
    extra_origins = [normalize_origin(item) for item in allow_origins]
    resolved_out = Path(output_dir or os.environ.get("EO_OUTPUT_DIR", "./eo_outputs")).resolve()
    resolved_out.mkdir(parents=True, exist_ok=True)

    resolved_ui: Optional[Path] = None
    if serve_ui:
        if ui_root:
            cand = Path(ui_root).resolve()
            if cand.is_dir():
                resolved_ui = cand
        else:
            resolved_ui = _find_default_ui_root()

    server = EOWorkbenchHTTPServer((host, int(port)), EOWorkbenchRequestHandler)
    bound_port = int(cast(Tuple[Any, ...], server.server_address)[1])
    server.wb_backend = LazyToolBackend()
    server.wb_store = EOLayerStore()
    server.wb_output_dir = resolved_out
    server.wb_ui_root = resolved_ui
    server.wb_token = resolved_token
    server.wb_allowed_origins = build_allowed_origins(bound_port, extra_origins)
    server.wb_allowed_hosts = build_allowed_hosts(host, bound_port)
    server.wb_wildcard_bind = str(host).strip() in ("0.0.0.0", "::", "")
    return server


def run_workbench_server(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    output_dir: Optional[str] = None,
    token: Optional[str] = None,
    allow_origins: Iterable[str] = (),
    open_browser: bool = False,
) -> int:
    """Run the local eo-mcp Spatial Workbench bridge until KeyboardInterrupt."""
    server = create_workbench_server(
        host=host,
        port=port,
        output_dir=output_dir,
        token=token,
        allow_origins=allow_origins,
    )
    addr = cast(Tuple[Any, ...], server.server_address)
    raw_host = addr[0]
    bound_host = raw_host.decode("utf-8") if isinstance(raw_host, bytes) else str(raw_host)
    bound_port = int(addr[1])
    base_url = f"http://{bound_host}:{bound_port}"
    wb_url = f"{base_url}/workbench.html" if server.wb_ui_root else base_url

    banner = [
        f"eo-mcp Spatial Workbench bridge listening at {base_url} (Ctrl+C to stop)",
        f"Open Workbench: {wb_url}" if server.wb_ui_root else "UI files not found locally; connect from https://eo-mcp.github.io/workbench.html",
        f"Bridge token (paste into workbench once): {server.wb_token}",
        f"Output artifacts dir: {server.wb_output_dir}",
        "Allowed origins: " + ", ".join(sorted(server.wb_allowed_origins)),
    ]
    if bound_host not in ("127.0.0.1", "::1", "localhost"):
        banner.append(f"WARNING: bound to {bound_host}; other machines on the network can reach this port.")
    sys.stderr.write("\n".join(banner) + "\n")
    sys.stderr.flush()

    if open_browser and server.wb_ui_root:
        try:
            import webbrowser

            webbrowser.open(wb_url)
        except Exception:
            pass

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logging.info("Stopping eo-mcp Spatial Workbench bridge.")
    finally:
        server.server_close()
    return 0
