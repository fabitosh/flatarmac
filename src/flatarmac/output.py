"""Turn suggestions into full run geometries: GeoJSON for the map, GPX for watches."""

import itertools
import json
from pathlib import Path
from xml.sax.saxutils import escape

import geopandas as gpd
import numpy as np
import shapely
from pyproj import Transformer
from shapely.ops import substring

from flatarmac.config import LV95, WGS84
from flatarmac.costs import score_0_100
from flatarmac.planner import Planner, Request, Suggestion

TO_WGS84 = Transformer.from_crs(LV95, WGS84, always_xy=True)


def _path_line(planner: Planner, nodes: list[int]) -> shapely.LineString | None:
    """Oriented 3D line along the cheapest edges between consecutive nodes."""
    if len(nodes) < 2:
        return None
    edges = planner.edges
    by_pair = planner.edge_by_pair
    parts = []
    for a, b in itertools.pairwise(nodes):
        edge = by_pair[(a, b)]
        coords = shapely.get_coordinates(edges.geometry.iloc[edge], include_z=True)
        coords = coords if edges["u"].iloc[edge] == a else coords[::-1]
        parts.append(coords if not parts else coords[1:])
    return shapely.LineString(np.vstack(parts))


def _legs(line: shapely.LineString, closed: bool, start: float, total: float):
    """Positions along `line` for running `total` metres from `start`: back and forth for an
    out-and-back stretch, round and round for a closed ring. Yields (from, to) pairs."""
    length = line.length
    position, remaining = start, total
    direction = 1
    while remaining > 1e-6:
        if closed:
            step = min(length - position, remaining)
            yield position, position + step
            position, remaining = (position + step) % length, remaining - step
        else:
            target = length if direction > 0 else 0.0
            step = min(abs(target - position), remaining)
            end = position + direction * step
            yield position, end
            position, remaining = end, remaining - step
            if position in (0.0, length):
                direction = -direction


def main_block_line(s: Suggestion, planner: Planner, main_m: float) -> shapely.LineString:
    access = planner.nodes.geometry.iloc[s.access_node]
    closed = s.kind != "out_and_back"
    start = s.main_line.project(access)
    legs = list(_legs(s.main_line, closed, start, main_m))
    if not closed and abs(legs[-1][1] - start) > 1:
        # Jog back to the access point along the stretch, where the cool-down starts.
        legs.append((legs[-1][1], start))
    coords = []
    for a, b in legs:
        piece = substring(s.main_line, a, b) if a <= b else substring(s.main_line, b, a).reverse()
        part = shapely.get_coordinates(piece, include_z=True)
        coords.append(part if not coords else part[1:])
    coords = np.vstack(coords)
    if access.distance(s.main_line) > 1:
        # Tracks: connector from the network node onto the track and back.
        connector = np.array([[access.x, access.y, coords[0, 2]]])
        coords = np.vstack([connector, coords, connector])
    return shapely.LineString(coords)


def _split(line: shapely.LineString | None, at_m: float):
    """(first part, rest) of a line at a distance; parts that would be empty are None."""
    if line is None:
        return None, None
    at_m = min(max(at_m, 0.0), line.length)
    head = substring(line, 0, at_m) if at_m > 1 else None
    tail = substring(line, at_m, line.length) if line.length - at_m > 1 else None
    return head, tail


MAIN_LEGS = ("approach", "main", "return")


def full_run(s: Suggestion, planner: Planner, block_m: float) -> dict[str, shapely.LineString]:
    """Legs in running order. `approach` / `return` are the parts of the way to and from the block
    that belong to the main block because the block is beyond warm-up / cool-down reach."""
    to_block = _path_line(planner, s.warmup_nodes)
    from_block = _path_line(planner, s.cooldown_nodes)
    warmup, approach = _split(to_block, (to_block.length if to_block else 0) - s.approach_m)
    back, cooldown = _split(from_block, s.return_m)
    legs = {
        "warmup": warmup,
        "approach": approach,
        "main": main_block_line(s, planner, block_m),
        "return": back,
        "cooldown": cooldown,
    }
    return {k: v for k, v in legs.items() if v is not None}


