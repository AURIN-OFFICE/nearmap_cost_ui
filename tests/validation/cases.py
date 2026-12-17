"""Shared helpers for offline validation: locate cached plans, AOIs, and re-tile.

Used by both ``test_offline.py`` (assertions) and ``generate_report.py`` (the
human-readable divergence report). No API calls — everything here runs offline
against the cached coverage plans copied from the ../nearmap repo.
"""

from __future__ import annotations

import json
import math
import os
import sys
from pathlib import Path
from typing import Dict, List, Optional

_TESTS_DIR = Path(__file__).resolve().parent.parent   # tests/
_REPO_ROOT = _TESTS_DIR.parent                         # repo root
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from shapely.geometry import Polygon, mapping  # noqa: E402

from api_cost_estimation import by_area as _by_area  # noqa: E402
from api_cost_estimation.coverage_fetcher import CoverageFetcher  # noqa: E402
from core.nearmap_helper import NearMapHelper  # noqa: E402

# Cached fixtures now live alongside the tests (moved out of the api_cost_estimation lib).
DATA_DIR = _TESTS_DIR / "data"
PLANS_DIR = DATA_DIR / "credit_plans"
AOIS_DIR = DATA_DIR / "aois"

RATE_TABLE = NearMapHelper.get_all_resources()["all_tuples"]


def plan_paths() -> List[Path]:
    return sorted(PLANS_DIR.glob("*_preview.json"))


def plan_name(path: Path) -> str:
    return path.stem.replace("_preview", "")


def load_plan(path: Path) -> Dict:
    return json.loads(Path(path).read_text())


def aoi_path_for(name: str) -> Optional[Path]:
    """Map a plan name to its AOI file (adelaide_sample_* or perth_*)."""
    if name.startswith("adelaide_sample"):
        p = AOIS_DIR / "adelaide_sample_aoi.geojson"
    elif name.startswith("perth"):
        p = AOIS_DIR / "perth_aoi.geojson"
    else:
        return None
    return p if p.exists() else None


def plan_resource(plan: Dict) -> Optional[str]:
    """The resource string the plan was generated with, e.g. 'aiPacks:building'."""
    meta = plan.get("metadata", {})
    return meta.get("resource_type") or meta.get("resources")


def resource_in_rate_table(resource: Optional[str]) -> bool:
    return bool(resource) and resource in RATE_TABLE


def tile_aoi(aoi_path: Path):
    """Re-tile an AOI with the current tiler. Returns (unique_tiles, total_area).

    ``total_area`` is the billed area: each tile's hole-free shell (only the exterior
    ring is sent to the API).
    """
    geometry = json.loads(Path(aoi_path).read_text())
    fetcher = CoverageFetcher()
    unique_tiles, _, _ = fetcher.generate_tiles(geometry)
    total_area = sum(fetcher.calculate_polygon_area_sqm(Polygon(t.exterior)) for t in unique_tiles)
    return unique_tiles, total_area


def predicted_tile_cost(area_sqm: float, credits_per_1000_sqm: int = 5) -> int:
    """The observed per-tile price rule: 5 credits per started 1,000 m² (5-credit floor).

    Matches the cached plans to within one rounding step (Nearmap's own area calc
    differs from ours by well under 0.1%).
    """
    return credits_per_1000_sqm * max(1, math.ceil(area_sqm / 1000))


def aoi_albers_area(aoi_path: Path) -> float:
    """Total AOI area (sqm) via by_area's Albers method over all polygons.

    This is the area basis the legacy ``by_area`` estimate would use, summed across
    every polygon in the AOI so it is comparable to the API total (which tiles all
    polygons). The UI itself only ever feeds one feature, but for the divergence
    comparison we use the whole AOI to be apples-to-apples.
    """
    geometry = json.loads(Path(aoi_path).read_text())
    polys = CoverageFetcher().polygons_from_geometry(geometry)
    return sum(_by_area.estimate_area(mapping(p)) for p in polys)
