"""Build the whole running graph for a bounding box from an OSM .pbf extract.

Usage: python -m repeats.build <extract.osm.pbf> <store.rl> <cache_dir> [S W N E]

The store is written next to its final path, then copied with `relate clone`, which
shrinks it about five times (88 MB to 18 MB for Bordeaux). Set RELATE_BIN to the relate
command-line binary, or have `relate` on PATH; without it the uncompacted file is kept.
Elevation comes from the IGN altimetry service (France only) and is cached in <cache_dir>.

Graph
  (:Junction {id, loc, ele, crossing, signal, xtype, cardeg, banned, green, stop, block})
  (:Junction)-[:SEG {len, lit, lit_src, ground, surface, kind, tier, name, way, geom}]->(:Junction)
  (:Junction)-[:RUN {len, lit, ground, tier, climb}]->(:Junction)     uninterrupted, runnable
  (:Junction)-[:IN_BLOCK]->(:Block {id, m, lit_m, soft_m, paved_m, carfree_m, loc})
  (:Block)-[:LINK {ways, signal}]->(:Block)                          crossings between blocks
  (:Junction)-[:IN_PLACE]->(:Place {id, name, kind, loc})            parks, woods, sports grounds
  (:Junction)-[:ON_STREET]->(:Street {name})
  (:Place)-[:NEAR {m}]->(:Place)                                     quarters next to parks
  (:Water|:Toilet|:Fitness|:TramStop|:Track)-[:AT {m}]->(:Junction)
"""
import json
import math
import os
import shutil
import subprocess
import sys
import time
from collections import Counter, defaultdict

try:
    import osmium
except ImportError:
    osmium = None
import relate

from .elevation import fetch_global_elevations, fetch_ign_elevations, in_france

RUNNABLE = {"footway", "path", "pedestrian", "cycleway", "track", "living_street", "residential",
            "service", "unclassified", "tertiary", "secondary", "steps"}
CARFREE = {"footway", "path", "pedestrian", "cycleway", "track"}
QUIET = {"living_street", "residential", "service", "unclassified"}
CAR = ["residential", "tertiary", "secondary", "unclassified", "living_street"]
PAVED = {"asphalt", "paved", "concrete", "paving_stones", "sett", "concrete:plates", "concrete:lanes",
         "cobblestone", "metal", "wood", "bricks", "brick"}
SOFT = {"compacted", "fine_gravel", "gravel", "ground", "dirt", "earth", "grass", "unpaved", "sand",
        "woodchips", "pebblestone", "mud", "tartan"}
SKIP_SERVICE = {"driveway", "parking_aisle", "drive-through", "emergency_access"}
PLACE_NODE = {"quarter", "neighbourhood", "suburb", "locality", "village", "town"}
MAJOR_ROADS = {"motorway", "trunk", "primary", "motorway_link", "trunk_link", "primary_link"}
CAR_ROADS = MAJOR_ROADS | {"secondary", "tertiary", "unclassified", "residential", "living_street", "service",
                           "secondary_link", "tertiary_link", "road", "busway"}
# OpenStreetMap often puts the light on the stop line and leaves the pedestrian crossing a few
# metres away without a signal tag. The reach was checked against the City of Paris inventory.
SIGNAL_REACH_M = 15
BARRIERS = {"gate", "kissing_gate", "stile", "turnstile", "full-height_turnstile", "swing_gate", "cycle_barrier"}
DEFAULT_BBOX = (44.78, -0.70, 44.94, -0.44)
S, W, N, E = DEFAULT_BBOX
T0 = time.time()


def log(msg):
    print(f"[{time.time() - T0:6.1f}s] {msg}", flush=True)


def hav(a, b):
    la1, lo1, la2, lo2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 2 * 6371008.8 * math.asin(math.sqrt(h))


def inb(lat, lon):
    return S <= lat <= N and W <= lon <= E


def inside(lat, lon, poly):
    hit, j = False, len(poly) - 1
    for i in range(len(poly)):
        (y1, x1), (y2, x2) = poly[i], poly[j]
        if (y1 > lat) != (y2 > lat) and lon < (x2 - x1) * (lat - y1) / (y2 - y1) + x1:
            hit = not hit
        j = i
    return hit


def cell(lat, lon, size=0.0005):
    return (int(lat / size), int(lon / size))


