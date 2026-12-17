"""Fixed-size tiling and the INVALID_AREA split-and-retry.

The coverage API rejects polygons whose bbox is longer than ~1 km on a side with
HTTP 400 INVALID_AREA, so every tile must stay within ``max_tile_side_m`` (800 m).
"""

import json
from pathlib import Path

import pytest
import requests
from pyproj import Geod
from shapely.geometry import Polygon, box
from shapely.ops import unary_union

from api_cost_estimation.coverage_fetcher import (
    DEFAULT_TILE_SIDE_M,
    INVALID_AREA_MAX_DEPTH,
    CoverageFetcher,
)

AOIS = Path(__file__).resolve().parents[1] / "data" / "aois"
_GEOD = Geod(ellps="WGS84")

# Regression counts for the fixed 800 m grid (the original count-based tiler gave
# 88 / 508 / 42, with 16 AlexL tiles over 1 km).
EXPECTED_TILES = {"AlexL_Melb": 86, "perth_aoi": 446, "adelaide_sample_aoi": 25}


def _rect(w_m, h_m, lon=145.0, lat=-37.9):
    """A w × h metre rectangle with its south-west corner at (lon, lat)."""
    x1 = _GEOD.fwd(lon, lat, 90, w_m)[0]
    y1 = _GEOD.fwd(lon, lat, 0, h_m)[1]
    return box(lon, lat, x1, y1)


def _tiles(geom):
    return [t for t, _ in CoverageFetcher().tile_polygon(geom)]


def _shell_area(polys):
    f = CoverageFetcher()
    return sum(f.calculate_polygon_area_sqm(Polygon(p.exterior)) for p in polys)


# --- tiling -----------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(EXPECTED_TILES))
def test_aoi_tiles_within_limit_and_count(name):
    fetcher = CoverageFetcher()
    geometry = json.loads((AOIS / f"{name}.geojson").read_text())
    tiles, _, polys = fetcher.generate_tiles(geometry)
    assert len(tiles) == EXPECTED_TILES[name]
    for t in tiles:
        assert fetcher.bbox_max_side_m(t) <= DEFAULT_TILE_SIDE_M
        assert t.is_valid and len(t.exterior.coords) >= 4
    # Same billed (shell) area as the input, within the 10 m simplification noise.
    assert _shell_area(tiles) == pytest.approx(_shell_area(polys), rel=0.005)


@pytest.mark.parametrize("name", ["AlexL_Melb", "adelaide_sample_aoi"])
def test_tiles_of_a_polygon_do_not_overlap(name):
    geometry = json.loads((AOIS / f"{name}.geojson").read_text())
    tiles, t2s, polys = CoverageFetcher().generate_tiles(geometry)
    for src in range(len(polys)):
        own = [t for i, t in enumerate(tiles) if t2s[i] == [src]]
        # Simplified once before cutting, so a polygon's tiles partition it exactly.
        assert sum(t.area for t in own) == pytest.approx(unary_union(own).area, rel=1e-9)
    # Neighbouring polygons are simplified independently (~10 m), so shared borders
    # may overlap slightly; keep that negligible.
    assert sum(t.area for t in tiles) == pytest.approx(unary_union(tiles).area, rel=5e-4)


@pytest.mark.parametrize(
    "geom, n_expected",
    [
        (_rect(20_000, 100), 26),               # long thin strip: 20 km / (a hair under 800 m)
        (_rect(100, 20_000), 26),               # same, north-south
        (_rect(10_000, 10_000), 13 * 13),       # big square
        (_rect(500, 500), 1),                   # fits -> sent whole
    ],
    ids=["strip-ew", "strip-ns", "square-10km", "small"],
)
def test_synthetic_shapes(geom, n_expected):
    tiles = _tiles(geom)
    assert len(tiles) == n_expected
    assert all(CoverageFetcher.bbox_max_side_m(t) <= DEFAULT_TILE_SIDE_M for t in tiles)
    assert _shell_area(tiles) == pytest.approx(_shell_area([geom]), rel=1e-6)


@pytest.mark.parametrize("lat", [-60.0, 60.0, -0.02], ids=["60S", "60N", "equator"])
def test_limit_holds_at_any_latitude(lat):
    tiles = _tiles(_rect(5_000, 5_000, lat=lat))
    assert all(CoverageFetcher.bbox_max_side_m(t) <= DEFAULT_TILE_SIDE_M for t in tiles)


