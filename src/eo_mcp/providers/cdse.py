"""Copernicus Data Space Ecosystem (CDSE) Connector.

Provides direct access to Sentinel-1, Sentinel-2, Sentinel-3, and Sentinel-5P
catalogs via CDSE STAC and OData APIs.
"""

import os
from typing import List, Optional, Dict, Any
import httpx
from eo_mcp.config import CDSE_STAC_URL


def get_cdse_token(username: Optional[str] = None, password: Optional[str] = None) -> Optional[str]:
    """Retrieve CDSE OAuth token if credentials are provided in environment or arguments."""
    u = username or os.getenv("CDSE_USERNAME", "")
    p = password or os.getenv("CDSE_PASSWORD", "")
    if not u or not p:
        return None

    token_url = "https://identity.dataspace.copernicus.eu/auth/realms/CDSE/protocol/openid-connect/token"
    try:
        response = httpx.post(
            token_url,
            data={
                "client_id": "cdse-public",
                "username": u,
                "password": p,
                "grant_type": "password"
            },
            timeout=10.0
        )
        if response.status_code == 200:
            return response.json().get("access_token")
    except Exception:
        pass
    return None


def verify_cdse_credentials(username: str, password: str) -> Dict[str, Any]:
    """Verify CDSE credentials against Copernicus Data Space identity endpoint."""
    token = get_cdse_token(username=username, password=password)
    if token:
        return {
            "valid": True,
            "message": "Successfully authenticated with Copernicus Data Space Ecosystem (CDSE).",
            "token_preview": f"{token[:12]}..."
        }
    return {
        "valid": False,
        "message": "Authentication failed. Please verify your Copernicus Data Space username and password."
    }


def generate_cdse_download_info(product_id: str) -> Dict[str, Any]:
    """Generate authenticated Copernicus Data Space download URL and curl snippet."""
    token = get_cdse_token()
    base_download_url = f"https://zipper.dataspace.copernicus.eu/odata/v1/Products({product_id})/$value"
    
    if not token:
        return {
            "status": "credentials_required",
            "product_id": product_id,
            "download_endpoint": base_download_url,
            "message": "CDSE credentials not found. Use configure_credentials(provider='cdse', username=..., password=...) to unlock direct full-granule downloads.",
            "free_account_url": "https://dataspace.copernicus.eu"
        }

    return {
        "status": "ready",
        "product_id": product_id,
        "download_url": base_download_url,
        "auth_header": "Bearer <TOKEN_ATTACHED>",
        "curl_command": f"curl -H 'Authorization: Bearer {token[:16]}...' '{base_download_url}' -o '{product_id}.zip'",
        "instructions": "Full Sentinel product zip package can be downloaded directly from Copernicus Data Space zipper service."
    }



CDSE_SENTINEL1_GRD_COLLECTION = "sentinel-1-grd"


def to_rfc3339_interval(datetime_range: str) -> str:
    """Turn '2024-06-01/2024-06-30' or '2024-06-01' into a full RFC 3339 interval.

    The CDSE STAC API rejects bare dates with HTTP 400 ("invalid datetime
    separator"). A start date becomes 00:00:00Z and an end date 23:59:59Z so
    the whole end day is included. Open ends ('..') and full timestamps pass
    through unchanged.
    """
    def _one(part: str, end: bool) -> str:
        part = part.strip()
        if part in ("", ".."):
            return ".."
        if "T" in part or "t" in part:
            return part if part[-1] in "Zz" or "+" in part[10:] or "-" in part[10:] else part + "Z"
        return f"{part}T23:59:59Z" if end else f"{part}T00:00:00Z"

    raw = (datetime_range or "").strip()
    if "/" in raw:
        start, end = raw.split("/", 1)
        return f"{_one(start, False)}/{_one(end, True)}"
    return f"{_one(raw, False)}/{_one(raw, True)}"


def search_cdse_sentinel1(
    bbox: List[float],
    datetime_range: str,
    limit: int = 5
) -> List[Dict[str, Any]]:
    """Search the CDSE STAC API for Sentinel-1 GRD scenes (no account needed for search).

    Returns a list of scene dicts, or a single-item list with an "error" key
    describing the HTTP status and response when the request fails. Pixel
    access to CDSE assets needs a CDSE login (S3 keys or an OIDC token).
    """
    endpoint = f"{CDSE_STAC_URL.rstrip('/')}/search"
    payload = {
        "collections": [CDSE_SENTINEL1_GRD_COLLECTION],
        "bbox": list(bbox),
        "datetime": to_rfc3339_interval(datetime_range),
        "limit": limit,
    }

    try:
        response = httpx.post(endpoint, json=payload, timeout=30.0)
    except Exception as e:
        return [{"error": f"CDSE query error: {str(e)}"}]
    if response.status_code != 200:
        return [{"error": f"CDSE search returned HTTP {response.status_code}: {response.text[:300]}"}]
    items = []
    for feat in response.json().get("features", []):
        props = feat.get("properties", {})
        items.append({
            "id": feat.get("id"),
            "datetime": props.get("datetime"),
            "bbox": feat.get("bbox", bbox),
            "platform": props.get("platform"),
            "orbit_state": props.get("sat:orbit_state"),
            "polarizations": props.get("sar:polarizations"),
            "assets": list(feat.get("assets", {}).keys()),
        })
    return items
