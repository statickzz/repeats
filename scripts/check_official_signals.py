#!/usr/bin/env python3
"""Compare the graphs' traffic lights and signal-free routes with official open data.

Official sources, resolved through the data.gouv.fr API and checked against their publisher:
  - Paris: "Signalisation lumineuse tricolore" (Ville de Paris, Direction de la Voirie et des
    Déplacements, ODbL), an inventory of traffic-light lamps on their supports.
  - Bordeaux: "Carrefour à feux" (Bordeaux Métropole, Licence Ouverte), one point per
    signalised intersection.
Commune boundaries from geo.api.gouv.fr define the area each official dataset covers.

Three checks per city:
  1. Coverage. Official signalised intersections with a graph junction flagged `signal` nearby,
     and graph signal junctions with official signal equipment nearby.
  2. Routes. Official signalised intersections near the showcased and sampled routes, near the
     points where those routes cross a mapped road, and near the classic shortest-path routes
     the long-run planner compares against.
  3. Bottlenecks. Official signals near the traffic lights ranked by Graph X-Ray.

Usage:
  .venv/bin/python -I scripts/check_official_signals.py [--repo DIR] [--data DIR] [--out FILE]
      [--refresh] [--cities paris,bordeaux]

Downloads go to cache/official/ by default and are read as data only. --repo selects the
checkout to test: its src/ is imported and its data/*.rl stores are opened read-only.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import re
import sys
import time
import urllib.request
from collections import Counter, defaultdict
from pathlib import Path

DATAGOUV_API = "https://www.data.gouv.fr/api/1/datasets/{slug}/"
GEO_API = "https://geo.api.gouv.fr"
USER_AGENT = "repeats-official-signal-check/1.0"
EARTH_R = 6371008.8

COVERAGE_M = (15, 25, 40)
ROUTE_M = (10, 15, 25)
CROSSING_M = (10, 15, 25, 40)
BOTTLENECK_M = 25
CLUSTER_M = 30
SAMPLE_POINTS = 90

# Lamp regimes that show red/amber/green to vehicles or walk/wait to pedestrians. Supports that
# only carry tram and bus bars (R17), lit warning signs (A13b), R24/R25 aspects or lit bollards
# are not counted as traffic signals.
PARIS_SIGNAL_REGIMES = {"REGIME ROUGE", "REGIME JAUNE", "REGIME VERT", "REGIME ATTENDEZ", "REGIME PASSEZ"}
PARIS_PEDESTRIAN_REGIMES = {"REGIME ATTENDEZ", "REGIME PASSEZ"}
PARIS_CARREFOUR_ID = re.compile(r"^\s*(?:CR\s*)?(\d+)\b")

CITIES = {
    "paris": {
        "slug": "signalisation-lumineuse-tricolore",
        "organization": "Ville de Paris",
        "export": "csv",
        "boundary": f"{GEO_API}/communes/75056?format=geojson&geometry=contour&fields=nom,code",
        "showcase": [
            ("Jardin du Luxembourg", "long", 5000),
            ("Champ de Mars", "intervals", 941),
            ("Parc des Buttes-Chaumont", "hills", 900),
        ],
    },
    "bordeaux": {
        "slug": "carrefour-a-feux-1",
        "organization": "Bordeaux Métropole",
        "export": "geojson",
        "boundary": f"{GEO_API}/communes?codeEpci=243300316&format=geojson&geometry=contour&fields=nom,code",
        "showcase": [
            ("Parc du Mirail", "hills", 900),
            ("Quai des Chartrons", "intervals", 1333),
            ("Quinconces", "long", 5000),
        ],
    },
}
INTERVAL_LENGTHS = (941, 1333)
LONG_RUN_M = 5000

ROUTE_JUNCTIONS = """
UNWIND $ids AS id MATCH (j:Junction {id: id})
RETURN j.id AS id, j.loc.latitude AS lat, j.loc.longitude AS lon, j.signal AS signal, j.stop AS stop,
       j.crossing AS crossing, j.major AS major, j.cardeg AS cardeg, j.xtype AS xtype, j.barrier AS barrier"""


def http_get(url: str, timeout: int = 900) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def fetch(url: str, path: Path, refresh: bool) -> Path:
    if refresh or not path.exists():
        path.write_bytes(http_get(url))
    return path


def resolve_dataset(city: str, cfg: dict, data_dir: Path, refresh: bool) -> dict:
    """Find the export URL through data.gouv.fr, confirm the publisher, and read the source portal's metadata."""
    meta = json.loads(fetch(DATAGOUV_API.format(slug=cfg["slug"]), data_dir / f"{city}_datagouv.json", refresh)
                      .read_text("utf-8"))
    org = (meta.get("organization") or {}).get("name", "")
    if org != cfg["organization"]:
        raise SystemExit(f"{cfg['slug']}: expected publisher {cfg['organization']!r}, data.gouv.fr says {org!r}")
    suffix = f"/exports/{cfg['export']}"
    resource = next(r for r in meta["resources"] if r["url"].split("?")[0].endswith(suffix))
    # Dropping the query string (use_labels=true) keeps machine field names in the CSV header.
    url = resource["url"].split("?")[0]
    portal = json.loads(fetch(url.split("/exports/")[0], data_dir / f"{city}_portal.json", refresh).read_text("utf-8"))
    pm = portal.get("metas", {}).get("default", {})
    path = fetch(url, data_dir / f"{city}_official.{cfg['export']}", refresh)
    return {
        "title": meta.get("title"),
        "page": meta.get("page"),
        "organization": org,
        "datagouv_license": meta.get("license"),
        "datagouv_last_update": meta.get("last_update"),
        "portal_publisher": pm.get("publisher"),
        "portal_license": pm.get("license"),
        "portal_modified": pm.get("modified"),
        "records": pm.get("records_count"),
        "download_url": url,
        "downloaded_bytes": path.stat().st_size,
        "path": str(path),
    }