def test_safety_net_split_partitions_exactly():
    # Thin L-shape whose bbox is ~2.6 km long.
    poly = box(145.0, -37.8, 145.03, -37.799).union(box(145.0, -37.81, 145.001, -37.8))
    pieces = CoverageFetcher._split_to_side_limit(poly, 1000.0)
    assert len(pieces) > 1
    assert all(CoverageFetcher.bbox_max_side_m(p) <= 1000.0 for p in pieces)
    assert sum(p.area for p in pieces) == pytest.approx(poly.area, rel=1e-9)
    assert unary_union(pieces).symmetric_difference(poly).area < 1e-12


# --- INVALID_AREA split-and-retry ------------------------------------------------

TILE = box(138.600, -34.920, 138.605, -34.916)


def _http_error(status, body=""):
    resp = requests.Response()
    resp.status_code = status
    resp._content = body.encode()
    return requests.exceptions.HTTPError(response=resp)


INVALID_AREA = '{"errors":["INVALID_AREA"]}'


def _plan(fake_call, tiles=(TILE,)):
    fetcher = CoverageFetcher(api_key="x")
    fetcher.get_coverage_for_tile = fake_call
    return fetcher.plan_coverage_for_tiles(
        list(tiles), {i: [0] for i in range(len(tiles))}, "aiPacks:building", sleep=0
    )


def test_invalid_area_is_split_and_summed():
    def fake_call(tile, resources, idx, **kw):
        if tile.area > TILE.area * 0.9:  # the whole tile is "too large"
            raise _http_error(400, INVALID_AREA)
        return {"costOfTransaction": 5, "surveys": [{"id": "s1", "captureDate": "2026-01-01"}]}

    plan = _plan(fake_call)
    t = plan["tiles"][0]
    assert t["status"] == "covered"
    assert t["coverage"]["costOfTransaction"] == 20
    assert t["coverage"]["surveys"] == [{"id": "s1", "captureDate": "2026-01-01"}]  # merged
    assert len(t["subtiles"]) == 4
    assert plan["summary"]["tiles_errored"] == 0
    assert plan["summary"]["total_estimated_cost_credits"] == 20


def test_split_parts_with_mixed_outcomes():
    calls = {"n": 0}

    def fake_call(tile, resources, idx, **kw):
        if tile.area > TILE.area * 0.9:
            raise _http_error(400, INVALID_AREA)
        calls["n"] += 1
        if calls["n"] == 1:
            raise _http_error(404)  # one quarter has no coverage -> $0, not an error
        if calls["n"] == 2:
            raise _http_error(500, "boom")
        return {"costOfTransaction": 10, "surveys": []}

    plan = _plan(fake_call)
    t = plan["tiles"][0]
    assert t["status"] == "errored"  # one part failed -> total is a lower bound
    assert "INVALID_AREA" in t["error"] and "HTTP 500" in t["error"]
    assert t["coverage"]["costOfTransaction"] == 20  # the two covered parts still count
    assert sorted(p["status"] for p in t["subtiles"]) == ["covered", "covered", "errored", "no_coverage"]
    assert plan["summary"]["total_estimated_cost_credits"] == 20


def test_invalid_area_retry_depth_is_bounded():
    calls = {"n": 0}

    def fake_call(tile, resources, idx, **kw):
        calls["n"] += 1
        raise _http_error(400, INVALID_AREA)

    t = _plan(fake_call)["tiles"][0]
    assert calls["n"] == sum(4**d for d in range(INVALID_AREA_MAX_DEPTH + 1))  # 1 + 4 + 16
    assert t["status"] == "errored"
    assert t["coverage"] is None


def test_other_400s_are_not_split():
    calls = {"n": 0}

    def fake_call(tile, resources, idx, **kw):
        calls["n"] += 1
        raise _http_error(400, '{"errors":["UNKNOWN_PACK"]}')

    t = _plan(fake_call)["tiles"][0]
    assert calls["n"] == 1
    assert t["status"] == "errored" and "UNKNOWN_PACK" in t["error"]
    assert "subtiles" not in t


def test_area_sqm_reports_billed_shell():
    holed = Polygon(TILE.exterior.coords, [box(138.601, -34.919, 138.602, -34.918).exterior.coords])
    t = _plan(lambda *a, **k: {"costOfTransaction": 5}, tiles=[holed])["tiles"][0]
    f = CoverageFetcher()
    assert t["area_sqm"] == pytest.approx(f.calculate_polygon_area_sqm(TILE))
    assert t["area_sqm"] > f.calculate_polygon_area_sqm(holed)
