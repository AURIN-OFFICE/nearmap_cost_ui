"""Nearmap Coverage Fetcher (GDAL-free port) and Data Fetcher.

Ported from ``../nearmap/utils/aipack_transaction.py``: the UTM area calculation,
``simplify(0.0001)`` vertex reduction and the ``GET /coverage/v2/tx/poly/{coords}``
endpoint are kept as validated in the ``nearmap`` repo
(``tests/credit_validation_findings.md``).

Intentional differences from the original:

1. **No GDAL stack.** ``shapely`` + ``pyproj`` replace ``geopandas`` + ``fiona``.
2. **In-memory geometry input.** ``polygons_from_geometry()`` takes the UI's
   drawn/uploaded GeoJSON, alongside the file-based ``read_polygons_from_file()``.
3. **Arbitrary resource string.** ``get_coverage_for_tile()`` takes the UI's full
   comma-joined ``resources`` string in one call per tile. Per validation finding T4,
   the API bills that as the sum of the per-resource costs (no bundle discount).
4. **Fixed-size tiling.** The original cut each polygon into a ~square *count* of
   cells (``ceil(sqrt(area / 300k))`` columns and rows) stretched over its bbox, so
   elongated or sparse polygons got cells over 1 km on a side, which the API rejects
   with ``400 INVALID_AREA``. Tiles are now cut from a fixed grid of cells at most
   ``max_tile_side_m`` (default 800 m) on a side; see ``tile_polygon``.
5. **Split-and-retry on INVALID_AREA.** A tile the API still rejects as too large is
   split into quarters and re-priced (up to ``INVALID_AREA_MAX_DEPTH`` levels).

``DataFetcher`` is copied faithfully (it has no GDAL dependencies). The cost
estimator UI never downloads features, so ``DataFetcher`` is unused here but kept
for fidelity / future use.
"""

from __future__ import annotations

import json
import math
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import requests
import shapely.ops
from pyproj import Geod, Transformer
from shapely.geometry import Polygon, box, mapping, shape

# Default concurrency for per-tile preview calls. The calls are independent GETs and
# requests.Session is safe for concurrent use, so a small pool cuts the wall-clock on
# large AOIs from minutes to seconds. Rate-limit (429) responses back off per tile.
DEFAULT_MAX_WORKERS = 8

# Tile size. The coverage API rejects polygons whose bounding box is longer than
# ~1 km on a side with HTTP 400 {"errors":["INVALID_AREA"]}, whatever their real area
# (inferred, not documented: on tests/data/aois/AlexL_Melb.geojson every tile with a
# side > 1001 m failed and every tile <= 996 m priced; the cached Perth plans peak at
# 995 m). Every tile that has worked was also <= 863 m east-west and its bbox
# <= 0.69 km², so 800 m cells stay inside all observed-good bounds with a margin.
API_MAX_SIDE_M = 1000.0
DEFAULT_TILE_SIDE_M = 800.0
# Split-and-retry depth for tiles the API still rejects with INVALID_AREA (each level
# quarters the tile), so a tighter-than-observed limit degrades to more calls, not 0s.
INVALID_AREA_MAX_DEPTH = 2
# Vertex reduction (degrees, ~10 m) applied to each polygon before it is cut into
# tiles. Only removes vertices; keeps request URLs short.
SIMPLIFY_TOLERANCE_DEG = 0.0001
_GEOD = Geod(ellps="WGS84")


