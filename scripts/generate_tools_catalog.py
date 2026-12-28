"""Generate (or verify) assets/tools-catalog.json, assets/tools-catalog.js,
and assets/spectral-catalog.js directly from eo_mcp runtime introspection.

Usage:
    python scripts/generate_tools_catalog.py          # write generated assets
    python scripts/generate_tools_catalog.py --check  # exit 1 if any asset is stale
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from eo_mcp.registry import TOOL_CATEGORIES  # noqa: E402
from eo_mcp.server import mcp  # noqa: E402

BROWSER_TOOLS = {
    "eo_geocode",
    "stac_search",
    "detect_active_wildfires",
    "get_elevation_profile",
    "query_spectral_indices",
    "list_supported_collections",
    "discover_eo_tools",
}

CATEGORY_LABELS: Dict[str, str] = {
    "workflows": "Ergonomic Workflows",
    "core": "Core & STAC Discovery",
    "spectral": "Spectral & Terrain",
    "hazards": "Planetary Hazards",
    "climate": "Climate & Agriculture",
    "maritime": "Maritime Surveillance",
    "advanced": "Scripting, Auth & SQL",
    "geolibre": "GeoLibre & Interactive Maps",
    "earth_engine": "Google Earth Engine",
    "foundation_models": "Copernicus Foundation Model Embeddings",
}

DEFAULT_VALENCIA_BBOX = [-0.42, 39.38, -0.31, 39.52]

EXAMPLE_ARGS: Dict[str, Dict[str, Any]] = {
    "assess_location_hazard": {
        "location": "Valencia, Spain",
        "hazard_type": "flood_inundation",
        "format": "summary",
        "water_level_rise_m": 1.5,
    },
    "environmental_site_audit": {
        "location": "Valencia, Spain",
        "datetime_range": "2024-06-01/2024-08-31",
        "format": "summary",
    },
    "audit_wildfire_burn": {
        "location": "Rhodes, Greece",
        "fire_date": "2023-07-22",
        "collection": "sentinel-2-l2a",
        "format": "summary",
    },
    "detect_flood_inundation": {
        "location": "Thessaly, Greece",
        "flood_date": "2023-09-07",
        "sensor": "auto",
        "format": "summary",
    },
    "detect_vegetation_change": {
        "location": "Valencia, Spain",
        "epoch1_date": "2023-06-01/2023-06-30",
        "epoch2_date": "2024-06-01/2024-06-30",
        "index": "NDVI",
    },
    "detect_planetary_change": {
        "location": "Valencia, Spain",
        "epoch1_date": "2023-06-01/2023-06-30",
        "epoch2_date": "2024-06-01/2024-06-30",
        "method": "index_diff",
        "spectral_index": "NDVI",
    },
    "assess_disaster_damage": {
        "location": "Thessaly, Greece",
        "event_date": "2023-09-07",
        "hazard_type": "flood",
    },
    "analyze_zonal_change": {
        "location": "Valencia, Spain",
        "epoch1_date": "2023-06-01/2023-06-30",
        "epoch2_date": "2024-06-01/2024-06-30",
    },
    "fuse_sar_wildfire_intelligence": {
        "location": "Rhodes, Greece",
        "lookback_days": 2,
        "cloud_fraction": 0.65,
    },
    "query_spectral_indices": {
        "domain": "water",
        "query": "NDWI",
    },
    "compute_custom_spectral_index": {
        "expression": "(B08 - B04) / (B08 + B04)",
        "bbox": DEFAULT_VALENCIA_BBOX,
        "datetime_range": "2024-06-01/2024-06-30",
    },
    "compute_temporal_composite": {
        "bbox": DEFAULT_VALENCIA_BBOX,
        "datetime_range": "2024-06-01/2024-08-31",
        "collection": "sentinel-2-l2a",
    },
    "generate_pipeline_mermaid": {
        "recipe_or_spec": "compound_wildfire_runoff_risk",
    },
    "run_pipeline": {
        "spec": "compound_wildfire_runoff_risk",
        "location": "Rhodes, Greece",
        "format": "summary",
    },
    "list_pipeline_recipes": {},
    "describe_pipeline_recipe": {
        "recipe_name": "compound_wildfire_runoff_risk",
    },
    "discover_eo_tools": {
        "category": "hazards",
    },
    "eo_geocode": {
        "query": "Valencia, Spain",
    },
    "stac_search": {
        "bbox": DEFAULT_VALENCIA_BBOX,
        "datetime_range": "2024-06-01/2024-06-30",
        "collections": ["sentinel-2-l2a"],
        "max_cloud_cover": 20.0,
        "limit": 5,
    },
    "calculate_spectral_index": {
        "collection": "sentinel-2-l2a",
        "index": "NDVI",
        "bbox": DEFAULT_VALENCIA_BBOX,
        "datetime_range": "2024-06-01/2024-06-30",
    },
    "calculate_monthly_spectral_stack": {
        "bbox": [-74.55, -8.72, -74.35, -8.52],
        "start_date": "2024-06-01",
        "end_date": "2024-10-31",
        "index": "MNDWI",
        "collection": "sentinel-2-l2a",
        "max_cloud_cover": 20.0,
        "max_months": 6,
    },
    "get_elevation_profile": {
        "bbox": [6.80, 45.80, 6.95, 45.95],
        "calculate_slope": True,
    },
    "detect_water_sar": {
        "bbox": [-95.50, 29.85, -95.20, 30.10],
        "datetime_range": "2024-06-01/2024-06-30",
        "threshold_db": -16.0,
    },
    "run_geospatial_script": {
        "script_code": "import numpy as np\nresult = {'status': 'ok', 'ndvi_mean': 0.71}",
    },
    "list_supported_collections": {},
    "detect_dark_vessels": {
        "bbox": [24.5, 59.8, 25.2, 60.2],
        "datetime_range": "2024-06-01/2024-06-30",
        "format": "summary",
    },
    "analyze_coastal_erosion": {
        "bbox": [-2.85, 56.32, -2.75, 56.38],
        "historical_date_range": "2019-05-01/2019-08-31",
        "recent_date_range": "2024-05-01/2024-08-31",
        "format": "summary",
    },
    "simulate_sea_level_rise": {
        "bbox": [22.8, 38.6, 23.2, 38.9],
        "water_level_rise_m": 1.0,
        "storm_surge_m": 0.5,
        "scenario": "SSP2-4.5",
        "format": "summary",
    },
    "detect_active_wildfires": {
        "bbox": [-120.5, 38.5, -120.0, 39.0],
        "days": 2,
        "source": "VIIRS_NOAA20_NRT",
        "format": "summary",
    },
    "fuse_sar_optical_wildfire": {
        "bbox": [27.8, 36.0, 28.1, 36.3],
        "days": 2,
        "cloud_fraction": 0.65,
        "format": "summary",
    },
    "simulate_autonomous_wildfire_response": {
        "bbox": [27.8, 36.0, 28.1, 36.3],
        "detection_latency_sec": 248,
        "response_gate_window_sec": 600,
    },
    "monitor_atmospheric_emissions": {
        "bbox": [2.2, 48.7, 2.5, 49.0],
        "gas": "NO2",
        "datetime_range": "2024-06-01/2024-06-30",
        "format": "summary",
    },
    "analyze_reservoir_drought": {
        "bbox": [-4.5, 37.5, -4.0, 38.0],
        "historical_year": 2019,
        "recent_year": 2024,
        "format": "summary",
    },
    "configure_credentials": {
        "provider": "cdse",
    },
    "get_credential_status": {},
    "download_copernicus_granule": {
        "product_id": "S2A_MSIL2A_20240615T105031_N0510_R051_T30SYJ_20240615T163012",
    },
    "calculate_burn_severity": {
        "bbox": [-120.2, 38.6, -120.0, 38.8],
        "pre_fire_date_range": "2023-06-01/2023-06-30",
        "post_fire_date_range": "2023-08-01/2023-08-31",
        "format": "summary",
    },
    "analyze_urban_heat_island": {
        "bbox": [2.25, 48.82, 2.35, 48.90],
        "datetime_range": "2024-06-01/2024-08-31",
        "format": "summary",
    },
    "monitor_crop_phenology": {
        "bbox": [-4.5, 37.5, -4.3, 37.7],
        "year": 2024,
        "crop_type": "Olives",
        "format": "summary",
    },
    "query_nasa_opera": {
        "bbox": DEFAULT_VALENCIA_BBOX,
        "datetime_range": "2024-06-01/2024-06-30",
        "product_type": "dswx",
    },
    "export_interactive_map": {
        "title": "Valencia EO Overview",
        "bbox": DEFAULT_VALENCIA_BBOX,
        "hazard_type": "general",
    },
    "export_geolibre_project": {
        "title": "Valencia GeoLibre Project",
        "bbox": DEFAULT_VALENCIA_BBOX,
        "basemap_theme": "dark",
    },
    "query_spatial_sql": {
        "sql": "SELECT COUNT(*) AS feature_count FROM features",
        "features_geojson": {"type": "FeatureCollection", "features": []},
    },
    "analyze_coastal_water_quality": {
        "bbox": [22.70, 38.80, 22.95, 38.95],
        "datetime_range": "2024-06-01/2024-06-30",
        "format": "summary",
    },
    "generate_script": {
        "task_type": "coastal_water_quality",
        "bbox": [22.70, 38.80, 22.95, 38.95],
        "datetime_range": "2024-06-01/2024-06-30",
        "mode": "standalone",
    },
    "validate_script": {
        "script_code": "import numpy as np\nmean_val = float(np.mean([0.2, 0.5, 0.8]))",
    },
    "run_script": {
        "script_code": "import numpy as np\nresult = {'mean': float(np.mean([0.2, 0.5, 0.8]))}",
    },
    "synthesize_pipeline_code": {
        "recipe_or_spec": "compound_wildfire_runoff_risk",
        "location": "Rhodes, Greece",
    },
    "gee_init": {
        "project": "your-gcp-project-id",
    },
    "gee_catalog_search": {
        "query": "Sentinel-2",
    },
    "gee_build_composite": {
        "bbox": DEFAULT_VALENCIA_BBOX,
        "start_date": "2024-06-01",
        "end_date": "2024-08-31",
    },
    "gee_compute_indices": {
        "composite_id": "comp_01",
        "indices": ["NDVI", "NDWI", "NBR"],
    },
    "gee_thumbnail": {
        "composite_id": "comp_01",
    },
    "gee_zonal_stats": {
        "composite_id": "comp_01",
        "bbox": DEFAULT_VALENCIA_BBOX,
    },
    "gee_threshold_area": {
        "composite_id": "comp_01",
        "band": "NDVI",
        "threshold": 0.4,
    },
    "gee_mask_by_raster": {
        "composite_id": "comp_01",
    },
    "gee_sample_polygons": {
        "composite_id": "comp_01",
    },
    "gee_audit_factuality": {
        "composite_id": "comp_01",
    },
    "gee_execute_code": {
        "code": "print('Earth Engine sandbox ready')",
    },
    "query_copernicus_embedding": {
        "location": "Strasbourg, France",
        "radius_deg": 0.0,
        "include_vector": False,
    },
    "find_similar_copernicus_landscapes": {
        "reference_lon": 64.5,
        "reference_lat": -68.75,
        "search_bbox": [55.0, -72.0, 75.0, -64.0],
        "top_k": 10,
        "min_distance_km": 50.0,
        "format": "summary",
        "export_visuals": True,
    },
    "map_copernicus_embedding_structure": {
        "bbox": [55.0, -72.0, 75.0, -64.0],
        "n_clusters": 5,
        "format": "summary",
        "export_visuals": True,
    },
    "compare_copernicus_regions": {
        "bbox_a": [60.0, -70.0, 66.0, -67.0],
        "bbox_b": [68.0, -70.0, 74.0, -67.0],
        "location_a": "Mac. Robertson Land West",
        "location_b": "Mac. Robertson Land East",
    },
}

CLI_MAP: Dict[str, str] = {
    "assess_location_hazard": 'eo-mcp hazard "Valencia, Spain" --type flood_inundation',
    "environmental_site_audit": 'eo-mcp audit "Valencia, Spain"',
    "list_pipeline_recipes": "eo-mcp pipeline list",
    "describe_pipeline_recipe": "eo-mcp pipeline describe compound_wildfire_runoff_risk",
    "run_pipeline": 'eo-mcp pipeline run --recipe compound_wildfire_runoff_risk --location "Rhodes, Greece"',
    "discover_eo_tools": "eo-mcp tools --category hazards",
    "detect_dark_vessels": "eo-mcp dark-vessels --bbox 24.5 59.8 25.2 60.2",
    "analyze_coastal_erosion": "eo-mcp coastal-erosion --bbox -2.85 56.32 -2.75 56.38",
    "simulate_sea_level_rise": "eo-mcp sea-level-rise --bbox 22.8 38.6 23.2 38.9 --rise 1.0",
    "detect_active_wildfires": "eo-mcp wildfires --bbox -120.5 38.5 -120.0 39.0 --days 2",
    "calculate_burn_severity": "eo-mcp burn-severity --bbox -120.2 38.6 -120.0 38.8",
    "analyze_urban_heat_island": "eo-mcp urban-heat --bbox 2.25 48.82 2.35 48.90",
    "monitor_crop_phenology": "eo-mcp crop-phenology --bbox -4.5 37.5 -4.3 37.7 --year 2024",
    "monitor_atmospheric_emissions": "eo-mcp emissions --bbox 2.2 48.7 2.5 49.0 --gas NO2",
    "analyze_reservoir_drought": "eo-mcp drought --bbox -4.5 37.5 -4.0 38.0",
    "query_nasa_opera": "eo-mcp opera --product dswx --bbox -0.42 39.42 -0.32 39.50",
    "export_interactive_map": 'eo-mcp export-map --title "Valencia EO" --bbox -0.42 39.42 -0.32 39.50',
    "analyze_coastal_water_quality": "eo-mcp water-quality --bbox 22.70 38.80 22.95 38.95",
    "get_credential_status": "eo-mcp auth status",
}


def read_version() -> str:
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    match = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.M)
    return match.group(1) if match else "0.1.0"


def sanitize_text(text: str) -> str:
    """Normalize whitespace and enforce zero em dashes."""
    cleaned = text.replace("\u2014", " - ").replace("\u2013", "-")
    return cleaned.strip()


def extract_summary(description: str) -> str:
    raw = sanitize_text(description or "")
    if not raw:
        return ""
    lines: List[str] = []
    for block in re.split(r"\n\s*\n", raw):
        blk = " ".join(part.strip() for part in block.splitlines() if part.strip())
        if not blk:
            continue
        if blk.lower().startswith(("args:", "returns:", "references:", "parameters:", "example:")):
            break
        lines.append(blk)
        if len(" ".join(lines)) >= 140:
            break
    summary = " ".join(lines)
    if len(summary) > 360:
        summary = summary[:357].rstrip() + "..."
    return summary


def build_default_example(schema: Dict[str, Any]) -> Dict[str, Any]:
    props = schema.get("properties") or {}
    required = schema.get("required") or []
    example: Dict[str, Any] = {}
    for key in required:
        spec = props.get(key) or {}
        if "default" in spec and spec["default"] is not None:
            example[key] = spec["default"]
        elif key == "bbox":
            example[key] = DEFAULT_VALENCIA_BBOX
        elif key == "location":
            example[key] = "Valencia, Spain"
        elif "date" in key:
            example[key] = "2024-06-01"
        elif spec.get("type") == "integer":
            example[key] = 1
        elif spec.get("type") == "number":
            example[key] = 1.0
        elif spec.get("type") == "boolean":
            example[key] = True
        elif spec.get("type") == "array":
            example[key] = []
        elif spec.get("type") == "object":
            example[key] = {}
        else:
            example[key] = ""
    return example


def build_catalogs() -> tuple[Dict[str, Any], Dict[str, Any]]:
    version = read_version()

    tool_to_categories: Dict[str, List[str]] = {}
    for cat_key, cat_data in TOOL_CATEGORIES.items():
        for tname in cat_data.get("tools", []):
            tool_to_categories.setdefault(tname, []).append(cat_key)

    categories_meta = [
        {
            "key": cat_key,
            "label": CATEGORY_LABELS.get(cat_key, cat_key.replace("_", " ").title()),
            "description": sanitize_text(cat_data.get("description", "")),
        }
        for cat_key, cat_data in TOOL_CATEGORIES.items()
    ]

    tools_list: List[Dict[str, Any]] = []
    registered = mcp._tool_manager._tools
    for name in sorted(registered.keys()):
        tool_obj = registered[name]
        cats = tool_to_categories.get(name, ["advanced"])
        primary_cat = cats[0]
        params = getattr(tool_obj, "parameters", None) or {"type": "object", "properties": {}}
        desc_full = sanitize_text(getattr(tool_obj, "description", "") or "")
        desc_short = extract_summary(desc_full)
        example = EXAMPLE_ARGS.get(name)
        if example is None:
            example = build_default_example(params)
        else:
            # Keep only keys that actually exist in the schema when schema properties are present
            props = params.get("properties") or {}
            if props:
                filtered = {k: v for k, v in example.items() if k in props}
                example = filtered or build_default_example(params)

        cli_cmd = CLI_MAP.get(
            name,
            f"eo-mcp  # MCP tool '{name}' via stdio or eo-mcp serve",
        )

        tools_list.append(
            {
                "name": name,
                "category": primary_cat,
                "category_label": CATEGORY_LABELS.get(primary_cat, primary_cat.title()),
                "categories": cats,
                "runtime": "browser" if name in BROWSER_TOOLS else "python",
                "description": desc_short,
                "input_schema": params,
                "example_args": example,
                "cli_example": cli_cmd,
            }
        )

    # Sort categories counts
    cat_counts: Dict[str, int] = {}
    for item in tools_list:
        for c in item["categories"]:
            cat_counts[c] = cat_counts.get(c, 0) + 1
    for cmeta in categories_meta:
        cmeta["count"] = cat_counts.get(cmeta["key"], 0)

    spectral_path = SRC_ROOT / "eo_mcp" / "resources" / "spectral_indices.json"
    spectral_raw = json.loads(spectral_path.read_text(encoding="utf-8"))
    indices_dict = spectral_raw.get("SpectralIndices", spectral_raw)

    indices_list: List[Dict[str, Any]] = []
    domain_counts: Dict[str, int] = {}
    for key in sorted(indices_dict.keys()):
        entry = indices_dict[key]
        dom = str(entry.get("application_domain") or "other")
        domain_counts[dom] = domain_counts.get(dom, 0) + 1
        indices_list.append(
            {
                "short_name": sanitize_text(str(entry.get("short_name") or key)),
                "long_name": sanitize_text(str(entry.get("long_name") or key)),
                "domain": dom,
                "formula": sanitize_text(str(entry.get("formula") or "")),
                "bands": entry.get("bands") or [],
                "platforms": entry.get("platforms") or [],
                "reference": sanitize_text(str(entry.get("reference") or "")),
            }
        )

    tools_catalog = {
        "name": "eo-mcp",
        "version": version,
        "tool_count": len(tools_list),
        "browser_tool_count": sum(1 for t in tools_list if t["runtime"] == "browser"),
        "spectral_index_count": len(indices_list),
        "category_count": len(categories_meta),
        "categories": categories_meta,
        "tools": tools_list,
    }

    spectral_catalog = {
        "version": version,
        "index_count": len(indices_list),
        "domains": domain_counts,
        "indices": indices_list,
    }
    return tools_catalog, spectral_catalog


def render_outputs(
    tools_catalog: Dict[str, Any], spectral_catalog: Dict[str, Any]
) -> Dict[Path, str]:
    assets_dir = REPO_ROOT / "assets"
    tools_json = json.dumps(tools_catalog, indent=2, ensure_ascii=False) + "\n"
    tools_js = (
        "/* Auto-generated by scripts/generate_tools_catalog.py. Do not edit by hand. */\n"
        "window.EO_MCP_TOOLS_CATALOG = "
        + json.dumps(tools_catalog, separators=(",", ":"), ensure_ascii=False)
        + ";\n"
    )
    spectral_js = (
        "/* Auto-generated by scripts/generate_tools_catalog.py. Do not edit by hand. */\n"
        "window.EO_MCP_SPECTRAL_INDICES = "
        + json.dumps(spectral_catalog, separators=(",", ":"), ensure_ascii=False)
        + ";\n"
    )
    return {
        assets_dir / "tools-catalog.json": tools_json,
        assets_dir / "tools-catalog.js": tools_js,
        assets_dir / "spectral-catalog.js": spectral_js,
    }


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate eo-mcp web tool & spectral catalogs.")
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify existing catalog assets are up to date without writing files.",
    )
    args = parser.parse_args(argv)

    tools_catalog, spectral_catalog = build_catalogs()
    outputs = render_outputs(tools_catalog, spectral_catalog)

    if args.check:
        stale = []
        for path, expected in outputs.items():
            if not path.exists():
                stale.append(f"MISSING: {path.relative_to(REPO_ROOT)}")
            else:
                actual = path.read_text(encoding="utf-8")
                if actual != expected:
                    stale.append(f"STALE: {path.relative_to(REPO_ROOT)}")
        if stale:
            print("Catalog verification failed:")
            for line in stale:
                print("  " + line)
            return 1
        print(
            f"Catalogs up to date: {tools_catalog['tool_count']} tools, "
            f"{spectral_catalog['index_count']} spectral indices."
        )
        return 0

    for path, content in outputs.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        print(f"Wrote {path.relative_to(REPO_ROOT)} ({len(content):,} bytes)")

    print(
        f"Done: {tools_catalog['tool_count']} tools ({tools_catalog['browser_tool_count']} browser), "
        f"{spectral_catalog['index_count']} spectral indices across {tools_catalog['category_count']} categories."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