def tag_values(tags, key):
    return {v.strip() for v in (tags.get(key) or "").split(";") if v.strip()}


def signal_status(p, reach=SIGNAL_REACH_M):
    """Map each node that counts as a crossing or a traffic signal to [crossing, signal].

    A node tagged only `crossing=*` counts as a crossing where it meets a car road or a railway.
    A crossing without a signal tag counts as signalised when a tagged signal stands within
    `reach` metres on the same car road.
    """
    on_traffic = set(p.major).union(*p.roads)
    status = {}
    for n, t in p.ntags.items():
        crossing = t["highway_crossing"] or (t["crossing_tag"] and n in on_traffic)
        if crossing or t["signal"]:
            status[n] = [crossing, t["signal"]]
    for refs in p.roads:
        lights = [p.ntags[n]["loc"] for n in refs if p.ntags[n]["signal"]]
        if not lights:
            continue
        for n in refs:
            s = status.get(n)
            if s and s[0] and not s[1] and any(hav(p.ntags[n]["loc"], q) <= reach for q in lights):
                s[1] = True
    return status


# ------------------------------------------------------------------ 1. parse
class Parse(osmium.SimpleHandler if osmium is not None else object):
    def __init__(self):
        super().__init__()
        self.ways, self.coords, self.ntags = [], {}, {}
        self.lamps, self.points, self.places, self.areas, self.nogo, self.tracks = [], [], [], [], [], []
        self.barriers, self.major, self.roads = {}, set(), []

    def node(self, n):
        if not n.tags or not n.location.valid():
            return
        lat, lon = n.location.lat, n.location.lon
        if not inb(lat, lon):
            return
        t = n.tags
        hw = t.get("highway")
        if t.get("barrier") in BARRIERS:
            self.barriers[n.id] = t["barrier"]
        highways, crossings = tag_values(t, "highway"), tag_values(t, "crossing")
        signal = ("traffic_signals" in highways or "traffic_signals" in crossings
                  or t.get("crossing:signals") == "yes")
        crossing_tag = bool(crossings - {"no"})
        if signal or crossing_tag or "crossing" in highways:
            self.ntags[n.id] = {"loc": (lat, lon), "signal": signal, "highway_crossing": "crossing" in highways,
                                "crossing_tag": crossing_tag,
                                "xtype": t.get("crossing") or t.get("crossing:markings") or ""}
        elif hw == "street_lamp":
            self.lamps.append((lat, lon))
        for label, k, v in (("Water", "amenity", "drinking_water"), ("Toilet", "amenity", "toilets"),
                            ("Fitness", "leisure", "fitness_station"), ("TramStop", "railway", "tram_stop")):
            if t.get(k) == v:
                self.points.append({"label": label, "id": n.id, "lat": lat, "lon": lon, "name": t.get("name", "")})
        if t.get("place") in PLACE_NODE and t.get("name"):
            self.places.append({"id": f"n{n.id}", "name": t["name"], "kind": t["place"], "lat": lat, "lon": lon})

    def way(self, w):
        t = w.tags
        hw = t.get("highway")
        if hw in CAR_ROADS:
            # An extract lists nodes before ways, so every crossing and signal tag is already known here.
            tagged = [n.ref for n in w.nodes if n.ref in self.ntags]
            if tagged:
                self.roads.append(tagged)
        if hw in MAJOR_ROADS or t.get("railway") in ("tram", "rail", "light_rail"):
            # Not runnable, but a path that shares a node with one of these meets it at grade.
            self.major.update(n.ref for n in w.nodes)
            return
        if hw in RUNNABLE:
            if t.get("access") in ("private", "no") or t.get("foot") in ("no", "private"):
                return
            if hw == "service" and t.get("service") in SKIP_SERVICE:
                return
            if t.get("area") == "yes":
                return
            pts = [(n.ref, n.lat, n.lon) for n in w.nodes if n.location.valid()]
            if len(pts) < 2 or not any(inb(la, lo) for _, la, lo in pts):
                return
            for ref, la, lo in pts:
                self.coords[ref] = (la, lo)
            self.ways.append((w.id, [p[0] for p in pts], {k: t.get(k) for k in
                             ("highway", "lit", "surface", "name", "sidewalk", "sidewalk:both") if k in t}))
        elif t.get("leisure") == "track" and t.get("sport") in ("running", "athletics"):
            pts = [(n.lat, n.lon) for n in w.nodes if n.location.valid()]
            if len(pts) >= 2 and inb(*pts[0]):
                ln = sum(hav(a, b) for a, b in zip(pts, pts[1:]))
                self.tracks.append({"id": w.id, "name": t.get("name", ""), "sport": t["sport"],
                                    "closed": w.is_closed(), "len": round(ln), "access": t.get("access", ""),
                                    "surface": t.get("surface", ""), "lit": t.get("lit", ""),
                                    "lat": sum(p[0] for p in pts) / len(pts), "lon": sum(p[1] for p in pts) / len(pts)})

    def area(self, a):
        t = a.tags
        kind = None
        if t.get("landuse") in ("cemetery", "military") or t.get("amenity") == "grave_yard":
            kind = "nogo"
        elif t.get("leisure") in ("park", "nature_reserve"):
            kind = "park"
        elif t.get("natural") == "wood" or t.get("landuse") == "forest":
            kind = "wood"
        elif t.get("leisure") == "garden" and t.get("name"):
            kind = "park"
        elif t.get("leisure") in ("stadium", "sports_centre") and t.get("name"):
            kind = "sports"
        if not kind:
            return
        try:
            rings = [[(n.lat, n.lon) for n in ring] for ring in a.outer_rings()]
        except Exception:
            return
        rings = [r for r in rings if len(r) >= 4 and any(inb(*pt) for pt in r)]
        if not rings:
            return
        if kind == "nogo":
            self.nogo.extend(rings)
        else:
            self.areas.append({"id": f"a{a.id}", "name": t.get("name", ""), "kind": kind, "rings": rings})