class CoverageFetcher:
    """Plan coverage and (optionally) acquire transaction tokens.

    preview=True: Cost estimation only (no charges)
    preview=False: Charges credits and returns transaction tokens
    """

    # Available AI pack resources (kept for reference / parity with the original).
    # Identifiers verified against the live coverage API — the API rejects the
    # "obvious" variants with UNKNOWN_PACK, so these irregular spellings are correct
    # (pavement_cond not pavement_condition; roof_materials plural vs roof_shape
    # singular; advanced_roof_cond not roof_cond_advanced).
    AI_PACKS = {
        "advanced_roof_cond": "aiPacks:advanced_roof_cond",
        "building": "aiPacks:building",
        "building_char": "aiPacks:building_char",
        "building_structures": "aiPacks:building_structures",
        "commercial_roof_objects": "aiPacks:commercial_roof_objects",
        "construction": "aiPacks:construction",
        "debris": "aiPacks:debris",
        "experimental": "aiPacks:experimental",
        "pavement_cond": "aiPacks:pavement_cond",
        "pavement_marking": "aiPacks:pavement_marking",
        "poles": "aiPacks:poles",
        "pool": "aiPacks:pool",
        "roof_char": "aiPacks:roof_char",
        "roof_cond": "aiPacks:roof_cond",
        "roof_materials": "aiPacks:roof_materials",
        "roof_objects": "aiPacks:roof_objects",
        "roof_overhang": "aiPacks:roof_overhang",
        "roof_shape": "aiPacks:roof_shape",
        "solar": "aiPacks:solar",
        "surface_permeability": "aiPacks:surface_permeability",
        "surfaces": "aiPacks:surfaces",
        "trampoline": "aiPacks:trampoline",
        "utilities": "aiPacks:utilities",
        "vegetation": "aiPacks:vegetation",
        "yard_objects": "aiPacks:yard_objects",
    }

    def __init__(self, api_key: str = "", max_tile_side_m: float = DEFAULT_TILE_SIDE_M):
        """Initialize Coverage Fetcher.

        Args:
            api_key: Nearmap API key (may be empty for tiling-only use).
            max_tile_side_m: Max bounding-box side of a tile in metres (default 800).
                Must stay below the API's ~1 km INVALID_AREA limit.
        """
        self.api_key = api_key
        self.max_tile_side_m = max_tile_side_m
        self.base_url = "https://api.nearmap.com"
        self.session = requests.Session()
        if api_key:
            self.session.headers.update({"Authorization": f"Bearer {api_key}"})

    def set_api_key(self, api_key: str) -> None:
        """Set/replace the API key (and the Authorization header)."""
        self.api_key = api_key
        if api_key:
            self.session.headers.update({"Authorization": f"Bearer {api_key}"})

    # --- geometry input ------------------------------------------------------

    def read_polygons_from_file(self, file_path: str) -> List[Polygon]:
        """Read polygons from a GeoJSON file (assumed EPSG:4326 / CRS84 lon,lat).

        Replaces the original geopandas-based ``read_geometries`` for the formats
        this repo actually uses (GeoJSON). KML is not supported here (the UI only
        accepts ``.geojson``/``.json``).
        """
        path = Path(file_path)
        if not path.exists():
            raise FileNotFoundError(f"File not found: {file_path}")

        data = json.loads(path.read_text())
        geoms = self._geojson_to_geometries(data)
        if not geoms:
            raise ValueError("No polygon geometries found in file")
        return self._normalize_polygons(geoms)

    def polygons_from_geometry(self, geometry: Dict) -> List[Polygon]:
        """Extract polygons from an in-memory GeoJSON object.

        Accepts a FeatureCollection, a Feature, or a bare geometry dict.
        """
        geoms = self._geojson_to_geometries(geometry)
        if not geoms:
            raise ValueError("No polygon geometries found in geometry input")
        return self._normalize_polygons(geoms)

    @staticmethod
    def _geojson_to_geometries(obj: Dict) -> List:
        """Turn a GeoJSON FeatureCollection/Feature/geometry into shapely geoms."""
        if not isinstance(obj, dict):
            raise ValueError("Geometry input must be a GeoJSON dict")
        gtype = obj.get("type")
        if gtype == "FeatureCollection":
            return [shape(f["geometry"]) for f in obj.get("features", []) if f.get("geometry")]
        if gtype == "Feature":
            return [shape(obj["geometry"])] if obj.get("geometry") else []
        # bare geometry
        return [shape(obj)]

    @staticmethod
    def _normalize_polygons(geoms: List) -> List[Polygon]:
        """Fix invalid geometries (buffer(0)) and explode to a flat polygon list."""
        polygons: List[Polygon] = []
        for geom in geoms:
            if not geom.is_valid:
                geom = geom.buffer(0)
            if geom.geom_type == "Polygon":
                polygons.append(geom)
            elif geom.geom_type == "MultiPolygon":
                polygons.extend(list(geom.geoms))
            else:
                raise ValueError(f"Unsupported geometry type: {geom.geom_type}")
        return polygons

    # Kept for naming parity with the original API.
    def extract_all_polygons(self, geoms: List) -> List[Polygon]:
        return self._normalize_polygons(geoms)

    # --- area + tiling (faithful to the original algorithm) ------------------

    def calculate_polygon_area_sqm(self, polygon: Polygon) -> float:
        """Calculate polygon area in square meters using a UTM projection.

        Identical projection choice to the original geopandas code; using pyproj
        directly yields the same area (geopandas delegates to pyproj).
        """
        centroid = polygon.centroid
        lon, lat = centroid.x, centroid.y
        utm_zone = int((lon + 180) / 6) + 1
        hemisphere = "north" if lat >= 0 else "south"
        utm_crs = f"+proj=utm +zone={utm_zone} +{hemisphere} +ellps=WGS84"
        transformer = Transformer.from_crs("EPSG:4326", utm_crs, always_xy=True)
        projected = shapely.ops.transform(transformer.transform, polygon)
        return projected.area

    def tile_polygon(
        self, polygon: Polygon, polygon_id: int = 0, verbose: bool = False
    ) -> List[Tuple[Polygon, int]]:
        """Cut ``polygon`` into tiles no larger than ``max_tile_side_m`` on a side.

        A polygon that already fits is one tile. Otherwise a fixed grid anchored at the
        polygon's south-west bbox corner is laid over it, with lon/lat steps worked out
        from metres so no cell exceeds ``max_tile_side_m`` anywhere in the bbox (the
        longitude step uses the equator-most edge, where a degree is widest; the
        latitude step the pole-most edge). Grid cells are lon/lat-aligned on purpose:
        a polygon clipped to a cell has a lon/lat bbox inside that cell, and the bbox
        is what the API's limit appears to measure.

        The polygon is simplified once *before* cutting (vertex removal only), so
        a polygon's tiles share exact cut lines: no gaps or double-billed overlaps.
        """
        side = self.max_tile_side_m
        simplified = polygon.simplify(SIMPLIFY_TOLERANCE_DEG, preserve_topology=True)
        if not simplified.is_empty and simplified.geom_type == "Polygon":
            polygon = simplified
        pieces: List[Polygon] = []
        if self.bbox_max_side_m(polygon) <= side:
            pieces = [polygon]
        else:
            minx, miny, maxx, maxy = polygon.bounds
            step_x, step_y = self._grid_steps_deg(polygon.bounds, side)
            n_cols = max(1, int(math.ceil((maxx - minx) / step_x)))
            n_rows = max(1, int(math.ceil((maxy - miny) / step_y)))
            for i in range(n_rows):
                for j in range(n_cols):
                    cell = box(
                        minx + j * step_x,
                        miny + i * step_y,
                        min(minx + (j + 1) * step_x, maxx),
                        min(miny + (i + 1) * step_y, maxy),
                    )
                    if not cell.intersects(polygon):
                        continue
                    clipped = cell.intersection(polygon)
                    pieces.extend(
                        g for g in getattr(clipped, "geoms", [clipped]) if g.geom_type == "Polygon"
                    )

        tiles: List[Tuple[Polygon, int]] = []
        for piece in pieces:
            if piece.is_empty or piece.geom_type != "Polygon" or piece.area == 0:
                continue
            if len(piece.exterior.coords) < 4:
                continue
            # Safety net: the grid already guarantees this, but never send an oversized tile.
            tiles.extend((t, polygon_id) for t in self._split_to_side_limit(piece, side))

        if verbose:
            area_sqm = self.calculate_polygon_area_sqm(polygon)
            print(f"  Polygon {polygon_id}: {area_sqm:.0f} sqm -> {len(tiles)} tiles")
        return tiles

    @staticmethod
    def _grid_steps_deg(bounds: Tuple[float, float, float, float], side_m: float) -> Tuple[float, float]:
        """(lon_step, lat_step) in degrees so a cell is <= ``side_m`` anywhere in ``bounds``."""
        minx, miny, maxx, maxy = bounds
        # Longitude degrees are widest at the latitude nearest the equator.
        lat_eq = 0.0 if miny <= 0 <= maxy else min((miny, maxy), key=abs)
        # Measured over a short span: a 1-degree geodesic bows poleward and under-reads.
        m_per_deg_lon = _GEOD.inv(0.0, lat_eq, 0.01, lat_eq)[2] / 0.01
        # Latitude degrees are longest at the latitude nearest a pole.
        lat_pole = max((miny, maxy), key=abs)
        lo, hi = max(lat_pole - 0.005, -90.0), min(lat_pole + 0.005, 90.0)
        m_per_deg_lat = _GEOD.inv(0.0, lo, 0.0, hi)[2] / (hi - lo)
        # A hair under side_m, so float noise can't push edge cells over the limit.
        side_m *= 1 - 1e-6
        return side_m / m_per_deg_lon, side_m / m_per_deg_lat

    @staticmethod
    def bbox_max_side_m(polygon: Polygon) -> float:
        """Longest side (metres, geodesic) of the polygon's lon/lat bounding box.

        Width is measured along the bbox edge nearest the equator (where it is widest).
        """
        minx, miny, maxx, maxy = polygon.bounds
        lat_eq = 0.0 if miny <= 0 <= maxy else min((miny, maxy), key=abs)
        width = _GEOD.inv(minx, lat_eq, maxx, lat_eq)[2]
        height = _GEOD.inv(minx, miny, minx, maxy)[2]
        return max(width, height)

    @staticmethod
    def _split_quarters(polygon: Polygon) -> List[Polygon]:
        """Split the polygon's hole-free shell into the pieces inside its 4 bbox quadrants.

        Only the exterior ring is sent to the API, so the shell is what is billed; splitting
        the shell keeps that independent of where the cuts fall.
        """
        shell = Polygon(polygon.exterior)
        if not shell.is_valid:
            shell = shell.buffer(0)
        minx, miny, maxx, maxy = shell.bounds
        midx, midy = (minx + maxx) / 2, (miny + maxy) / 2
        pieces: List[Polygon] = []
        for cell in (
            box(minx, miny, midx, midy), box(midx, miny, maxx, midy),
            box(minx, midy, midx, maxy), box(midx, midy, maxx, maxy),
        ):
            part = shell.intersection(cell)
            pieces.extend(
                p for p in getattr(part, "geoms", [part])
                if p.geom_type == "Polygon" and not p.is_empty and p.area > 0
                and len(p.exterior.coords) >= 4
            )
        return pieces

    @classmethod
    def _split_to_side_limit(cls, polygon: Polygon, max_side_m: float) -> List[Polygon]:
        """Quarter ``polygon`` until every piece's bbox side is <= ``max_side_m``."""
        if cls.bbox_max_side_m(polygon) <= max_side_m:
            return [polygon]
        out: List[Polygon] = []
        for piece in cls._split_quarters(polygon):
            out.extend(cls._split_to_side_limit(piece, max_side_m))
        return out

    def deduplicate_tiles(
        self, tiles_with_ids: List[Tuple[Polygon, int]]
    ) -> Tuple[List[Polygon], Dict[int, List[int]]]:
        """Deduplicate tiles based on geometry (WKT)."""
        unique_tiles: List[Polygon] = []
        tile_to_sources: Dict[int, List[int]] = {}
        seen_wkts: Dict[str, int] = {}

        for tile, source_id in tiles_with_ids:
            wkt = tile.wkt
            if wkt not in seen_wkts:
                tile_idx = len(unique_tiles)
                seen_wkts[wkt] = tile_idx
                unique_tiles.append(tile)
                tile_to_sources[tile_idx] = [source_id]
            else:
                tile_idx = seen_wkts[wkt]
                if source_id not in tile_to_sources[tile_idx]:
                    tile_to_sources[tile_idx].append(source_id)

        return unique_tiles, tile_to_sources

    def generate_tiles(
        self, geometry: Dict
    ) -> Tuple[List[Polygon], Dict[int, List[int]], List[Polygon]]:
        """Read + tile + deduplicate an in-memory geometry.

        Returns (unique_tiles, tile_to_sources, source_polygons). Pure-local — makes
        no API calls — so the UI can show the tile/call count before charging time.
        """
        polygons = self.polygons_from_geometry(geometry)
        tiles_with_ids: List[Tuple[Polygon, int]] = []
        for idx, polygon in enumerate(polygons):
            tiles_with_ids.extend(self.tile_polygon(polygon, polygon_id=idx))
        unique_tiles, tile_to_sources = self.deduplicate_tiles(tiles_with_ids)
        return unique_tiles, tile_to_sources, polygons

    # --- API ----------------------------------------------------------------

    def polygon_to_api_string(self, polygon: Polygon) -> str:
        """Convert polygon to the Nearmap tx/poly coordinate string (lon,lat,...)."""
        if not polygon.is_valid:
            polygon = polygon.buffer(0)
        coords = list(polygon.exterior.coords)
        coord_pairs = [f"{coord[0]},{coord[1]}" for coord in coords]
        if len(coord_pairs) < 4:
            raise ValueError("Polygon must have at least 3 points plus closing point")
        return ",".join(coord_pairs)

    def get_coverage_for_tile(
        self,
        tile: Polygon,
        resources: str,
        tile_idx: int,
        preview: bool = True,
        since: Optional[str] = None,
        until: Optional[str] = None,
        dates: str = "single",
    ) -> Dict:
        """Get coverage information for a single tile via GET /coverage/v2/tx/poly."""
        poly_string = self.polygon_to_api_string(tile)
        url = f"{self.base_url}/coverage/v2/tx/poly/{poly_string}"
        params = {
            # The API rejects spaces in the resources param; the UI joins with ", ".
            "resources": resources.replace(" ", ""),
            "dates": dates,
            "preview": "true" if preview else "false",
            "apikey": self.api_key,
        }
        if since:
            params["since"] = since
        if until:
            params["until"] = until

        response = self.session.get(url, params=params)
        response.raise_for_status()
        return response.json()

    @staticmethod
    def _retry_delay(response, attempt: int, base: float = 0.5, cap: float = 30.0) -> float:
        """Backoff seconds for a rate-limited call: honour ``Retry-After`` else exp."""
        retry_after = response.headers.get("Retry-After") if response is not None else None
        if retry_after is not None:
            try:
                return min(float(retry_after), cap)
            except (TypeError, ValueError):
                pass  # non-numeric (HTTP-date) Retry-After -> fall back to exponential
        return min(base * (2 ** attempt), cap)

    def _get_coverage_with_retry(
        self,
        tile: Polygon,
        resources: str,
        idx: int,
        preview: bool = True,
        since: Optional[str] = None,
        until: Optional[str] = None,
        dates: str = "single",
        max_retries: int = 4,
    ) -> Dict:
        """``get_coverage_for_tile`` with bounded retry on 429 (rate limit) only.

        Other failures (404, 5xx, timeouts) propagate so the caller can classify them
        as no_coverage / errored exactly as before.
        """
        attempt = 0
        while True:
            try:
                return self.get_coverage_for_tile(
                    tile, resources, idx, preview=preview, since=since, until=until, dates=dates
                )
            except requests.exceptions.HTTPError as e:
                rate_limited = e.response is not None and e.response.status_code == 429
                if rate_limited and attempt < max_retries:
                    time.sleep(self._retry_delay(e.response, attempt))
                    attempt += 1
                    continue
                raise

    def _fetch_tile_record(
        self,
        idx: int,
        tile: Polygon,
        tile_to_sources: Dict[int, List[int]],
        resources: str,
        preview: bool = True,
        since: Optional[str] = None,
        until: Optional[str] = None,
        dates: str = "single",
        max_retries: int = 4,
    ) -> Dict:
        """Fetch one tile and build its record. Pure per-tile (safe to run in a thread).

        Always returns a record with a ``status`` (covered/no_coverage/errored) and the
        tile geometry — never raises — so the orchestrator can collect results uniformly.
        """
        record: Dict = {
            "tile_id": idx,
            "source_polygons": tile_to_sources.get(idx, []),
            "geometry": mapping(tile),
            # Only the exterior ring is sent (holes are billed), so report the shell's area.
            "area_sqm": self.calculate_polygon_area_sqm(Polygon(tile.exterior)),
        }
        record.update(self._price_polygon(
            tile, resources, idx,
            preview=preview, since=since, until=until, dates=dates, max_retries=max_retries,
        ))
        return record

    def _price_polygon(
        self,
        polygon: Polygon,
        resources: str,
        idx: int,
        depth: int = 0,
        **call_kw,
    ) -> Dict:
        """Price one polygon -> ``{status, coverage, error?, subtiles?}``. Never raises.

        A ``400 INVALID_AREA`` (polygon too large for the API) is split into quarters and
        each part priced, up to ``INVALID_AREA_MAX_DEPTH`` levels. The parts are rolled up
        into one result: ``coverage`` carries the summed ``costOfTransaction`` and the
        merged surveys, and ``subtiles`` keeps each part's own result.
        """
        try:
            coverage = self._get_coverage_with_retry(polygon, resources, idx, **call_kw)
            return {"status": "covered", "coverage": coverage}
        except requests.exceptions.HTTPError as e:
            resp = e.response
            # 404 = no surveys for this tile -> genuinely $0, not an undercount.
            if resp is not None and resp.status_code == 404:
                return {"status": "no_coverage", "coverage": None}
            if resp is not None:
                body = " ".join((resp.text or "").split())[:300]
                if (
                    resp.status_code == 400
                    and "INVALID_AREA" in body.upper()
                    and depth < INVALID_AREA_MAX_DEPTH
                ):
                    parts = self._split_quarters(polygon)
                    if parts:
                        return self._combine_parts(
                            [
                                dict(
                                    self._price_polygon(q, resources, idx, depth + 1, **call_kw),
                                    geometry=mapping(q),
                                    area_sqm=self.calculate_polygon_area_sqm(q),
                                )
                                for q in parts
                            ]
                        )
                error = f"HTTP {resp.status_code} {body}".strip()
            else:
                error = f"{type(e).__name__}: {e}"
            return {"status": "errored", "coverage": None, "error": error}
        except Exception as e:
            return {"status": "errored", "coverage": None, "error": f"{type(e).__name__}: {e}"}

    @staticmethod
    def _combine_parts(parts: List[Dict]) -> Dict:
        """Roll the priced quarters of a split tile up into one tile result."""
        covered = [p for p in parts if p["status"] == "covered"]
        errored = [p for p in parts if p["status"] == "errored"]
        result: Dict = {"coverage": None, "subtiles": parts}
        if covered:
            surveys: List[Dict] = []
            seen = set()
            for p in covered:
                for sv in (p["coverage"] or {}).get("surveys") or []:
                    key = sv.get("id") or json.dumps(sv, sort_keys=True)
                    if key not in seen:
                        seen.add(key)
                        surveys.append(sv)
            result["coverage"] = {
                "costOfTransaction": sum(
                    (p["coverage"] or {}).get("costOfTransaction", 0) for p in covered
                ),
                "surveys": surveys,
                "split_into_parts": len(parts),
            }
        if errored:
            # Covered parts still count, so the total stays a (tighter) lower bound.
            result["status"] = "errored"
            result["error"] = (
                f"split into {len(parts)} parts after INVALID_AREA; {len(errored)} errored: "
                f"{errored[0].get('error')}"
            )
        else:
            result["status"] = "covered" if covered else "no_coverage"
        return result

    def plan_coverage_for_tiles(
        self,
        unique_tiles: List[Polygon],
        tile_to_sources: Dict[int, List[int]],
        resources: str,
        preview: bool = True,
        since: Optional[str] = None,
        until: Optional[str] = None,
        dates: str = "single",
        sleep: float = 0.5,
        progress_cb: Optional[Callable[[int, int, int, int], None]] = None,
        max_workers: int = DEFAULT_MAX_WORKERS,
        max_retries: int = 4,
    ) -> Dict:
        """Query coverage for pre-tiled polygons and build a coverage plan.

        Per-tile outcomes are tracked separately:
        - covered: the call returned a cost (added to the total).
        - no_coverage: HTTP 404 SURVEYS_NOT_FOUND (ocean / outside coverage or the
          date window). Nearmap charges nothing for these, so a 0 here is the CORRECT
          price — NOT an undercount.
        - errored: any other failure (timeout, 5xx, complex-polygon 400, ...). 429
          rate-limits are retried with backoff first and only errored if still failing.
          Errored tiles contribute 0 but *might* hide real cost, so the caller should
          treat the total as a lower bound when errored > 0.

        Tiles are fetched concurrently with up to ``max_workers`` threads (set 1 for the
        old sequential behaviour). Regardless of completion order, ``plan["tiles"]`` is
        returned in tile_id order and ``first_error`` is the lowest-tile_id error, so the
        result is deterministic. ``progress_cb(done, total, total_cost, skipped)`` is
        called once per completed tile (from the consuming thread, so it is thread-safe).
        """
        total = len(unique_tiles)
        records: List[Optional[Dict]] = [None] * total
        total_cost = 0
        skipped = 0

        def fetch(idx: int) -> Dict:
            return self._fetch_tile_record(
                idx, unique_tiles[idx], tile_to_sources, resources,
                preview=preview, since=since, until=until, dates=dates, max_retries=max_retries,
            )

        def account(record: Dict) -> None:
            # Runs only on the consuming (main) thread, so these mutations are safe.
            nonlocal total_cost, skipped
            records[record["tile_id"]] = record
            total_cost += (record.get("coverage") or {}).get("costOfTransaction", 0)
            if record["status"] != "covered":
                skipped += 1

        if max_workers and max_workers > 1 and total > 1:
            with ThreadPoolExecutor(max_workers=min(max_workers, total)) as ex:
                futures = [ex.submit(fetch, idx) for idx in range(total)]
                done = 0
                for fut in as_completed(futures):
                    account(fut.result())
                    done += 1
                    if progress_cb:
                        progress_cb(done, total, total_cost, skipped)
        else:
            for idx in range(total):
                account(fetch(idx))
                if progress_cb:
                    progress_cb(idx + 1, total, total_cost, skipped)
                if sleep:
                    time.sleep(sleep)

        tile_coverage_data = [r for r in records if r is not None]  # in tile_id order
        covered = sum(1 for r in tile_coverage_data if r["status"] == "covered")
        no_coverage = sum(1 for r in tile_coverage_data if r["status"] == "no_coverage")
        errored = sum(1 for r in tile_coverage_data if r["status"] == "errored")
        # Deterministic "first" error = the lowest-tile_id error, independent of order.
        first_error = next(
            (r["error"] for r in tile_coverage_data if r["status"] == "errored" and r.get("error")),
            None,
        )

        coverage_plan = {
            "metadata": {
                "preview_mode": preview,
                "resources": resources,
                "max_tile_side_m": self.max_tile_side_m,
                "date_filter_since": since,
                "date_filter_until": until,
                "date_filter_mode": dates,
            },
            "summary": {
                "unique_tiles": total,
                "tiles_with_coverage": covered,
                "tiles_no_coverage": no_coverage,
                "tiles_errored": errored,
                "first_error": first_error,
                "total_estimated_cost_credits": total_cost,
            },
            "tiles": tile_coverage_data,
        }
        return coverage_plan

    def plan_coverage(
        self,
        geometry_file: str,
        resources: str,
        preview: bool = True,
        since: Optional[str] = None,
        until: Optional[str] = None,
        dates: str = "single",
        sleep: float = 0.5,
        progress_cb: Optional[Callable[[int, int, int, int], None]] = None,
    ) -> Dict:
        """Plan coverage for a GeoJSON file (used by the live validation script)."""
        polygons = self.read_polygons_from_file(geometry_file)
        tiles_with_ids: List[Tuple[Polygon, int]] = []
        for idx, polygon in enumerate(polygons):
            tiles_with_ids.extend(self.tile_polygon(polygon, polygon_id=idx))
        unique_tiles, tile_to_sources = self.deduplicate_tiles(tiles_with_ids)
        plan = self.plan_coverage_for_tiles(
            unique_tiles, tile_to_sources, resources,
            preview=preview, since=since, until=until, dates=dates,
            sleep=sleep, progress_cb=progress_cb,
        )
        plan["metadata"]["geometry_file"] = str(geometry_file)
        plan["metadata"]["input_features"] = len(polygons)
        return plan