def route_score(s: Suggestion, req: Request) -> float:
    """0-100 display score from the ranking penalty spread over the whole run. Every suggestion
    covers the same total distance, so this keeps the ranking order."""
    return float(score_0_100(s.score / (req.total_m / 1000)))


def ascent_m(lines) -> float:
    """Metres climbed along lines (TLM Z follows bridges and underpasses)."""
    return float(
        sum(
            np.clip(np.diff(shapely.get_coordinates(line, include_z=True)[:, 2]), 0, None).sum()
            for line in lines
        )
    )


def _to_wgs84(line: shapely.LineString) -> shapely.LineString:
    coords = shapely.get_coordinates(line, include_z=True)
    lon, lat = TO_WGS84.transform(coords[:, 0], coords[:, 1])
    return shapely.LineString(np.column_stack([lon, lat, coords[:, 2]]))


def write(
    suggestions: list[Suggestion], planner: Planner, req: Request, out_dir: Path, name: str
) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    rows = []
    for rank, s in enumerate(suggestions, start=1):
        # Warm-up / cool-down not covered by the way there and back is run easy on the block.
        easy_on_block_m = s.easy_on_block_m
        laps_m = s.laps * s.lap_m
        legs = full_run(s, planner, laps_m + easy_on_block_m)
        main_legs = [legs[k] for k in MAIN_LEGS if k in legs]
        climb_m = ascent_m(main_legs)
        main_km = sum(line.length for line in main_legs) / 1000
        props = {
            "rank": rank,
            "kind": s.kind,
            "name": s.name,
            "lap_m": round(s.lap_m),
            "laps": round(s.laps, 1),
            "climb_m": round(climb_m),
            "climb_m_per_km": round(climb_m / main_km, 1) if main_km else 0.0,
            "warmup_m": round(s.warmup_m),
            "cooldown_m": round(s.cooldown_m),
            "on_the_way_m": round(s.approach_m + s.return_m),
            # Extra easy minutes to reach the block (flat-equivalent metres at easy pace).
            "longer_warmup_min": round(s.warmup_extension_m * req.easy_pace_s_per_km / 60000, 1),
            "longer_cooldown_min": round(
                s.cooldown_extension_m * req.easy_pace_s_per_km / 60000, 1
            ),
            "easy_on_block_m": round(easy_on_block_m),
            "total_m": round(s.warmup_m + s.cooldown_m + laps_m + easy_on_block_m),
            "score": round(route_score(s, req)),
            "penalty_s": round(s.score, 1),
        }
        for leg, line in legs.items():
            rows.append({**props, "leg": leg, "geometry": line})
        _write_gpx(out_dir / f"{name}_{rank}.gpx", f"{name} #{rank}: {s.name}", legs)

    path = out_dir / f"{name}.geojson"
    if rows:
        frame = gpd.GeoDataFrame(rows, crs=LV95).to_crs(WGS84)
        frame.to_file(path, driver="GeoJSON", COORDINATE_PRECISION=6)
    else:
        path.write_text(json.dumps({"type": "FeatureCollection", "features": []}))
    (out_dir / "index.json").write_text(
        json.dumps(sorted(p.stem for p in out_dir.glob("*.geojson")))
    )
    return path


def _write_gpx(path: Path, title: str, legs: dict[str, shapely.LineString]) -> None:
    points = []
    for line in legs.values():
        for lon, lat, ele in shapely.get_coordinates(_to_wgs84(line), include_z=True):
            points.append(f'<trkpt lat="{lat:.6f}" lon="{lon:.6f}"><ele>{ele:.1f}</ele></trkpt>')
    path.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<gpx version="1.1" creator="flatarmac" xmlns="http://www.topografix.com/GPX/1/1">\n'
        f"<trk><name>{escape(title)}</name><trkseg>\n"
        + "\n".join(points)
        + "\n</trkseg></trk>\n</gpx>\n"
    )