def build_graph(pbf: str, final: str, cache: str, bbox: tuple[float, float, float, float] = DEFAULT_BBOX) -> str:
    if osmium is None:
        raise RuntimeError("osmium is required to build city graphs; install with `uv pip install -e '.[build]'`")
    global S, W, N, E, T0
    os.environ.setdefault("RELATE_DURABILITY_MODE", "snapshot")
    S, W, N, E = bbox
    T0 = time.time()
    store = final[:-3] + ".build.rl"

    p = Parse()
    p.apply_file(pbf, locations=True)
    log(f"parsed: {len(p.ways)} runnable ways, {len(p.lamps)} lamps, {len(p.areas)} green/sports areas "
        f"({sum(1 for a in p.areas if a['name'])} named), {len(p.nogo)} no-go rings, {len(p.tracks)} tracks, "
        f"{len(p.points)} point features, {len(p.places)} named localities")
    status = signal_status(p)
    log(f"{sum(c for c, _ in status.values())} crossings and {sum(s for _, s in status.values())} traffic signals, "
        f"{sum(s and not p.ntags[n]['signal'] for n, (_, s) in status.items())} of them crossings within "
        f"{SIGNAL_REACH_M} m of a tagged signal on the same road")

    use = Counter()
    for _, ns, _ in p.ways:
        for n in ns:
            use[n] += 1
        use[ns[0]] += 1
        use[ns[-1]] += 1
    junction_ids = {n for n, c in use.items()
                    if c > 1 or n in status or n in p.barriers or n in p.major}

    lamp_grid = defaultdict(list)
    for la, lo in p.lamps:
        lamp_grid[cell(la, lo)].append((la, lo))

    def lamp_near(la, lo, radius=30):
        ci, cj = cell(la, lo)
        for di in (-1, 0, 1):
            for dj in (-1, 0, 1):
                for q in lamp_grid.get((ci + di, cj + dj), ()):
                    if hav((la, lo), q) <= radius:
                        return True
        return False

    def lamp_share(pts):
        hits = total = 0
        for a, b in zip(pts, pts[1:]):
            d = hav(a, b)
            steps = max(1, int(d // 25))
            for k in range(steps):
                f = k / steps
                total += 1
                hits += lamp_near(a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f)
        return hits / total if total else 0.0

    segments, used = [], set()
    for wid, ns, t in p.ways:
        kind = t["highway"]
        tier = 1 if kind in CARFREE else 2 if kind in QUIET else 3
        surface = t.get("surface", "")
        ground = "paved" if surface in PAVED else "soft" if surface in SOFT else "unknown"
        lit_tag = t.get("lit")
        start, dist, geom = ns[0], 0.0, [p.coords[ns[0]]]
        for prev, cur in zip(ns, ns[1:]):
            dist += hav(p.coords[prev], p.coords[cur])
            geom.append(p.coords[cur])
            if cur in junction_ids or cur == ns[-1]:
                if cur != start and round(dist, 1) > 0:
                    if lit_tag is not None:
                        lit, src = ("no" if lit_tag in ("no", "disused") else "yes"), "tag"
                    elif lamp_share(geom) >= 0.5:
                        lit, src = "yes", "lamp"
                    else:
                        lit, src = "unknown", ""
                    segments.append({"a": start, "b": cur, "len": round(dist, 1), "lit": lit, "lit_src": src,
                                     "surface": surface, "ground": ground, "kind": kind, "tier": tier,
                                     "name": t.get("name", ""), "way": wid,
                                     "geom": [round(c, 6) for pt in geom for c in pt]})
                    used.update((start, cur))
                start, dist, geom = cur, 0.0, [p.coords[cur]]
    km = sum(s["len"] for s in segments) / 1000
    lit_km = Counter()
    for s in segments:
        lit_km[s["lit"] + ("/" + s["lit_src"] if s["lit_src"] else "")] += s["len"] / 1000
    log(f"{len(used)} junctions, {len(segments)} segments, {km:.0f} km; lighting km: "
        + ", ".join(f"{k} {v:.0f}" for k, v in lit_km.most_common()))

    jgrid = defaultdict(list)
    for n in used:
        jgrid[cell(*p.coords[n])].append(n)

    def junctions_in_box(s, w, n, e):
        (i0, j0), (i1, j1) = cell(s, w), cell(n, e)
        for i in range(i0, i1 + 1):
            for j in range(j0, j1 + 1):
                for nid in jgrid.get((i, j), ()):
                    la, lo = p.coords[nid]
                    if s <= la <= n and w <= lo <= e:
                        yield nid, la, lo

    def members(ring):
        s, n = min(q[0] for q in ring), max(q[0] for q in ring)
        w, e = min(q[1] for q in ring), max(q[1] for q in ring)
        return [nid for nid, la, lo in junctions_in_box(s, w, n, e) if inside(la, lo, ring)]

    banned = set()
    for ring in p.nogo:
        banned.update(members(ring))
    green, in_place, places = set(), [], list(p.places)
    for a in p.areas:
        ids = set()
        for ring in a["rings"]:
            ids.update(members(ring))
        if a["kind"] in ("park", "wood"):
            green.update(ids)
        if a["name"]:
            # Prefer in-graph junctions or clipped vertices so large parks on the city border stay inside bbox.
            if ids:
                pts = [p.coords[j] for j in ids]
            else:
                all_pts = [q for ring in a["rings"] for q in ring]
                pts = [q for q in all_pts if S <= q[0] <= N and W <= q[1] <= E] or all_pts
            places.append({"id": a["id"], "name": a["name"], "kind": a["kind"],
                           "lat": sum(q[0] for q in pts) / len(pts), "lon": sum(q[1] for q in pts) / len(pts)})
            in_place.extend({"j": j, "p": a["id"]} for j in ids)
    log(f"{len(banned)} junctions in no-go areas, {len(green)} in parks or woods, "
        f"{len(places)} named places, {len(in_place)} junction-place memberships")

    def nearest_junction(la, lo, radius=150):
        best, ci, cj = None, *cell(la, lo)
        for di in range(-4, 5):
            for dj in range(-4, 5):
                for nid in jgrid.get((ci + di, cj + dj), ()):
                    d = hav((la, lo), p.coords[nid])
                    if d <= radius and (best is None or d < best[1]):
                        best = (nid, d)
        return best

    os.makedirs(cache, exist_ok=True)
    ele_path = os.path.join(cache, "elevation.json")
    if os.path.exists(ele_path):
        with open(ele_path, encoding="utf-8") as f:
            ele = {int(k): v for k, v in json.load(f).items()}
    else:
        ele = {}
    missing = [n for n in used if n not in ele]
    use_ign = in_france(S, W, N, E)
    chunk_size = 5000 if use_ign else 500
    log(f"elevation source: {'IGN RGE ALTI (France)' if use_ign else 'Open-Meteo Copernicus DEM (global)'}, {len(missing)} missing")
    for i in range(0, len(missing), chunk_size):
        chunk = missing[i:i + chunk_size]
        coords = [p.coords[n] for n in chunk]
        vals = fetch_ign_elevations(coords) if use_ign else fetch_global_elevations(coords)
        ele.update({n: float(v) for n, v in zip(chunk, vals)})
        with open(ele_path, "w", encoding="utf-8") as f:
            json.dump(ele, f)
        if use_ign:
            time.sleep(0.5)
    log(f"elevation: {len(missing)} fetched, {len(ele)} cached")

    if os.path.exists(store):
        os.remove(store)
    conn = relate.connect(store)

    def load(statement, rows, n=4000):
        for i in range(0, len(rows), n):
            conn.execute(statement, {"rows": rows[i:i + n]})

    for stmt in ("CREATE CONSTRAINT junction_id IF NOT EXISTS FOR (j:Junction) REQUIRE j.id IS UNIQUE",
                 "CREATE CONSTRAINT place_id IF NOT EXISTS FOR (p:Place) REQUIRE p.id IS UNIQUE",
                 "CREATE CONSTRAINT street_name IF NOT EXISTS FOR (s:Street) REQUIRE s.name IS UNIQUE",
                 "CREATE CONSTRAINT block_id IF NOT EXISTS FOR (b:Block) REQUIRE b.id IS UNIQUE"):
        conn.execute(stmt)

    junctions = []
    for n in used:
        crossing, signal = status.get(n, (False, False))
        junctions.append({"id": n, "lat": p.coords[n][0], "lon": p.coords[n][1], "ele": ele[n],
                          "crossing": crossing, "signal": signal,
                          "xtype": p.ntags[n]["xtype"] if n in status else "", "banned": n in banned,
                          "green": n in green, "major": n in p.major, "barrier": n in p.barriers})
    load("""UNWIND $rows AS r CREATE (:Junction {id: r.id, loc: point({latitude: r.lat, longitude: r.lon}),
    ele: r.ele, crossing: r.crossing, signal: r.signal, xtype: r.xtype, banned: r.banned, green: r.green,
    major: r.major, barrier: r.barrier})""", junctions)
    load("""UNWIND $rows AS r MATCH (a:Junction {id: r.a}), (b:Junction {id: r.b})
    CREATE (a)-[:SEG {len: r.len, lit: r.lit, lit_src: r.lit_src, surface: r.surface, ground: r.ground,
    kind: r.kind, tier: r.tier, name: r.name, way: r.way, geom: r.geom}]->(b)""", segments, 2000)
    load("""UNWIND $rows AS r CREATE (:Place {id: r.id, name: r.name, kind: r.kind,
    loc: point({latitude: r.lat, longitude: r.lon})})""", places)
    load("UNWIND $rows AS r MATCH (j:Junction {id: r.j}), (p:Place {id: r.p}) CREATE (j)-[:IN_PLACE]->(p)", in_place)
    streets = sorted({s["name"] for s in segments if s["name"]})
    load("UNWIND $rows AS r CREATE (:Street {name: r})", streets)
    on_street = sorted({(s[k], s["name"]) for s in segments if s["name"] for k in ("a", "b")})
    load("UNWIND $rows AS r MATCH (j:Junction {id: r[0]}), (s:Street {name: r[1]}) CREATE (j)-[:ON_STREET]->(s)",
         [list(x) for x in on_street])
    for label in ("Water", "Toilet", "Fitness", "TramStop"):
        rows = []
        for f in (x for x in p.points if x["label"] == label):
            near = nearest_junction(f["lat"], f["lon"])
            rows.append({**f, "j": near[0] if near else None, "m": round(near[1], 1) if near else None})
        load(f"""UNWIND $rows AS r CREATE (f:{label} {{id: r.id, name: r.name, loc: point({{latitude: r.lat, longitude: r.lon}})}})
    WITH f, r WHERE r.j IS NOT NULL MATCH (j:Junction {{id: r.j}}) CREATE (f)-[:AT {{m: r.m}}]->(j)""", rows)
    rows = []
    for t in p.tracks:
        near = nearest_junction(t["lat"], t["lon"], 250)
        rows.append({**t, "j": near[0] if near else None, "m": round(near[1], 1) if near else None})
    load("""UNWIND $rows AS r CREATE (f:Track {id: r.id, name: r.name, sport: r.sport, closed: r.closed, len: r.len,
    access: r.access, surface: r.surface, lit: r.lit, loc: point({latitude: r.lat, longitude: r.lon})})
    WITH f, r WHERE r.j IS NOT NULL MATCH (j:Junction {id: r.j}) CREATE (f)-[:AT {m: r.m}]->(j)""", rows)
    log(f"loaded: {len(junctions)} junctions, {len(segments)} segments, {len(places)} places, {len(streets)} streets")

    # Batch degree updates in chunks of 40k to stay below Relate's 100k nested-evaluation budget.
    all_jids = [j["id"] for j in junctions]
    for i in range(0, len(all_jids), 40000):
        batch = all_jids[i:i + 40000]
        conn.execute(
            "UNWIND $ids AS id MATCH (j:Junction {id: id}) SET j.cardeg = COUNT { (j)-[s:SEG]-() WHERE s.kind IN $car }",
            {"ids": batch, "car": CAR},
        )
        conn.execute(
            "UNWIND $ids AS id MATCH (j:Junction {id: id}) SET j.freedeg = COUNT { (j)-[s:SEG]-() WHERE s.tier = 1 }",
            {"ids": batch},
        )
    conn.execute("""MATCH (j:Junction) SET j.stop = (j.crossing OR j.signal OR j.cardeg >= 3 OR j.banned
      OR j.major OR j.barrier OR (j.cardeg >= 2 AND j.freedeg >= 2))""")
    conn.execute("""MATCH (a:Junction)-[s:SEG]->(b:Junction)
    WHERE s.kind <> 'steps' AND s.tier <= 2 AND NOT a.stop AND NOT b.stop
    CREATE (a)-[:RUN {len: s.len, lit: s.lit, ground: s.ground, tier: s.tier, climb: b.ele - a.ele}]->(b)""")
    edges = [dict(r) for r in conn.execute(
        "MATCH (a:Junction)-[r:RUN]->(b:Junction) RETURN a.id AS a, b.id AS b, r.len AS len, r.lit AS lit, r.ground AS ground, r.tier AS tier")]
    parent = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for e in edges:
        parent[find(e["a"])] = find(e["b"])
    stats, cen = defaultdict(Counter), defaultdict(lambda: [0.0, 0.0, 0])
    for e in edges:
        root = find(e["a"])
        s = stats[root]
        s["m"] += e["len"]
        s["lit"] += e["len"] if e["lit"] == "yes" else 0
        s["soft"] += e["len"] if e["ground"] == "soft" else 0
        s["paved"] += e["len"] if e["ground"] == "paved" else 0
        s["carfree"] += e["len"] if e["tier"] == 1 else 0
    for n in parent:
        c = cen[find(n)]
        c[0] += p.coords[n][0]
        c[1] += p.coords[n][1]
        c[2] += 1
    bid = {root: i for i, root in enumerate(stats)}
    load("""UNWIND $rows AS r CREATE (:Block {id: r.id, m: r.m, lit_m: r.lit, soft_m: r.soft, paved_m: r.paved,
    carfree_m: r.carfree, loc: point({latitude: r.lat, longitude: r.lon})})""",
         [{"id": bid[r], "m": round(s["m"]), "lit": round(s["lit"]), "soft": round(s["soft"]),
           "paved": round(s["paved"]), "carfree": round(s["carfree"]),
           "lat": cen[r][0] / cen[r][2], "lon": cen[r][1] / cen[r][2]} for r, s in stats.items()])
    conn.execute("CREATE INDEX junction_block IF NOT EXISTS FOR (j:Junction) ON (j.block)")
    load("""UNWIND $rows AS r MATCH (j:Junction {id: r[0]}), (b:Block {id: r[1]})
    SET j.block = r[1] CREATE (j)-[:IN_BLOCK]->(b)""", [[n, bid[find(n)]] for n in parent])
    conn.execute("""MATCH (a:Junction)-[:SEG]-(x:Junction)-[:SEG]-(b:Junction)
    WHERE x.stop AND NOT x.banned AND a.block IS NOT NULL AND b.block IS NOT NULL AND a.block < b.block
    WITH a.block AS b1, b.block AS b2, count(DISTINCT x) AS ways, min(CASE WHEN x.signal THEN 1 ELSE 0 END) AS sig
    MATCH (z1:Block {id: b1}), (z2:Block {id: b2})
    CREATE (z1)-[:LINK {ways: ways, signal: sig = 1}]->(z2)""")
    conn.execute("""MATCH (q:Place), (g:Place)
    WHERE q.kind IN ['quarter', 'neighbourhood', 'suburb', 'locality', 'village', 'town'] AND g.kind IN ['park', 'wood', 'sports']
      AND point.distance(q.loc, g.loc) < 800
    CREATE (q)-[:NEAR {m: round(point.distance(q.loc, g.loc))}]->(g)""")
    for stmt in ("CREATE POINT INDEX junction_loc IF NOT EXISTS FOR (j:Junction) ON (j.loc)",
                 "CREATE POINT INDEX place_loc IF NOT EXISTS FOR (p:Place) ON (p.loc)",
                 "CREATE POINT INDEX track_loc IF NOT EXISTS FOR (t:Track) ON (t.loc)",
                 "CREATE POINT INDEX block_loc IF NOT EXISTS FOR (b:Block) ON (b.loc)",
                 "CREATE INDEX place_kind IF NOT EXISTS FOR (p:Place) ON (p.kind)",
                 "CREATE FULLTEXT INDEX place_name IF NOT EXISTS FOR (p:Place) ON EACH [p.name] "
                 "OPTIONS {indexConfig: {`fulltext.analyzer`: 'standard-folding'}}",
                 "CREATE FULLTEXT INDEX street_name_ft IF NOT EXISTS FOR (s:Street) ON EACH [s.name] "
                 "OPTIONS {indexConfig: {`fulltext.analyzer`: 'standard-folding'}}"):
        conn.execute(stmt)
    conn.execute("""MATCH (a:Junction)-[s:SEG]->(b:Junction)
    WHERE s.kind <> 'steps' AND s.tier <= 2 AND (a.stop OR b.stop)
      AND NOT a.signal AND NOT b.signal AND NOT a.banned AND NOT b.banned
    CREATE (a)-[:CROSS {len: s.len}]->(b)""")
    sizes = [s["m"] for s in stats.values()]
    summary = [dict(r) for r in conn.execute("""MATCH (j:Junction) WITH count(j) AS junctions,
    sum(CASE WHEN j.stop THEN 1 ELSE 0 END) AS stops
    MATCH ()-[l:LINK]->() RETURN junctions, stops, count(l) AS links""")][0]
    conn.close()
    log(f"derived: {summary}; {len(sizes)} blocks, {sum(sizes) / 1000:.0f} km runnable without interruption; "
        f">=1 km: {sum(x >= 1000 for x in sizes)}, >=3 km: {sum(x >= 3000 for x in sizes)}, >=10 km: {sum(x >= 10000 for x in sizes)}")

    if os.path.exists(final):
        os.remove(final)
    relate_bin = os.environ.get("RELATE_BIN") or shutil.which("relate")
    if relate_bin:
        subprocess.run([relate_bin, "clone", store, final], check=True,
                       env=dict(os.environ, DO_NOT_TRACK="1", RELATE_TELEMETRY="0"))
        log(f"compacted with relate clone: {os.path.getsize(store) / 1e6:.1f} MB -> {os.path.getsize(final) / 1e6:.1f} MB")
        os.remove(store)
    else:
        os.replace(store, final)
        log("relate binary not found: kept the uncompacted store (set RELATE_BIN to shrink it)")
    log(f"store: {final} {os.path.getsize(final) / 1e6:.1f} MB")
    return final


def main(argv=None):
    args = argv if argv is not None else sys.argv[1:]
    if len(args) < 3:
        raise SystemExit("Usage: python -m repeats.build <extract.osm.pbf> <store.rl> <cache_dir> [S W N E]")
    bbox = tuple(map(float, args[3:7])) if len(args) >= 7 else DEFAULT_BBOX
    build_graph(args[0], args[1], args[2], bbox)


if __name__ == "__main__":
    main()