def sum_plan_cost(plan: Dict) -> int:
    """Sum costOfTransaction across a coverage plan's tiles.

    Shared by the live estimator and the offline validation so the aggregation
    logic is tested against the cached plans without any API calls.
    """
    # Skipped tiles (no_coverage / errored) now carry coverage=None; treat as 0.
    return sum((t.get("coverage") or {}).get("costOfTransaction", 0) for t in plan.get("tiles", []))


class DataFetcher:
    """Download AI features using transaction tokens from a coverage plan.

    Faithful copy from ``../nearmap/utils/aipack_transaction.py`` (no GDAL deps).
    Unused by the cost estimator UI (which only previews cost), kept for fidelity.
    Requires a coverage plan created with preview=False.
    """

    def __init__(self, api_key: str):
        self.api_key = api_key
        self.base_url = "https://api.nearmap.com"
        self.session = requests.Session()
        self.session.headers.update({"Authorization": f"Bearer {api_key}"})

    def download_tile_features(
        self,
        ai_resource_id: str,
        transaction_token: str,
        output_file: str,
        tile_idx: int,
    ) -> Dict:
        """Download AI features for a single tile."""
        url = f"{self.base_url}/ai/features/v4/tx/surveyresources/{ai_resource_id}/features.json"
        params = {"transactionToken": transaction_token}
        response = self.session.get(url, params=params)
        response.raise_for_status()
        data = response.json()
        with open(output_file, "w") as f:
            json.dump(data, f, indent=2)
        feature_count = len(data.get("features", []))
        return {"feature_count": feature_count, "output_file": str(output_file)}

    def execute_coverage_plan(
        self, coverage_plan: Dict, output_dir: str, output_file: Optional[str] = None
    ) -> Dict:
        """Execute coverage plan and download all data using transaction tokens."""
        metadata = coverage_plan.get("metadata", {})
        if metadata.get("preview_mode", True):
            raise ValueError("Plan created in preview mode. Re-run with preview=False.")

        output_path = Path(output_dir)
        output_path.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

        tile_files: List[str] = []
        download_results: List[Dict] = []

        for tile_data in coverage_plan["tiles"]:
            tile_idx = tile_data["tile_id"]
            coverage = tile_data.get("coverage") or {}  # skipped tiles carry None now
            if not coverage.get("surveys"):
                continue
            transaction_token = coverage.get("transactionToken")
            survey = coverage["surveys"][0]
            ai_resource_id = survey.get("aiResourceId")
            if not ai_resource_id or not transaction_token:
                continue
            try:
                tile_output = output_path / f"tile_{tile_idx}_{timestamp}.json"
                result = self.download_tile_features(
                    ai_resource_id, transaction_token, str(tile_output), tile_idx
                )
                tile_files.append(str(tile_output))
                download_results.append(result)
                time.sleep(1)
            except Exception as e:
                print(f"  Tile {tile_idx + 1}: Failed - {e}")
                continue

        merged_file = None
        if output_file and tile_files:
            merged_file = self.merge_tile_features(tile_files, output_file)

        return {
            "plan_metadata": coverage_plan["metadata"],
            "execution": {
                "timestamp": datetime.now().isoformat(),
                "tiles_attempted": len(coverage_plan["tiles"]),
                "tiles_downloaded": len(tile_files),
            },
            "files": {"tile_files": tile_files, "merged_file": merged_file},
        }

    def merge_tile_features(self, tile_files: List[str], output_file: str) -> str:
        """Merge multiple tile feature files into a single GeoJSON."""
        all_features: List[Dict] = []
        for file_path in tile_files:
            try:
                with open(file_path, "r") as f:
                    data = json.load(f)
                for feature in data.get("features", []):
                    geojson_feature = {
                        "type": "Feature",
                        "geometry": feature.get("geometry"),
                        "properties": {
                            "id": feature.get("id"),
                            "classId": feature.get("classId"),
                            "description": feature.get("description", "Unknown"),
                            "confidence": feature.get("confidence"),
                            "fidelity": feature.get("fidelity"),
                            "areaSqm": feature.get("areaSqm"),
                            "areaSqft": feature.get("areaSqft"),
                            "surveyDate": feature.get("surveyDate"),
                            "meshDate": feature.get("meshDate"),
                        },
                    }
                    if feature.get("attributes"):
                        for attr in feature["attributes"]:
                            geojson_feature["properties"].update(attr)
                    all_features.append(geojson_feature)
            except Exception as e:
                print(f"  Error reading {file_path}: {e}")

        combined_geojson = {
            "type": "FeatureCollection",
            "metadata": {
                "source": "Nearmap AI Features",
                "tile_count": len(tile_files),
                "feature_count": len(all_features),
            },
            "features": all_features,
        }
        output_path = Path(output_file)
        with open(output_path, "w") as f:
            json.dump(combined_geojson, f, indent=2)
        return str(output_path)