class LocalProjection:
    """Equirectangular metres around a city centre; distance error stays far below 1% over 20 km."""

    def __init__(self, lat0: float, lon0: float):
        self.lat0, self.lon0 = lat0, lon0
        self.ky = math.radians(1) * EARTH_R
        self.kx = self.ky * math.cos(math.radians(lat0))

    def xy(self, lat: float, lon: float) -> tuple[float, float]:
        return (lon - self.lon0) * self.kx, (lat - self.lat0) * self.ky

    def latlon(self, x: float, y: float) -> tuple[float, float]:
        return self.lat0 + y / self.ky, self.lon0 + x / self.kx


class PointGrid:
    def __init__(self, pts: list[tuple[float, float]], cell: float = 50.0):
        self.pts, self.cell = pts, cell
        self.cells: dict[tuple[int, int], list[int]] = defaultdict(list)
        for k, (x, y) in enumerate(pts):
            self.cells[(int(x // cell), int(y // cell))].append(k)

    def in_box(self, x0: float, y0: float, x1: float, y1: float):
        c = self.cell
        for i in range(int(x0 // c), int(x1 // c) + 1):
            for j in range(int(y0 // c), int(y1 // c) + 1):
                yield from self.cells.get((i, j), ())

    def nearest(self, x: float, y: float, r: float) -> tuple[int, float] | None:
        best = None
        for k in self.in_box(x - r, y - r, x + r, y + r):
            d = math.dist((x, y), self.pts[k])
            if d <= r and (best is None or d < best[1]):
                best = (k, d)
        return best


def seg_dist(p, a, b) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    l2 = dx * dx + dy * dy
    t = 0.0 if l2 == 0 else max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / l2))
    return math.hypot(p[0] - a[0] - t * dx, p[1] - a[1] - t * dy)


def near_polyline(grid: PointGrid, line_xy: list[tuple[float, float]], r: float) -> dict[int, float]:
    """Grid point index -> distance to the polyline, for points within r metres."""
    out: dict[int, float] = {}
    if len(line_xy) == 1:
        line_xy = line_xy * 2
    for a, b in zip(line_xy, line_xy[1:]):
        box = (min(a[0], b[0]) - r, min(a[1], b[1]) - r, max(a[0], b[0]) + r, max(a[1], b[1]) + r)
        for k in grid.in_box(*box):
            d = seg_dist(grid.pts[k], a, b)
            if d <= r and d < out.get(k, math.inf):
                out[k] = d
    return out


def single_linkage(pts_xy: list[tuple[float, float]], r: float) -> list[int]:
    parent = list(range(len(pts_xy)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    grid = PointGrid(pts_xy, r)
    for i, (x, y) in enumerate(pts_xy):
        for k in grid.in_box(x - r, y - r, x + r, y + r):
            if k > i and math.dist((x, y), pts_xy[k]) <= r:
                parent[find(i)] = find(k)
    return [find(i) for i in range(len(pts_xy))]


class Area:
    """Union of non-overlapping polygons (with holes), tested with even-odd ray casting."""

    def __init__(self, geojson: dict, bbox: tuple[float, float, float, float]):
        feats = geojson["features"] if geojson.get("type") == "FeatureCollection" else [geojson]
        self.rings = []
        for f in feats:
            geom = f["geometry"]
            polys = geom["coordinates"] if geom["type"] == "MultiPolygon" else [geom["coordinates"]]
            for poly in polys:
                for ring in poly:
                    lons, lats = [p[0] for p in ring], [p[1] for p in ring]
                    self.rings.append(((min(lats), min(lons), max(lats), max(lons)), ring))
        self.bbox = bbox
        self.names = sorted(f["properties"].get("nom", "") for f in feats)

    def contains(self, lat: float, lon: float) -> bool:
        s, w, n, e = self.bbox
        if not (s <= lat <= n and w <= lon <= e):
            return False
        inside = False
        for (rs, rw, rn, re_), ring in self.rings:
            if not (rs <= lat <= rn and rw <= lon <= re_):
                continue
            j = len(ring) - 1
            for i in range(len(ring)):
                (x1, y1), (x2, y2) = ring[i], ring[j]
                if (y1 > lat) != (y2 > lat) and lon < (x2 - x1) * (lat - y1) / (y2 - y1) + x1:
                    inside = not inside
                j = i
        return inside


def load_paris(path: Path, proj: LocalProjection) -> tuple[list[dict], dict]:
    """Group signal supports into intersections by the carrefour number that starts `lib_voie`."""
    supports: dict[str, dict] = {}
    with path.open(encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f, delimiter=";"):
            s = supports.setdefault(row["cod_ouvrag"], {"rows": 0, "domains": set(), "regimes": set(), "row": row})
            s["rows"] += 1
            s["domains"].add(row["lib_domain"])
            s["regimes"].add(row["lib_regime"])
    excluded = Counter()
    kept = []
    for code, s in supports.items():
        if "Signalisation Tricolore" not in s["domains"]:
            excluded["complementary equipment only (lit bollards, taxi call points, lit signs)"] += 1
        elif not s["regimes"] & PARIS_SIGNAL_REGIMES:
            excluded["no vehicle or pedestrian signal head (tram/bus bars, A13b signs, R24/R25 only)"] += 1
        else:
            row = s["row"]
            lat, lon = map(float, row["geo_point_2d"].split(","))
            m = PARIS_CARREFOUR_ID.match(row["lib_voie"]) if row["lib_voiedo"] == "CARREFOURS" else None
            kept.append({"code": code, "lat": lat, "lon": lon, "carrefour": m.group(1) if m else None,
                         "name": row["lib_voie"], "ped": bool(s["regimes"] & PARIS_PEDESTRIAN_REGIMES)})
    groups: dict[str, list[dict]] = defaultdict(list)
    loose = [s for s in kept if s["carrefour"] is None]
    for s in kept:
        if s["carrefour"] is not None:
            groups[f"carrefour {s['carrefour']}"].append(s)
    roots = single_linkage([proj.xy(s["lat"], s["lon"]) for s in loose], CLUSTER_M)
    for s, root in zip(loose, roots):
        groups[f"cluster {loose[root]['code']}"].append(s)
    intersections = [{"id": gid, "name": members[0]["name"], "pts": [(m["lat"], m["lon"]) for m in members],
                      "ped_pts": [(m["lat"], m["lon"]) for m in members if m["ped"]]}
                     for gid, members in groups.items()]
    stats = {
        "lamp_rows": sum(s["rows"] for s in supports.values()),
        "supports": len(supports),
        "signal_supports": len(kept),
        "excluded_supports": dict(excluded),
        "supports_without_carrefour_id": len(loose),
        "intersections": len(intersections),
    }
    return intersections, stats


def load_bordeaux(path: Path) -> tuple[list[dict], dict]:
    """Keep existing intersections whose equipment is a traffic signal (TRAFIC, TRAFIC_SAEIV, TRAFIC_TRAM_*)."""
    feats = json.loads(path.read_text("utf-8"))["features"]
    excluded = Counter()
    out = []
    for f in feats:
        p = f["properties"]
        equip = p.get("equipeme") or ""
        if p.get("etat") != "EXISTANT":
            excluded[f"state {p.get('etat')}"] += 1
        elif "TRAFIC" not in equip:
            excluded[f"equipment {equip or 'not given'}"] += 1
        else:
            lon, lat = f["geometry"]["coordinates"][:2]
            out.append({"id": p["ident"], "name": f"{p['ident']} ({p.get('commune')}, {equip})", "pts": [(lat, lon)]})
    return out, {"features": len(feats), "excluded": dict(excluded), "intersections": len(out)}


class Official:
    """Official intersections flattened to a point grid, remembering which intersection owns each point."""

    def __init__(self, intersections: list[dict], proj: LocalProjection):
        self.items = intersections
        self.owner: list[int] = []
        pts = []
        for i, it in enumerate(intersections):
            for lat, lon in it["pts"]:
                pts.append(proj.xy(lat, lon))
                self.owner.append(i)
        self.grid = PointGrid(pts)
        self.ped_grid = PointGrid([proj.xy(la, lo) for it in intersections for la, lo in it.get("ped_pts", ())])

    def nearest(self, x: float, y: float, r: float) -> tuple[int, float] | None:
        hit = self.grid.nearest(x, y, r)
        return (self.owner[hit[0]], hit[1]) if hit else None

    def near_line(self, line_xy: list[tuple[float, float]], r: float) -> dict[int, float]:
        out: dict[int, float] = {}
        for k, d in near_polyline(self.grid, line_xy, r).items():
            i = self.owner[k]
            out[i] = min(d, out.get(i, math.inf))
        return out


def share(n: int, total: int) -> str:
    return f"{n}/{total} ({100 * n / total:.1f}%)" if total else "0/0"


def nearest_to_any(grid: PointGrid, pts: list[tuple[float, float]], r: float, proj) -> float:
    best = math.inf
    for lat, lon in pts:
        hit = grid.nearest(*proj.xy(lat, lon), r)
        if hit:
            best = min(best, hit[1])
    return best


def coverage(official: Official, sig_xy: list[tuple[float, float]], sig_in_area: list[bool], proj) -> dict:
    rmax = max(COVERAGE_M)
    sig_grid = PointGrid(sig_xy)
    fwd = [nearest_to_any(sig_grid, it["pts"], rmax, proj) for it in official.items]
    inside = [xy for xy, ok in zip(sig_xy, sig_in_area) if ok]
    rev = []
    for x, y in inside:
        hit = official.grid.nearest(x, y, rmax)
        rev.append(hit[1] if hit else math.inf)
    roots = single_linkage(inside, CLUSTER_M)
    cluster_best: dict[int, float] = {}
    for root, d in zip(roots, rev):
        cluster_best[root] = min(d, cluster_best.get(root, math.inf))
    return {
        "official_intersections": len(fwd),
        "official_with_graph_signal": {str(r): sum(d <= r for d in fwd) for r in COVERAGE_M},
        "graph_signal_junctions_in_area": len(rev),
        "graph_junctions_with_official": {str(r): sum(d <= r for d in rev) for r in COVERAGE_M},
        "graph_signal_clusters_in_area": len(cluster_best),
        "graph_clusters_with_official": {str(r): sum(d <= r for d in cluster_best.values()) for r in COVERAGE_M},
        "missed_official": [
            {"id": it["id"], "name": it["name"], "lat": it["pts"][0][0], "lon": it["pts"][0][1],
             "nearest_graph_signal_m": None if d == math.inf else round(d, 1)}
            for it, d in zip(official.items, fwd) if d > COVERAGE_M[1]
        ],
    }


def sample_starts(proj: LocalProjection, area: Area, n: int) -> list[tuple[float, float]]:
    """A regular grid of start points inside the official coverage area, at least n of them."""
    s, w, n_, e = area.bbox
    x0, y0 = proj.xy(s, w)
    x1, y1 = proj.xy(n_, e)
    spacing = math.sqrt((x1 - x0) * (y1 - y0) / n)
    while True:
        pts = []
        y = y0 + spacing / 2
        while y < y1:
            x = x0 + spacing / 2
            while x < x1:
                lat, lon = proj.latlon(x, y)
                if area.contains(lat, lon):
                    pts.append((round(lat, 5), round(lon, 5)))
                x += spacing
            y += spacing
        if len(pts) >= n:
            return pts
        spacing *= 0.95


def plan_route(worker, where, kind: str, length: int) -> dict | None:
    try:
        plan = worker.run(lambda pl: pl.session(where, kind=kind, length=length, geometry=True))
    except LookupError:
        return None
    main = plan.get("main")
    if not main or not main.get("line"):
        return None
    comp = main.get("comparison") or {}
    return {
        "where": where if isinstance(where, str) else f"{where[0]},{where[1]}",
        "spot": plan.get("spot"),
        "kind": kind,
        "length": length,
        "metres": main["metres"],
        "graph_traffic_lights": main.get("traffic_lights", 0),
        "ids": main["ids"],
        "line": main["line"],
        "classic": {"metres": comp["metres"], "graph_traffic_lights": comp["traffic_lights"], "line": comp["line"]}
        if comp.get("type") == "classic_route" and comp.get("line") else None,
    }


def route_hits(official: Official, line: list[list[float]], proj) -> dict[int, float]:
    return official.near_line([proj.xy(la, lo) for la, lo in line], max(ROUTE_M))


def hit_counts(hits: dict[int, float]) -> dict[str, int]:
    return {str(r): sum(d <= r for d in hits.values()) for r in ROUTE_M}


def crossing_hits(official: Official, route: dict, junctions: dict, sig_grid: PointGrid, proj) -> tuple[dict, list]:
    """Official signals next to the points where the route crosses a mapped road.

    Interval and hill stretches follow [:RUN] only, so they have no such point. Long runs cross
    roads at junctions flagged `stop` that the graph does not flag as signals ([:CROSS] edges).
    """
    nearest: dict[int, float] = {}
    details = []
    for jid in route["ids"]:
        j = junctions[jid]
        if not j["stop"]:
            continue
        x, y = proj.xy(j["lat"], j["lon"])
        hit = official.nearest(x, y, max(CROSSING_M))
        if not hit:
            continue
        nearest[hit[0]] = min(hit[1], nearest.get(hit[0], math.inf))
        if hit[1] <= 25:
            sig = sig_grid.nearest(x, y, 60)
            ped = official.ped_grid.nearest(x, y, 60) if official.ped_grid.pts else None
            details.append({
                "junction": jid, "lat": j["lat"], "lon": j["lon"], "route": f"{route['kind']} from {route['where']}",
                "osm_crossing": j["crossing"], "osm_xtype": j["xtype"], "major_road": j["major"],
                "car_degree": j["cardeg"], "barrier": j["barrier"],
                "official": official.items[hit[0]]["id"], "official_name": official.items[hit[0]]["name"],
                "distance_m": round(hit[1], 1),
                "graph_signal_m": round(sig[1], 1) if sig else None,
                "pedestrian_head_m": round(ped[1], 1) if ped else None,
            })
    return {str(m): sum(d <= m for d in nearest.values()) for m in CROSSING_M}, details


def run_city(city: str, cfg: dict, repo: Path, data_dir: Path, refresh: bool) -> dict:
    from repeats.cities import CITY_CATALOG
    from repeats.planner import CLASSIC_ROUTE
    from repeats.store import get_store_worker

    t0 = time.perf_counter()
    cat = CITY_CATALOG[city]
    bbox = tuple(cat["bounds"])
    proj = LocalProjection(*cat["center"])
    dataset = resolve_dataset(city, cfg, data_dir, refresh)
    boundary = json.loads(fetch(cfg["boundary"], data_dir / f"{city}_boundary.geojson", refresh).read_text("utf-8"))
    area = Area(boundary, bbox)
    if city == "paris":
        raw, selection = load_paris(Path(dataset["path"]), proj)
    else:
        raw, selection = load_bordeaux(Path(dataset["path"]))
    s, w, n, e = bbox
    intersections = [it for it in raw if any(s <= la <= n and w <= lo <= e for la, lo in it["pts"])]
    selection["outside_graph_bbox"] = len(raw) - len(intersections)
    official = Official(intersections, proj)
    worker = get_store_worker(str(repo / cat["store"]))

    sig_rows = worker.run(lambda pl: pl._q(
        "MATCH (j:Junction) WHERE j.signal RETURN j.id AS id, j.loc.latitude AS lat, j.loc.longitude AS lon"))
    sig_xy = [proj.xy(r["lat"], r["lon"]) for r in sig_rows]
    sig_grid = PointGrid(sig_xy)
    cov = coverage(official, sig_xy, [area.contains(r["lat"], r["lon"]) for r in sig_rows], proj)
    cov["graph_signal_junctions_total"] = len(sig_rows)

    showcase = [r for r in (plan_route(worker, where, kind, length) for where, kind, length in cfg["showcase"]) if r]
    starts = sample_starts(proj, area, SAMPLE_POINTS)
    sample: dict[str, list[dict]] = {"intervals": [], "long": []}
    seen: set[tuple] = {tuple(r["ids"]) for r in showcase}
    for k, start in enumerate(starts):
        for kind, length in (("intervals", INTERVAL_LENGTHS[k % len(INTERVAL_LENGTHS)]), ("long", LONG_RUN_M)):
            r = plan_route(worker, start, kind, length)
            if r and tuple(r["ids"]) not in seen:
                seen.add(tuple(r["ids"]))
                sample[kind].append(r)

    all_routes = showcase + sample["intervals"] + sample["long"]
    for r in all_routes:
        if r["classic"]:
            rows = worker.run(lambda pl, a=r["ids"][0], b=r["ids"][-1]: pl._q(CLASSIC_ROUTE, {"a": a, "b": b}))
            r["classic"]["ids"] = rows[0]["ids"] if rows else []
    ids = sorted({j for r in all_routes for j in r["ids"] + (r["classic"]["ids"] if r["classic"] else [])})
    junctions = {row["id"]: row for row in worker.run(lambda pl: pl._q(ROUTE_JUNCTIONS, {"ids": ids}))}
    crossings: dict[tuple, dict] = {}
    for r in all_routes:
        r["crossing_points"] = sum(1 for j in r["ids"] if junctions[j]["stop"])
        r["official_at_crossings"], details = crossing_hits(official, r, junctions, sig_grid, proj)
        for d in details:
            key = (d["junction"], d["official"])
            if key in crossings:
                crossings[key]["routes"] += 1
            else:
                crossings[key] = {**d, "routes": 1}
        hits = route_hits(official, r["line"], proj)
        r["graph_signal_junctions_on_route"] = sum(1 for j in r["ids"] if junctions[j]["signal"])
        r["official_hits"] = hit_counts(hits)
        r["official_hit_ids"] = {official.items[i]["id"]: round(d, 1) for i, d in sorted(hits.items(), key=lambda kv: kv[1])}
        if r["classic"]:
            chits = route_hits(official, r["classic"]["line"], proj)
            r["classic"]["official_hits"] = hit_counts(chits)
            # The same measure as for the long run, so the two rates compare like for like.
            r["classic"]["crossing_points"] = sum(1 for j in r["classic"]["ids"] if junctions[j]["stop"])
            r["classic"]["official_at_crossings"], _ = crossing_hits(
                official, {**r["classic"], "kind": "classic", "where": r["where"]}, junctions, sig_grid, proj)

    bottlenecks = []
    for b in worker.run(lambda pl: pl.graph_xray())["bottlenecks"]:
        hit = official.nearest(*proj.xy(b["lat"], b["lon"]), 200)
        bottlenecks.append({
            "rank": b["rank"], "lat": b["lat"], "lon": b["lon"], "near_place": b["near_place"],
            "blocks_m": [b["a_m"], b["b_m"]],
            "nearest_official": official.items[hit[0]]["id"] if hit else None,
            "nearest_official_name": official.items[hit[0]]["name"] if hit else None,
            "nearest_official_m": round(hit[1], 1) if hit else None,
            "confirmed": bool(hit and hit[1] <= BOTTLENECK_M),
        })

    for r in all_routes:
        r.pop("line", None)
        if r["classic"]:
            r["classic"].pop("line", None)
            r["classic"].pop("ids", None)
        r["start_end_ids"] = [r["ids"][0], r["ids"][-1]]
        r.pop("ids", None)
    return {
        "city": city,
        "dataset": dataset,
        "coverage_area": {"bbox": bbox, "communes": len(area.names)},
        "selection": selection,
        "coverage": cov,
        "sample_starts": len(starts),
        "showcase": showcase,
        "sample": sample,
        "crossing_hits": sorted(crossings.values(), key=lambda c: c["distance_m"]),
        "bottlenecks": bottlenecks,
        "seconds": round(time.perf_counter() - t0, 1),
    }


def summarize_routes(routes: list[dict]) -> dict:
    out = {"routes": len(routes), "km": round(sum(r["metres"] for r in routes) / 1000, 1)}
    for r_m in ROUTE_M:
        key = str(r_m)
        out[f"clean_{key}"] = sum(1 for r in routes if r["official_hits"][key] == 0)
        out[f"hits_{key}"] = sum(r["official_hits"][key] for r in routes)
    out["crossing_points"] = sum(r["crossing_points"] for r in routes)
    for r_m in CROSSING_M:
        key = str(r_m)
        out[f"crossing_clean_{key}"] = sum(1 for r in routes if r["official_at_crossings"][key] == 0)
        out[f"crossing_hits_{key}"] = sum(r["official_at_crossings"][key] for r in routes)
    classic = [r["classic"] for r in routes if r.get("classic")]
    if classic:
        out["classic_routes"] = len(classic)
        out["classic_km"] = round(sum(c["metres"] for c in classic) / 1000, 1)
        out["classic_graph_lights"] = sum(c["graph_traffic_lights"] for c in classic)
        for r_m in ROUTE_M:
            key = str(r_m)
            out[f"classic_with_hit_{key}"] = sum(1 for c in classic if c["official_hits"][key] > 0)
            out[f"classic_hits_{key}"] = sum(c["official_hits"][key] for c in classic)
        out["classic_crossing_points"] = sum(c["crossing_points"] for c in classic)
        for r_m in CROSSING_M:
            key = str(r_m)
            out[f"classic_crossing_hits_{key}"] = sum(c["official_at_crossings"][key] for c in classic)
    return out


def print_report(results: dict) -> None:
    for city, res in results.items():
        d, cov = res["dataset"], res["coverage"]
        print(f"\n=== {city.title()} ===")
        print(f"Dataset: {d['title']} | {d['portal_publisher']} | licence {d['portal_license']} "
              f"(data.gouv.fr: {d['datagouv_license']}) | modified {d['portal_modified']}")
        print(f"Download: {d['download_url']} ({d['downloaded_bytes']:,} bytes)")
        print(f"Selection: {json.dumps(res['selection'], ensure_ascii=False)}")

        print("\n1. Coverage of the graph's traffic-light flags")
        n_off, n_sig, n_cl = (cov["official_intersections"], cov["graph_signal_junctions_in_area"],
                              cov["graph_signal_clusters_in_area"])
        print(f"{'radius':>8} | {'official with graph signal':>28} | "
              f"{'graph junctions with official':>30} | {'graph clusters with official':>29}")
        for r in COVERAGE_M:
            k = str(r)
            print(f"{r:>6} m | {share(cov['official_with_graph_signal'][k], n_off):>28} | "
                  f"{share(cov['graph_junctions_with_official'][k], n_sig):>30} | "
                  f"{share(cov['graph_clusters_with_official'][k], n_cl):>29}")
        print(f"Graph signal junctions: {cov['graph_signal_junctions_total']} in the graph, {n_sig} inside the "
              f"official coverage area ({n_cl} clusters at {CLUSTER_M} m)")

        print("\n2. Official signalised intersections near routes (hits at 10 / 15 / 25 m)")
        print("Columns: length, graph signal junctions, official hits near the line at 10/15/25 m, mapped road "
              "crossings, official hits at those crossings at 10/15/25/40 m, then the same for the classic route")
        print(f"{'route':<44} {'m':>6} {'graph':>5} {'near':>9} {'cross':>5} {'at cross':>10} | "
              f"{'classic m':>9} {'graph':>5} {'near':>9}")
        for r in res["showcase"]:
            h = "/".join(str(r["official_hits"][str(x)]) for x in ROUTE_M)
            xc = "/".join(str(r["official_at_crossings"][str(x)]) for x in CROSSING_M)
            c = r.get("classic")
            ch = "/".join(str(c["official_hits"][str(x)]) for x in ROUTE_M) if c else "-"
            label = f"{r['kind']} {r['length']} m from {r['where']}"[:44]
            print(f"{label:<44} {int(r['metres']):>6} {r['graph_signal_junctions_on_route']:>5} {h:>9} "
                  f"{r['crossing_points']:>5} {xc:>10} | "
                  f"{int(c['metres']) if c else '-':>9} {c['graph_traffic_lights'] if c else '-':>5} {ch:>9}")
        for kind in ("intervals", "long"):
            s = summarize_routes(res["sample"][kind])
            print(f"Sample {kind}: {s['routes']} distinct routes, {s['km']} km, from {res['sample_starts']} grid starts")
            for r_m in ROUTE_M:
                k = str(r_m)
                line = (f"  {r_m:>2} m: routes with no official signal {share(s[f'clean_{k}'], s['routes'])}, "
                        f"official intersections hit {s[f'hits_{k}']}")
                if "classic_routes" in s:
                    line += (f" | classic routes with a hit {share(s[f'classic_with_hit_{k}'], s['classic_routes'])}, "
                             f"official hits {s[f'classic_hits_{k}']}")
                print(line)
            print(f"  mapped road crossings on these routes: {s['crossing_points']}")
            for r_m in CROSSING_M:
                k = str(r_m)
                print(f"  {r_m:>2} m from a crossing: routes with no official signal "
                      f"{share(s[f'crossing_clean_{k}'], s['routes'])}, official intersections {s[f'crossing_hits_{k}']}")
            if "classic_routes" in s:
                print(f"  classic routes: {s['classic_km']} km, {s['classic_graph_lights']} graph signal junctions, "
                      f"{s['classic_crossing_points']} road crossings")
                for r_m in CROSSING_M:
                    k = str(r_m)
                    print(f"  {r_m:>2} m from a classic-route crossing: official intersections {s[f'classic_crossing_hits_{k}']}")

        print(f"\nCrossings within 25 m of official signal equipment ({len(res['crossing_hits'])} distinct):")
        for c in res["crossing_hits"][:15]:
            print(f"  {c['distance_m']:>5} m  {c['lat']:.6f},{c['lon']:.6f} {c['official_name'][:44]:<44} "
                  f"OSM crossing={c['osm_xtype'] or '-'} major={c['major_road']} cardeg={c['car_degree']} "
                  f"graph signal {c['graph_signal_m']} m, pedestrian head {c['pedestrian_head_m']} m, "
                  f"routes {c['routes']}")

        print(f"\n3. Graph X-Ray bottlenecks (official signal within {BOTTLENECK_M} m)")
        for b in res["bottlenecks"]:
            print(f"  #{b['rank']} {b['lat']:.6f},{b['lon']:.6f} near {b['near_place']}: "
                  f"{'yes' if b['confirmed'] else 'no'} (nearest official {b['nearest_official_m']} m, "
                  f"{b['nearest_official_name']})")


def main(argv=None):
    here = Path(__file__).resolve().parent
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--repo", type=Path, default=here.parent, help="repeats checkout to test (src/ and data/*.rl)")
    ap.add_argument("--data", type=Path, default=here.parent / "cache" / "official",
                    help="download folder, read as data only")
    ap.add_argument("--out", type=Path, default=None, help="raw results (default: <data>/results.json)")
    ap.add_argument("--refresh", action="store_true", help="download every file again")
    ap.add_argument("--cities", default="paris,bordeaux")
    args = ap.parse_args(argv)
    repo = args.repo.resolve()
    sys.path.insert(0, str(repo / "src"))
    args.data.mkdir(parents=True, exist_ok=True)
    out = args.out or args.data / "results.json"
    results = {}
    for city in args.cities.split(","):
        results[city] = run_city(city, CITIES[city], repo, args.data, args.refresh)
    for res in results.values():
        res["summary"] = {kind: summarize_routes(res["sample"][kind]) for kind in ("intervals", "long")}
    out.write_text(json.dumps(results, indent=1, ensure_ascii=False), encoding="utf-8")
    print_report(results)
    print(f"\nRaw results: {out}")


if __name__ == "__main__":
    main()
