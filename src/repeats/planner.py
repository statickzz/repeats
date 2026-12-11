"""Vetted queries over the running graph, as plain Python functions.

Two rules keep every query fast in Relate on large city graphs (100k-250k nodes):
  - filter paths with relationship types (RUN, CROSS), never with a per-hop predicate;
  - bound every fan-out with LIMIT before a SHORTEST 1 path search.
"""
from __future__ import annotations

import math
import re
import time
import unicodedata
from xml.sax.saxutils import escape as xml_escape

import relate

GENERIC = {
    "parc", "park", "jardin", "jardins", "garden", "gardens", "bois", "woods", "forest",
    "square", "esplanade", "promenade", "rue", "avenue", "av", "boulevard", "bd", "place",
    "quai", "quais", "chemin", "allee", "cours", "pont", "port", "street", "road",
    "du", "de", "des", "la", "le", "les", "d", "l", "a", "au", "aux", "the", "of", "near",
}

UNRUNNABLE_INFRA = {"tunnel", "parking", "acces", "echangeur", "bretelle", "peripherique", "autoroute", "peage"}

PLACES = """
MATCH (p:Place)
SEARCH p IN (FULLTEXT INDEX place_name FOR $text LIMIT 20) SCORE AS score
OPTIONAL MATCH (p)-[n:NEAR]->(g:Place) WHERE g.kind IN ['park', 'wood', 'sports']
WITH p, score, g, n ORDER BY n.m
RETURN p.id AS id, p.name AS name, p.kind AS kind, p.loc.latitude AS lat, p.loc.longitude AS lon,
       round(score, 2) AS score,
       collect({id: g.id, name: g.name, kind: g.kind, m: n.m, lat: g.loc.latitude, lon: g.loc.longitude})[0..5] AS near
ORDER BY score DESC"""

STREETS = """
MATCH (s:Street)
SEARCH s IN (FULLTEXT INDEX street_name_ft FOR $text LIMIT 16) SCORE AS score
MATCH (j:Junction)-[:ON_STREET]->(s)
RETURN s.name AS name, round(score, 2) AS score, avg(j.loc.latitude) AS lat, avg(j.loc.longitude) AS lon,
       count(j) AS junctions
ORDER BY score DESC"""

STRETCH = """
WITH point({latitude: $lat, longitude: $lon}) AS c
MATCH (s:Junction)-[:IN_BLOCK]->(b:Block)
WHERE point.distance(s.loc, c) < $radius AND b.m >= $L
WITH c, b, s, point.distance(s.loc, c) AS d ORDER BY d
WITH c, b, collect(s)[0..6] AS starts
UNWIND starts AS s
CALL (s, b) {
  MATCH (e:Junction)
  WHERE e.block = b.id AND point.distance(e.loc, s.loc) >= $min_crow * $L AND point.distance(e.loc, s.loc) <= 1.05 * $L
  RETURN e ORDER BY abs(point.distance(e.loc, s.loc) - 0.85 * $L) LIMIT 40
}
MATCH p = SHORTEST 1 (s)-[:RUN]-+(e)
WITH c, b, s, e, relationships(p) AS rs, nodes(p) AS ns
WITH c, b, s, e, rs, ns, reduce(m = 0.0, r IN rs | m + r.len) AS metres
WHERE metres >= $L AND metres <= 1.3 * $L
RETURN b.id AS zone, round(b.m) AS zone_m, round(metres) AS metres,
       round(reduce(mx = -1000.0, n IN ns | CASE WHEN n.ele > mx THEN n.ele ELSE mx END)
           - reduce(mn = 10000.0, n IN ns | CASE WHEN n.ele < mn THEN n.ele ELSE mn END), 1) AS ele_range,
       round(reduce(m = 0.0, r IN rs | m + CASE r.lit WHEN 'yes' THEN r.len ELSE 0 END) / metres, 2) AS lit,
       round(reduce(m = 0.0, r IN rs | m + CASE r.lit WHEN 'unknown' THEN r.len ELSE 0 END) / metres, 2) AS lit_unknown,
       round(reduce(m = 0.0, r IN rs | m + CASE r.tier WHEN 1 THEN r.len ELSE 0 END) / metres, 2) AS carfree,
       round(reduce(m = 0.0, r IN rs | m + CASE r.ground WHEN 'soft' THEN r.len ELSE 0 END) / metres, 2) AS soft,
       round(point.distance(s.loc, e.loc) / metres, 2) AS straight,
       round(point.distance(s.loc, c)) AS from_m, [n IN ns | n.id] AS ids,
       [n IN ns | round(n.ele, 1)] AS eles, [r IN rs | round(r.len, 1)] AS seg_lens
ORDER BY (ele_range / metres
          + CASE WHEN $prefer_lit THEN 0.035 * (1.0 - lit) ELSE 0.0 END
          + CASE WHEN $prefer_soft THEN 0.03 * (1.0 - soft) ELSE 0.0 END), from_m
LIMIT 80"""

HILLS_AROUND = """
WITH point({latitude: $lat, longitude: $lon}) AS c
MATCH (a:Junction) WHERE point.distance(a.loc, c) < $radius AND a.block IS NOT NULL
MATCH p = (a) ((x)-[r:RUN]-(y) WHERE y.ele - x.ele >= 0.03 * r.len){1,15} (b:Junction)
WITH c, a, b, p, reduce(m = 0.0, s IN relationships(p) | m + s.len) AS metres
WHERE metres >= $min_m AND metres <= $max_m AND (b.ele - a.ele) >= 0.05 * metres
RETURN round(metres) AS metres, round(b.ele - a.ele, 1) AS gain,
       round(100.0 * (b.ele - a.ele) / metres, 1) AS grade, round(point.distance(a.loc, c)) AS from_m,
       [n IN nodes(p) | n.id] AS ids,
       [n IN nodes(p) | round(n.ele, 1)] AS eles, [s IN relationships(p) | round(s.len, 1)] AS seg_lens
ORDER BY gain DESC LIMIT 200"""

HILLS_IN_PLACE = """
MATCH (a:Junction)-[:IN_PLACE]->(g:Place {id: $place})
MATCH p = (a) ((x)-[r:RUN]-(y) WHERE y.ele - x.ele >= 0.03 * r.len){1,15} (b:Junction)
WITH g, a, b, p, reduce(m = 0.0, s IN relationships(p) | m + s.len) AS metres
WHERE metres >= $min_m AND metres <= $max_m AND (b.ele - a.ele) >= 0.05 * metres
RETURN round(metres) AS metres, round(b.ele - a.ele, 1) AS gain,
       round(100.0 * (b.ele - a.ele) / metres, 1) AS grade, round(point.distance(a.loc, g.loc)) AS from_m,
       [n IN nodes(p) | n.id] AS ids,
       [n IN nodes(p) | round(n.ele, 1)] AS eles, [s IN relationships(p) | round(s.len, 1)] AS seg_lens
ORDER BY gain DESC LIMIT 200"""

LONG_ROUTE = """
MATCH (s:Junction {id: $s})
MATCH (e:Junction) WHERE e.block IS NOT NULL
  AND point.distance(e.loc, s.loc) >= $dmin AND point.distance(e.loc, s.loc) <= $dmax
WITH s, e ORDER BY e.id % 199 LIMIT 24
MATCH p = SHORTEST 1 (s)-[:RUN|CROSS]-+(e)
WITH p, reduce(m = 0.0, r IN relationships(p) | m + r.len) AS metres
WHERE metres >= $min_m AND metres <= $max_m
RETURN round(metres) AS metres, size([n IN nodes(p) WHERE n.stop]) AS interruptions,
       size([n IN nodes(p) WHERE n.signal]) AS traffic_lights, [n IN nodes(p) | n.id] AS ids,
       [n IN nodes(p) | round(n.ele, 1)] AS eles, [r IN relationships(p) | round(r.len, 1)] AS seg_lens
ORDER BY abs(metres - $target) / $target + interruptions * 1000.0 / metres * 0.15 LIMIT 8"""

ENTRY = """
WITH point({latitude: $lat, longitude: $lon}) AS c
MATCH (j:Junction)-[:IN_BLOCK]->(b:Block) WHERE point.distance(j.loc, c) < 800
WITH b, j ORDER BY point.distance(j.loc, c)
WITH b, collect(j)[0] AS s ORDER BY b.m DESC LIMIT $limit
RETURN s.id AS id, b.id AS zone, round(b.m) AS zone_m,
       s.loc.latitude AS lat, s.loc.longitude AS lon"""

NEAREST_JUNCTION = """
WITH point({latitude: $lat, longitude: $lon}) AS c
MATCH (a:Junction) WHERE point.distance(a.loc, c) < $radius
RETURN a.id AS id ORDER BY point.distance(a.loc, c) LIMIT 1"""

PLACE_IN_GRAPH_CENTER = """
MATCH (j:Junction)-[:IN_PLACE]->(:Place {id: $pid})
RETURN avg(j.loc.latitude) AS lat, avg(j.loc.longitude) AS lon, count(j) AS n"""

APPROACH = """
MATCH p = SHORTEST 1 (a:Junction {id: $from_id})-[:SEG]-+(e:Junction {id: $to})
RETURN round(reduce(m = 0.0, r IN relationships(p) | m + r.len)) AS metres,
       size([n IN nodes(p) WHERE n.stop]) AS interruptions,
       size([n IN nodes(p) WHERE n.signal]) AS traffic_lights,
       [n IN nodes(p) | n.id] AS ids"""

SAMPLE_COORDS = """
UNWIND $ids AS id MATCH (j:Junction {id: id})
RETURN j.loc.latitude AS lat, j.loc.longitude AS lon"""

AMENITIES = """
UNWIND $ids AS id MATCH (j:Junction {id: id})
WITH collect(j) AS js
CALL (js) {
  UNWIND js AS j MATCH (w:Water) WHERE point.distance(w.loc, j.loc) < $radius
  WITH w, min(point.distance(w.loc, j.loc)) AS d ORDER BY d LIMIT 1
  RETURN collect({m: round(d), lat: w.loc.latitude, lon: w.loc.longitude})[0] AS water
}
CALL (js) {
  UNWIND js AS j MATCH (w:Toilet) WHERE point.distance(w.loc, j.loc) < $radius
  WITH w, min(point.distance(w.loc, j.loc)) AS d ORDER BY d LIMIT 1
  RETURN collect({m: round(d), lat: w.loc.latitude, lon: w.loc.longitude})[0] AS toilets
}
CALL (js) {
  UNWIND js AS j MATCH (w:TramStop) WHERE point.distance(w.loc, j.loc) < 800
  WITH w, min(point.distance(w.loc, j.loc)) AS d ORDER BY d LIMIT 1
  RETURN collect({name: w.name, m: round(d), lat: w.loc.latitude, lon: w.loc.longitude})[0] AS tram
}
RETURN water, toilets, tram"""

TRACKS_AROUND = """
WITH point({latitude: $lat, longitude: $lon}) AS c
MATCH (t:Track)
WHERE point.distance(t.loc, c) < $radius
  AND NOT t.access IN ['private', 'no']
OPTIONAL MATCH (t)-[:AT]->(j:Junction)-[:IN_PLACE]->(p:Place)
WITH t, round(point.distance(t.loc, c)) AS from_m, collect(DISTINCT p.name)[0] AS place
RETURN t.id AS id, CASE WHEN t.name <> '' THEN t.name ELSE coalesce(place, 'Athletics track') END AS name,
       t.len AS len_m, t.surface AS surface, t.lit AS lit, t.closed AS is_oval, t.access AS access,
       from_m, round(t.loc.latitude, 6) AS lat, round(t.loc.longitude, 6) AS lon
ORDER BY (CASE WHEN t.closed AND t.len >= 350 AND t.len <= 450 THEN 0 ELSE 1 END), from_m
LIMIT $limit"""

BLOCK_CONNECTIVITY = """
MATCH (b:Block {id: $zone})-[l:LINK]-(other:Block)
RETURN count(other) AS linked_blocks,
       sum(CASE WHEN NOT l.signal THEN 1 ELSE 0 END) AS signal_free_links,
       round(sum(other.m)) AS linked_m"""

ALONG = """
UNWIND range(0, size($ids) - 2) AS i
MATCH (a:Junction {id: $ids[i]})-[s:SEG]-(b:Junction {id: $ids[i + 1]})
WITH i, s, startNode(s).id = $ids[i] AS forward ORDER BY i, s.len
WITH i, collect({geom: s.geom, forward: forward, name: s.name, kind: s.kind, len: s.len})[0] AS seg
RETURN i, seg.geom AS geom, seg.forward AS forward, seg.name AS name, seg.kind AS kind, seg.len AS len
ORDER BY i"""

ENDS = """
UNWIND [$a, $b] AS id MATCH (j:Junction {id: id})
OPTIONAL MATCH (j)-[:IN_PLACE]->(p:Place)
RETURN j.id AS id, j.loc.latitude AS lat, j.loc.longitude AS lon, round(j.ele, 1) AS ele,
       collect(p.name)[0] AS place"""

CLASSIC_ROUTE = """
MATCH p = SHORTEST 1 (a:Junction {id: $a})-[:SEG]-+(b:Junction {id: $b})
WITH p, nodes(p) AS ns, relationships(p) AS rs
RETURN round(reduce(m = 0.0, r IN rs | m + r.len)) AS metres,
       size([n IN ns WHERE n.stop]) AS interruptions,
       size([n IN ns WHERE n.signal]) AS traffic_lights,
       [n IN ns WHERE n.signal | [n.loc.latitude, n.loc.longitude]] AS signal_points,
       [n IN ns | n.id] AS ids"""

NEARBY_SIGNALS = """
UNWIND $ids AS id MATCH (j:Junction {id: id})
WITH collect(j) AS js
UNWIND js AS j
MATCH (s:Junction)
WHERE s.signal AND point.distance(s.loc, j.loc) < 250
RETURN DISTINCT s.id AS id, round(s.loc.latitude, 6) AS lat, round(s.loc.longitude, 6) AS lon
LIMIT 20"""


def _norm_tokens(text: str) -> list[str]:
    plain = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    return [w for w in re.findall(r"[a-z0-9]+", plain) if w]


def _fulltext(text: str) -> str:
    """Turn free text into a safe full-text query: drop operators and generic words, allow one typo."""
    words = _norm_tokens(text)
    kept = [w for w in words if w not in GENERIC] or words
    return " ".join(f"{w}~" if len(w) >= 5 else w for w in kept[:6])


def _rank_match(raw_query: str, cand: dict) -> tuple:
    """Deterministic lexical reranker on top of Relate full-text recall.

    Exact token matches beat fuzzy edit-distance hits (e.g. "Luxembourg" beats "Luxemburg"),
    and unrunnable infrastructure (tunnels, parking ramps) is pushed down.
    """
    q_all = _norm_tokens(raw_query)
    q_core = [w for w in q_all if w not in GENERIC] or q_all
    c_all = _norm_tokens(cand["name"])
    c_set = set(c_all)

    exact_phrase = int(" ".join(q_all) == " ".join(c_all))
    all_core_exact = int(bool(q_core) and all(w in c_set for w in q_core))
    core_overlap = sum(1 for w in q_core if w in c_set) / max(1, len(q_core))
    full_overlap = sum(1 for w in q_all if w in c_set) / max(1, len(q_all))
    infra_penalty = int(any(w in UNRUNNABLE_INFRA for w in c_set) and not any(w in UNRUNNABLE_INFRA for w in q_all))
    is_place = int(cand["type"] == "place")

    return (
        -infra_penalty,
        exact_phrase,
        all_core_exact,
        round(core_overlap, 3),
        is_place,
        round(full_overlap, 3),
        float(cand["score"]),
    )


def _distinct(rows, n):
    kept, seen = [], set()
    for r in rows:
        if seen.isdisjoint(r["ids"]):
            kept.append(r)
            seen.update(r["ids"])
        if len(kept) == n:
            break
    return kept


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    rlat1, rlat2 = math.radians(lat1), math.radians(lat2)
    dlat = rlat2 - rlat1
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat / 2) ** 2 + math.cos(rlat1) * math.cos(rlat2) * math.sin(dlon / 2) ** 2
    return 6371000.0 * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _matches_avoided(item: dict, avoided: list[str] | None,
                     avoided_coords: list[tuple[float, float]] | None = None,
                     extra_pts: list[tuple[float, float]] | None = None) -> bool:
    if not avoided and not avoided_coords:
        return False
    if avoided:
        haystack = " ".join(
            [
                " ".join(item.get("along") or []),
                str((item.get("start") or {}).get("place") or ""),
                str((item.get("end") or {}).get("place") or ""),
            ]
        )
        hay_norm = " ".join(_norm_tokens(haystack))
        if hay_norm:
            for spot in avoided:
                needle = " ".join(_norm_tokens(spot))
                if needle and needle in hay_norm:
                    return True
    if avoided_coords:
        pts: list[tuple[float, float]] = list(extra_pts or [])
        for ep in (item.get("start"), item.get("end")):
            if ep and ep.get("lat") is not None and ep.get("lon") is not None:
                pts.append((float(ep["lat"]), float(ep["lon"])))
        line = item.get("line") or []
        if line:
            step = max(1, len(line) // 60)
            for pt in line[::step]:
                pts.append((float(pt[0]), float(pt[1])))
        for alat, alon in avoided_coords:
            if any(_haversine_m(lat, lon, alat, alon) < 160.0 for lat, lon in pts):
                return True
    return False


def _filter_avoided(items: list[dict], avoided: list[str] | None,
                    avoided_coords: list[tuple[float, float]] | None = None,
                    pts_fn=None) -> tuple[list[dict], int]:
    if (not avoided and not avoided_coords) or not items:
        return items, 0
    kept = [
        it for it in items
        if not _matches_avoided(it, avoided, avoided_coords, extra_pts=pts_fn(it) if pts_fn else None)
    ]
    excluded = len(items) - len(kept)
    return (kept if kept else items), (excluded if kept else 0)


def _build_profile(eles: list[float] | None, seg_lens: list[float] | None) -> list[list[float]]:
    if not eles or not seg_lens or len(eles) != len(seg_lens) + 1:
        return []
    dist = 0.0
    pts = [[0.0, eles[0]]]
    for seg_len, ele in zip(seg_lens, eles[1:]):
        dist += seg_len
        pts.append([round(dist, 1), ele])
    return pts


def _hill_bounds(length: int | None) -> tuple[int, int]:
    """Derive hill min/max metres from an explicit target length, defaulting to 150-400 m."""
    if length is None or length == 900 or not (100 <= int(length) <= 600):
        return 150, 400
    target = int(length)
    return max(100, int(round(0.6 * target))), min(600, max(200, int(round(1.4 * target))))


def compute_block_length(duration_s: int, pace_sec_per_km: int) -> int:
    """Compute interval block distance in metres from effort duration and target pace."""
    if duration_s <= 0 or pace_sec_per_km <= 0:
        raise ValueError("duration_s and pace_sec_per_km must be positive")
    return max(200, min(3000, round(duration_s * 1000 / pace_sec_per_km)))


class Planner:
    def __init__(self, store: str):
        self.conn = relate.connect(store, read_only=True)
        self._trace: list[dict] | None = None

    def close(self):
        self.conn.close()

    def _q(self, statement: str, params=None, title: str | None = None):
        t0 = time.perf_counter()
        rows = [dict(r) for r in self.conn.execute(statement, params or {})]
        if self._trace is not None and title:
            self._trace.append({
                "title": title,
                "cypher": statement.strip(),
                "ms": round((time.perf_counter() - t0) * 1000, 1),
            })
        return rows

    def _resolve_avoided_coords(self, avoided: list[str] | None) -> list[tuple[float, float]]:
        if not avoided:
            return []
        coords = []
        for spot in avoided:
            hits = self.find_place(spot)
            if not hits:
                continue
            top = hits[0]
            q_core = [w for w in _norm_tokens(spot) if w not in GENERIC] or _norm_tokens(spot)
            c_set = set(_norm_tokens(top["name"]))
            if q_core and all(w in c_set for w in q_core):
                coords.append((float(top["lat"]), float(top["lon"])))
        return coords

    def find_place(self, text: str) -> list[dict]:
        """Named places and streets matching free text, reranked for lexical accuracy."""
        query = _fulltext(text)
        if not query:
            return []
        out = []
        for r in self._q(PLACES, {"text": query}, title=f'Full-text place search for "{query}"'):
            r["near"] = [g for g in r["near"] if g.get("name")]
            out.append({"type": "place", **r})
        for r in self._q(STREETS, {"text": query}, title=f'Full-text street search for "{query}"'):
            out.append({"type": "street", "id": None, "kind": "street", "near": [], **r})
        out.sort(key=lambda cand: _rank_match(text, cand), reverse=True)
        return out[:6]

    def _sample_item_pts(self, item: dict) -> list[tuple[float, float]]:
        if item.get("line"):
            return []
        ids = item.get("ids") or []
        if len(ids) <= 2:
            return []
        step = max(1, len(ids) // 60)
        rows = self._q(SAMPLE_COORDS, {"ids": ids[::step]})
        return [(float(r["lat"]), float(r["lon"])) for r in rows]

    def _filter_candidates(self, items: list[dict], avoided: list[str] | None,
                           avoided_coords: list[tuple[float, float]] | None = None) -> tuple[list[dict], int]:
        if not avoided:
            return items, 0
        coords = avoided_coords if avoided_coords is not None else self._resolve_avoided_coords(avoided)
        pts_fn = self._sample_item_pts if coords else None
        return _filter_avoided(items, avoided, coords, pts_fn=pts_fn)

    def _compute_approach(self, from_id: int | None, to_id: int, geometry: bool,
                          title: str | None = None) -> dict | None:
        if from_id is None:
            return None
        if from_id == to_id:
            return {"metres": 0.0, "interruptions": 0, "traffic_lights": 0, **({"line": []} if geometry else {})}
        app = self._q(APPROACH, {"from_id": from_id, "to": to_id}, title=title)
        if not app:
            return None
        opt_app = {k: v for k, v in app[0].items() if k != "ids"}
        if geometry and len(app[0]["ids"]) >= 2:
            opt_app["line"] = self.describe(app[0]["ids"], geometry=True).get("line", [])
        return opt_app

    def locate(self, where) -> dict:
        """Accept 'lat,lon', a (lat, lon) pair or a place name; say how the name was resolved."""
        if isinstance(where, (tuple, list)):
            return {"lat": float(where[0]), "lon": float(where[1]), "evidence": [], "graph_hops": []}
        m = re.fullmatch(r"\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*", str(where))
        if m:
            return {"lat": float(m.group(1)), "lon": float(m.group(2)), "evidence": [], "graph_hops": []}
        hits = self.find_place(str(where))
        if not hits:
            raise LookupError(f"no place or street matches {where!r}")
        top = hits[0]
        lat, lon = top["lat"], top["lon"]
        # Large parks clipped at the city bbox (e.g. Bois de Vincennes) may have a polygon centroid outside
        # loaded junctions; snap to their in-graph [:IN_PLACE] junctions when no junction is within 400 m.
        if top.get("id") and not self._q(NEAREST_JUNCTION, {"lat": lat, "lon": lon, "radius": 400}):
            snapped = self._q(PLACE_IN_GRAPH_CENTER, {"pid": top["id"]})
            if snapped and snapped[0].get("n") and snapped[0]["lat"] is not None:
                lat, lon = float(snapped[0]["lat"]), float(snapped[0]["lon"])
        hops = [{"node": top["name"], "label": top["kind"]}]
        loc = {
            "lat": lat,
            "lon": lon,
            "place": top,
            "park": None,
            "evidence": [f'"{where}" matched {top["name"]} ({top["kind"]})'],
            "graph_hops": hops,
        }
        if top["kind"] in ("park", "wood"):
            loc["park"] = {"id": top["id"], "name": top["name"]}
        elif top["near"]:
            parks = [g for g in top["near"] if g.get("kind") in ("park", "wood")]
            g = parks[0] if parks else top["near"][0]
            loc["park"] = {"id": g["id"], "name": g["name"]}
            loc["evidence"].append(f"{top['name']} is {int(g['m'])} m from {g['name']} (NEAR)")
            hops.append({"rel": f"NEAR ({int(g['m'])} m)", "node": g["name"], "label": g.get("kind", "park")})
        return loc

    def describe(self, ids: list[int], geometry: bool = False,
                 eles: list[float] | None = None, seg_lens: list[float] | None = None) -> dict:
        """Street names, end points and optionally the drawn line and elevation profile."""
        segs = self._q(ALONG, {"ids": ids})
        names: dict[str, float] = {}
        line: list[list[float]] = []
        for s in segs:
            label = s["name"] or f"({s['kind']})"
            names[label] = names.get(label, 0.0) + s["len"]
            if geometry:
                pts = [[s["geom"][k], s["geom"][k + 1]] for k in range(0, len(s["geom"]), 2)]
                line.extend(pts if s["forward"] else pts[::-1])
        ends = {e["id"]: e for e in self._q(ENDS, {"a": ids[0], "b": ids[-1]})}
        out = {
            "along": [f"{n} {int(m)} m" for n, m in sorted(names.items(), key=lambda kv: -kv[1])[:4]],
            "start": ends.get(ids[0]),
            "end": ends.get(ids[-1]),
        }
        if geometry:
            out["line"] = line
            profile = _build_profile(eles, seg_lens)
            if profile:
                out["profile"] = profile
        return out

    def stretches(self, lat, lon, length=900, radius=1000, n=3, geometry=False,
                  lit_priority: bool = False, surface: str = "any",
                  avoided: list[str] | None = None) -> list[dict]:
        """Uninterrupted stretches of about `length` metres, flattest and most car-free first.

        Prefers straight stretches (crow-flies >= 0.6 * L); falls back to sinuous park paths
        (crow-flies >= 0.2 * L) when fewer than `n` straight stretches exist nearby.
        """
        stretch_params = {
            "lat": lat, "lon": lon, "radius": radius, "L": length,
            "prefer_lit": bool(lit_priority), "prefer_soft": surface == "soft",
        }
        rows = self._q(
            STRETCH,
            {**stretch_params, "min_crow": 0.6},
            title=f"Uninterrupted {int(length)} m stretches via SHORTEST 1 [:RUN]",
        )
        if len(rows) < n or surface == "soft":
            curved = self._q(
                STRETCH,
                {**stretch_params, "min_crow": 0.2},
                title=f"Curved park {int(length)} m stretches via SHORTEST 1 [:RUN]",
            )
            rows = rows + curved

        def score(r):
            s = (
                100 * r["ele_range"] / r["metres"]
                + 2.5 * (1 - r["carfree"])
                + r["from_m"] / 1000
                + 0.7 * (1 - r["straight"])
            )
            if lit_priority:
                s += 3.5 * (1 - r["lit"])
            if surface == "soft":
                s += 3.0 * (1 - r["soft"])
            elif surface == "paved":
                s += 2.5 * r["soft"]
            return s

        rows.sort(key=score)
        drop = {"ids", "eles", "seg_lens"}
        pool_n = max(n + 5, 10) if avoided else n
        described = [
            {
                **{k: v for k, v in r.items() if k not in drop},
                **self.describe(r["ids"], geometry, r.get("eles"), r.get("seg_lens")),
                "ids": r["ids"],
            }
            for r in _distinct(rows, pool_n)
        ]
        filtered, _ = self._filter_candidates(described, avoided)
        return filtered[:n]

    def hills(self, lat=None, lon=None, radius=1500, place=None, n=5, min_m=150, max_m=400,
              geometry=False, avoided: list[str] | None = None):
        """Uninterrupted climbs for hill repeats, biggest gain first, around a point or inside a place."""
        if place:
            rows = self._q(
                HILLS_IN_PLACE,
                {"place": place, "min_m": min_m, "max_m": max_m},
                title="Uninterrupted climbs inside place via [:IN_PLACE] + [:RUN]",
            )
        else:
            rows = self._q(
                HILLS_AROUND,
                {"lat": lat, "lon": lon, "radius": radius, "min_m": min_m, "max_m": max_m},
                title="Uninterrupted climbs within 1.5 km via [:RUN]",
            )
        drop = {"ids", "eles", "seg_lens"}
        pool_n = max(n + 5, 10) if avoided else n
        described = [
            {
                **{k: v for k, v in r.items() if k not in drop},
                **self.describe(r["ids"], geometry, r.get("eles"), r.get("seg_lens")),
                "ids": r["ids"],
            }
            for r in _distinct(rows, pool_n)
        ]
        filtered, _ = self._filter_candidates(described, avoided)
        return filtered[:n]

    def long_route(self, lat, lon, one_way_m=5000, geometry=False,
                   avoided: list[str] | None = None) -> dict | None:
        """A one-way route of about `one_way_m` metres that never meets a traffic light."""
        avoided_coords = self._resolve_avoided_coords(avoided) if avoided else []
        entries = self._q(
            ENTRY,
            {"lat": lat, "lon": lon, "limit": 6},
            title="Find largest nearby uninterrupted blocks",
        )
        if not entries:
            return None
        ordered = entries
        if avoided_coords:
            safe = [
                c for c in entries
                if not any(_haversine_m(c["lat"], c["lon"], alat, alon) < 160.0 for alat, alon in avoided_coords)
            ]
            if safe:
                ordered = safe + [c for c in entries if c not in safe]

        drop = {"ids", "eles", "seg_lens"}
        fallback_route = None
        # Try the top nearby blocks in order so walled parks or avoided corridors still yield clean routes.
        for idx, cand in enumerate(ordered):
            params = {
                "s": cand["id"],
                "target": float(one_way_m),
                "dmin": 0.52 * one_way_m,
                "dmax": 0.85 * one_way_m,
                "min_m": 0.78 * one_way_m,
                "max_m": 1.28 * one_way_m,
            }
            rows = self._q(
                LONG_ROUTE,
                params,
                title=f"Traffic-light-free {int(one_way_m)} m route via SHORTEST 1 [:RUN|CROSS]" if idx == 0 else None,
            )
            if not rows:
                rows = self._q(
                    LONG_ROUTE,
                    {**params, "dmin": 0.38 * one_way_m, "dmax": 0.85 * one_way_m, "min_m": 0.5 * one_way_m, "max_m": 1.5 * one_way_m},
                    title=f"Relaxed traffic-light-free {int(one_way_m)} m route via SHORTEST 1 [:RUN|CROSS]" if idx == 0 else None,
                )
            if not rows:
                continue
            pool = rows if avoided else rows[:1]
            described = [
                {
                    **{k: v for k, v in r.items() if k not in drop},
                    "round_trip_m": 2 * r["metres"],
                    "per_km": round(r["interruptions"] * 1000 / r["metres"], 1),
                    **self.describe(r["ids"], geometry, r.get("eles"), r.get("seg_lens")),
                    "ids": r["ids"],
                }
                for r in pool
            ]
            if not avoided:
                return described[0]
            kept = [
                it for it in described
                if not _matches_avoided(it, avoided, avoided_coords, extra_pts=self._sample_item_pts(it) if avoided_coords else None)
            ]
            if kept:
                return kept[0]
            if fallback_route is None:
                fallback_route = described[0]
        return fallback_route

    def tracks(self, lat: float, lon: float, radius: int = 2500, n: int = 5) -> list[dict]:
        """Nearby athletics tracks (excluding private access), preferring standard 400 m ovals."""
        return self._q(
            TRACKS_AROUND,
            {"lat": lat, "lon": lon, "radius": radius, "limit": n},
            title=f"Athletics tracks within {radius} m via (:Track)-[:AT]->(:Junction)",
        )

    def block_links(self, zone: int) -> dict | None:
        rows = self._q(
            BLOCK_CONNECTIVITY,
            {"zone": zone},
            title="Connected uninterrupted blocks via [:LINK]",
        )
        return rows[0] if rows else None

    def amenities(self, ids, radius=400) -> dict:
        rows = self._q(
            AMENITIES,
            {"ids": ids[:: max(1, len(ids) // 25)], "radius": radius},
            title="Nearest drinking water, toilets and tram stop",
        )
        if not rows:
            return {}
        r = rows[0]
        water = r.get("water")
        toilets = r.get("toilets")
        return {
            "water_m": water["m"] if water else None,
            "water": water,
            "toilets_m": toilets["m"] if toilets else None,
            "toilets": toilets,
            "tram": r.get("tram"),
        }

    def compare_classic(self, ids: list[int], kind: str, geometry: bool = False) -> dict:
        """Compare against a classic shortest path (for long runs) or list nearby avoided traffic lights."""
        if kind == "long" and len(ids) >= 2:
            rows = self._q(
                CLASSIC_ROUTE,
                {"a": ids[0], "b": ids[-1]},
                title="Shortest path baseline via SHORTEST 1 [:SEG]",
            )
            if rows:
                r = rows[0]
                out = {
                    "type": "classic_route",
                    "metres": r["metres"],
                    "interruptions": r["interruptions"],
                    "traffic_lights": r["traffic_lights"],
                    "signal_points": r["signal_points"],
                }
                if geometry and len(r["ids"]) >= 2:
                    out["line"] = self.describe(r["ids"], geometry=True).get("line", [])
                return out
        sample = ids[:: max(1, len(ids) // 12)]
        sigs = self._q(
            NEARBY_SIGNALS,
            {"ids": sample},
            title="Traffic lights within 250 m avoided by [:RUN]",
        )
        return {
            "type": "avoided_signals",
            "traffic_lights": len(sigs),
            "signal_points": [[s["lat"], s["lon"]] for s in sigs],
        }

    def session(self, where, kind="intervals", length=900, geometry=False,
                lit_priority: bool = False, surface: str = "any", include_trace: bool = False,
                reps: int | None = None, avoided: list[str] | None = None) -> dict:
        """Plan one session from a place name or a coordinate, and say which relationships led there."""
        self._trace = [] if include_trace else None
        try:
            loc = self.locate(where)
            lat, lon = loc["lat"], loc["lon"]
            evidence = list(loc["evidence"])
            hops = list(loc["graph_hops"])
            spot = (
                (loc.get("park") or {}).get("name")
                or (loc.get("place") or {}).get("name")
                or None
            )
            plan = {"kind": kind, "spot": spot, "from": {"lat": lat, "lon": lon}, "main": None}
            if kind == "hills":
                min_m, max_m = _hill_bounds(length)
                found = []
                for lo, hi in ((min_m, max_m), (150, 400)):
                    if loc.get("park") and not _matches_avoided({"start": {"place": loc["park"]["name"]}}, avoided):
                        found = self.hills(
                            place=loc["park"]["id"], n=3, min_m=lo, max_m=hi,
                            geometry=geometry, avoided=avoided,
                        )
                        if found:
                            evidence.append(
                                f"{len(found)} climb(s) inside {loc['park']['name']} (IN_PLACE), "
                                "every hop rising at least 3% (RUN)"
                            )
                            hops.append({"rel": "IN_PLACE + RUN (>=3%)", "node": f"{int(found[0]['metres'])} m (+{found[0]['gain']} m)", "label": "climb"})
                    if not found:
                        found = self.hills(
                            lat, lon, n=3, min_m=lo, max_m=hi,
                            geometry=geometry, avoided=avoided,
                        )
                        if found:
                            evidence.append(f"{len(found)} climb(s) within 1.5 km with no crossings (RUN)")
                            hops.append({"rel": "RUN (>=3%)", "node": f"{int(found[0]['metres'])} m (+{found[0]['gain']} m)", "label": "climb"})
                    if found or (lo, hi) == (150, 400):
                        break
                plan["options"] = found
            elif kind == "long":
                route = self.long_route(
                    lat, lon, one_way_m=length if length >= 1000 else 5000,
                    geometry=geometry, avoided=avoided,
                )
                plan["options"] = [route] if route else []
                if route:
                    evidence.append(
                        f"{int(route['metres'])} m outbound route via RUN|CROSS: "
                        f"{route['interruptions']} crossings, {route['traffic_lights']} traffic lights"
                    )
                    hops.append({"rel": "RUN|CROSS (0 signals)", "node": f"{int(route['metres'])} m", "label": "route"})
            else:
                found = self.stretches(
                    lat, lon, length=length, n=3, geometry=geometry,
                    lit_priority=lit_priority, surface=surface, avoided=avoided,
                )
                plan["options"] = found
                if found:
                    evidence.append(
                        f"{int(found[0]['metres'])} m uninterrupted stretch inside a "
                        f"{found[0]['zone_m'] / 1000:.1f} km car-free block (IN_BLOCK, RUN)"
                    )
                    hops.append({"rel": "IN_BLOCK + RUN", "node": f"{int(found[0]['metres'])} m flat", "label": "stretch"})
                    links = self.block_links(found[0]["zone"])
                    if links and links.get("linked_blocks"):
                        plan["connectivity"] = links
                        hops.append({
                            "rel": f"LINK ({links['signal_free_links']} signal-free)",
                            "node": f"{links['linked_blocks']} adjacent blocks",
                            "label": "block",
                        })
            if plan["options"]:
                main = plan["options"][0]
                plan["main"] = main
                if avoided:
                    av_coords = self._resolve_avoided_coords(avoided)
                    if _matches_avoided(main, avoided, av_coords, extra_pts=self._sample_item_pts(main) if av_coords else None):
                        evidence.append("no alternative outside avoided spot(s) was available within search radius")
                start_rows = self._q(NEAREST_JUNCTION, {"lat": lat, "lon": lon, "radius": 800})
                from_id = start_rows[0]["id"] if start_rows else None
                per_opt = plan["options"] if geometry else [main]
                for idx, opt in enumerate(per_opt):
                    opt["approach"] = self._compute_approach(
                        from_id, opt["ids"][0], geometry,
                        title="Approach route via SHORTEST 1 [:SEG]" if idx == 0 else None,
                    )
                    opt["amenities"] = self.amenities(opt["ids"]) if idx == 0 or geometry else None
                    opt["comparison"] = self.compare_classic(opt["ids"], kind, geometry=geometry) if idx == 0 or geometry else None
                approach = main.get("approach")
                plan["approach"] = approach
                if approach and approach.get("metres", 0) > 0:
                    evidence.append(f"{int(approach['metres'])} m approach, {approach['interruptions']} crossings (SEG)")
                plan["amenities"] = main["amenities"]
                a = plan["amenities"]
                if a.get("water_m") is not None:
                    evidence.append(f"drinking water {int(a['water_m'])} m from the route")
                    hops.append({"rel": f"AT ({int(a['water_m'])} m)", "node": "Water", "label": "amenity"})
                if a.get("toilets_m") is not None:
                    evidence.append(f"public toilets {int(a['toilets_m'])} m from the route")
                if a.get("tram"):
                    evidence.append(f"tram stop {a['tram']['name']} {int(a['tram']['m'])} m away")
                    hops.append({"rel": f"AT ({int(a['tram']['m'])} m)", "node": f"Tram {a['tram']['name']}", "label": "amenity"})
                plan["comparison"] = main["comparison"]
                plan["workout"] = _build_workout_summary(kind, main, approach, reps=reps, geometry=geometry)
            plan["evidence"] = evidence
            plan["graph_hops"] = hops
            if include_trace:
                plan["trace"] = self._trace
            return plan
        finally:
            self._trace = None

    def run_readonly_cypher(self, query: str, max_rows: int = 50) -> dict:
        """Execute a validated read-only Cypher query against the city graph with row capping."""
        cleaned = validate_readonly_cypher(query)
        t0 = time.perf_counter()
        raw = self._q(cleaned)
        ms = round((time.perf_counter() - t0) * 1000, 1)
        truncated = len(raw) > max_rows
        rows = [_json_safe(r) for r in raw[:max_rows]]
        columns = list(rows[0].keys()) if rows else []
        return {
            "columns": columns,
            "rows": rows,
            "row_count": len(rows),
            "total_returned": len(raw),
            "truncated": truncated,
            "ms": ms,
        }

    def graph_xray(self, n_blocks: int = 6, n_bottlenecks: int = 6) -> dict:
        """Analyze top car-free running islands (:Block) and the #1 traffic-light bottlenecks splitting them."""
        t0 = time.perf_counter()
        stats_row = self._q(
            "MATCH (b:Block) RETURN count(b) AS total_blocks, round(sum(b.m) / 1000.0, 1) AS total_km"
        )[0]
        sig_links_row = self._q(
            "MATCH (a:Block)-[l:LINK {signal: true}]->(b:Block) WHERE a.id < b.id RETURN count(l) AS n"
        )[0]

        bottleneck_cypher = """MATCH (a:Block)-[l:LINK {signal: true}]-(b:Block)
WHERE a.id < b.id AND a.m >= 700 AND b.m >= 700
WITH a, b, l, a.m + b.m AS merged_m, CASE WHEN a.m < b.m THEN a.m ELSE b.m END AS smaller_m
ORDER BY smaller_m * 2 + merged_m DESC LIMIT 24
CALL (a, b) {
  MATCH (ja:Junction {block: a.id})-[:SEG]-(mid:Junction {signal: true})-[:SEG]-(jb:Junction {block: b.id})
  OPTIONAL MATCH (mid)-[:ON_STREET]->(st:Street)
  RETURN mid.loc.latitude AS lat, mid.loc.longitude AS lon,
         collect(DISTINCT st.name)[0] AS street LIMIT 1
}
RETURN a.id AS a_id, round(a.m) AS a_m, b.id AS b_id, round(b.m) AS b_m,
       round(merged_m) AS merged_m, l.ways AS ways, lat, lon, street"""

        raw_bn = self._q(bottleneck_cypher)
        bottlenecks: list[dict] = []
        for r in raw_bn:
            if r.get("lat") is None or r.get("lon") is None:
                continue
            if any(_haversine_m(r["lat"], r["lon"], prev["lat"], prev["lon"]) < 140 for prev in bottlenecks):
                continue
            near = self._q(
                "WITH point({latitude: $lat, longitude: $lon}) AS c "
                "MATCH (p:Place) WHERE point.distance(p.loc, c) < 1000 "
                "RETURN p.name AS name, round(point.distance(p.loc, c)) AS m "
                "ORDER BY m LIMIT 1",
                {"lat": r["lat"], "lon": r["lon"]},
            )
            street = r.get("street") or None
            near_place = near[0]["name"] if near else None
            if street and near_place and street.lower() != near_place.lower():
                label = f"{street} ({near_place})"
            else:
                label = street or near_place or f"Blocks #{int(r['a_id'])} + #{int(r['b_id'])}"
            bottlenecks.append({
                "rank": len(bottlenecks) + 1,
                "a_id": int(r["a_id"]),
                "a_m": int(r["a_m"]),
                "b_id": int(r["b_id"]),
                "b_m": int(r["b_m"]),
                "merged_m": int(r["merged_m"]),
                "ways": int(r.get("ways") or 1),
                "lat": float(r["lat"]),
                "lon": float(r["lon"]),
                "street": street,
                "near_place": near_place,
                "label": label,
            })
            if len(bottlenecks) >= n_bottlenecks:
                break

        raw_blocks = self._q(
            "MATCH (b:Block) WHERE b.m >= 400 "
            "RETURN b.id AS id, round(b.m) AS m, round(b.carfree_m) AS carfree_m, "
            "round(b.lit_m) AS lit_m, b.loc.latitude AS lat, b.loc.longitude AS lon "
            "ORDER BY b.m DESC LIMIT $n",
            {"n": n_blocks},
        )
        blocks: list[dict] = []
        for b in raw_blocks:
            segs = self._q(
                "MATCH (x:Junction {block: $bid})-[r:RUN]->(y:Junction {block: $bid}) "
                "RETURN [x.loc.latitude, x.loc.longitude] AS p1, [y.loc.latitude, y.loc.longitude] AS p2 "
                "LIMIT 450",
                {"bid": b["id"]},
            )
            near = self._q(
                "MATCH (j:Junction {block: $bid})-[:IN_PLACE]->(p:Place) "
                "RETURN p.name AS name, count(j) AS n ORDER BY n DESC LIMIT 1",
                {"bid": b["id"]},
            )
            if not near:
                near = self._q(
                    "WITH point({latitude: $lat, longitude: $lon}) AS c "
                    "MATCH (p:Place) WHERE point.distance(p.loc, c) < 1500 "
                    "RETURN p.name AS name, round(point.distance(p.loc, c)) AS m ORDER BY m LIMIT 1",
                    {"lat": b["lat"], "lon": b["lon"]},
                )
            blocks.append({
                "id": int(b["id"]),
                "m": int(b["m"]),
                "carfree_pct": round(100 * float(b["carfree_m"]) / max(1.0, float(b["m"]))),
                "lit_pct": round(100 * float(b["lit_m"]) / max(1.0, float(b["m"]))),
                "lat": float(b["lat"]),
                "lon": float(b["lon"]),
                "place": near[0]["name"] if near else f"Block #{int(b['id'])}",
                "segments": [[s["p1"], s["p2"]] for s in segs],
            })

        ms = round((time.perf_counter() - t0) * 1000, 1)
        return {
            "blocks": blocks,
            "bottlenecks": bottlenecks,
            "summary": {
                "total_blocks": int(stats_row["total_blocks"]),
                "total_uninterrupted_km": float(stats_row["total_km"] or 0.0),
                "signal_links": int(sig_links_row["n"]),
                "top_merged_km": round(bottlenecks[0]["merged_m"] / 1000.0, 1) if bottlenecks else 0.0,
            },
            "cypher": bottleneck_cypher,
            "ms": ms,
        }

    def _find_bottlenecks_near(self, lat: float, lon: float, limit: int = 3) -> list[tuple[int, int]]:
        rows = self._q(
            "WITH point({latitude: $lat, longitude: $lon}) AS c "
            "MATCH (mid:Junction {signal: true}) WHERE point.distance(mid.loc, c) < 1200 "
            "WITH c, mid ORDER BY point.distance(mid.loc, c) LIMIT 120 "
            "MATCH (ja:Junction)-[:SEG]-(mid)-[:SEG]-(jb:Junction) "
            "WHERE ja.block IS NOT NULL AND jb.block IS NOT NULL AND ja.block < jb.block "
            "WITH DISTINCT c, ja.block AS a_id, jb.block AS b_id, mid "
            "MATCH (a:Block {id: a_id})-[:LINK {signal: true}]-(b:Block {id: b_id}) "
            "WHERE a.m >= 250 AND b.m >= 250 "
            "RETURN a.id AS a_id, b.id AS b_id, round(a.m + b.m) AS merged_m, "
            "       round(min(point.distance(mid.loc, c))) AS dist_m "
            "ORDER BY dist_m ASC, merged_m DESC LIMIT $limit",
            {"lat": lat, "lon": lon, "limit": limit},
        )
        return [(int(r["a_id"]), int(r["b_id"])) for r in rows]

    def simulate_nonstop_crossing(
        self,
        pairs: list[tuple[int, int]] | None = None,
        *,
        top_n: int = 1,
        where: str | None = None,
        geometry: bool = True,
    ) -> dict:
        """Simulate a nonstop crossing at 1 to 6 bottleneck traffic lights inside a rolled-back Relate transaction.

        Removing a light alone would leave a plain crossing, which the graph still counts as a stop,
        so the simulation clears the stop itself, as a footbridge, an underpass or a car-free street would.

        The committed city store stays read-only so concurrent readers never hit file locks;
        the affected blocks and crossing junctions are loaded into an in-memory Relate store
        where an explicit transaction mutates the crossing, queries merged components and
        newly unlocked SHORTEST 1 [:RUN] routes, then rolls back and verifies zero writes remain.
        """
        t_start = time.perf_counter()
        norm_pairs: list[tuple[int, int]] = []
        if pairs:
            seen: set[tuple[int, int]] = set()
            for raw_a, raw_b in pairs[:6]:
                a_id, b_id = int(raw_a), int(raw_b)
                if a_id == b_id:
                    continue
                key = (min(a_id, b_id), max(a_id, b_id))
                if key not in seen:
                    seen.add(key)
                    norm_pairs.append(key)
        elif where:
            loc = self.locate(where)
            norm_pairs = self._find_bottlenecks_near(loc["lat"], loc["lon"], limit=max(1, min(6, int(top_n))))
        else:
            count = max(1, min(6, int(top_n)))
            xray = self.graph_xray(n_blocks=0, n_bottlenecks=count)
            norm_pairs = [(b["a_id"], b["b_id"]) for b in xray["bottlenecks"]]

        if not norm_pairs:
            raise ValueError("No matching signal-split block pairs found to simulate.")

        # Validate each requested pair against real (:Block)-[:LINK {signal: true}]-(:Block) edges and load bridge geometry.
        bridges_by_pair: list[dict] = []
        valid_pairs: list[tuple[int, int]] = []
        for a_id, b_id in norm_pairs:
            link_rows = self._q(
                "MATCH (a:Block {id: $a})-[l:LINK {signal: true}]-(b:Block {id: $b}) "
                "RETURN a.id AS a_id, round(a.m) AS a_m, b.id AS b_id, round(b.m) AS b_m LIMIT 1",
                {"a": a_id, "b": b_id},
            )
            if not link_rows:
                continue
            br_rows = self._q(
                "MATCH (ja:Junction {block: $a})-[s1:SEG]-(mid:Junction {signal: true})-[s2:SEG]-(jb:Junction {block: $b}) "
                "OPTIONAL MATCH (mid)-[:ON_STREET]->(st:Street) "
                "RETURN ja.id AS ja_id, ja.loc.latitude AS ja_lat, ja.loc.longitude AS ja_lon, "
                "       mid.id AS mid_id, mid.loc.latitude AS mid_lat, mid.loc.longitude AS mid_lon, "
                "       jb.id AS jb_id, jb.loc.latitude AS jb_lat, jb.loc.longitude AS jb_lon, "
                "       s1.len AS len1, s2.len AS len2, collect(DISTINCT st.name)[0] AS street",
                {"a": a_id, "b": b_id},
            )
            if not br_rows:
                continue
            lat, lon = float(br_rows[0]["mid_lat"]), float(br_rows[0]["mid_lon"])
            street = next((r["street"] for r in br_rows if r.get("street")), None)
            near = self._q(
                "WITH point({latitude: $lat, longitude: $lon}) AS c "
                "MATCH (p:Place) WHERE point.distance(p.loc, c) < 1000 "
                "RETURN p.name AS name, round(point.distance(p.loc, c)) AS m ORDER BY m LIMIT 1",
                {"lat": lat, "lon": lon},
            )
            near_place = near[0]["name"] if near else None
            if street and near_place and street.lower() != near_place.lower():
                label = f"{street} ({near_place})"
            else:
                label = street or near_place or f"Blocks #{a_id} + #{b_id}"
            valid_pairs.append((a_id, b_id))
            bridges_by_pair.append({
                "a_id": a_id,
                "a_m": int(link_rows[0]["a_m"]),
                "b_id": b_id,
                "b_m": int(link_rows[0]["b_m"]),
                "lat": lat,
                "lon": lon,
                "street": street,
                "near_place": near_place,
                "label": label,
                "rows": br_rows,
            })

        if not valid_pairs:
            raise ValueError("None of the requested block pairs share an active traffic-light bottleneck.")

        block_ids = sorted({bid for pair in valid_pairs for bid in pair})
        blocks = self._q(
            "UNWIND $ids AS bid MATCH (b:Block {id: bid}) RETURN b.id AS id, round(b.m) AS m",
            {"ids": block_ids},
        )
        block_places: dict[int, str] = {}
        for bid in block_ids:
            pl = self._q(
                "MATCH (j:Junction {block: $bid})-[:IN_PLACE]->(p:Place) "
                "RETURN p.name AS name, count(j) AS n ORDER BY n DESC LIMIT 1",
                {"bid": bid},
            )
            if not pl:
                pl = self._q(
                    "MATCH (b:Block {id: $bid}) WITH b.loc AS c "
                    "MATCH (p:Place) WHERE point.distance(p.loc, c) < 1500 "
                    "RETURN p.name AS name, round(point.distance(p.loc, c)) AS m ORDER BY m LIMIT 1",
                    {"bid": bid},
                )
            block_places[bid] = pl[0]["name"] if pl else f"Block #{bid}"

        # Extract only junctions of the affected blocks within 950 m of each selected bottleneck plus the bridge nodes.
        jmap: dict[int, dict] = {}
        for item in bridges_by_pair:
            a_id, b_id = item["a_id"], item["b_id"]
            lat, lon = item["lat"], item["lon"]
            for bid in (a_id, b_id):
                for r in self._q(
                    "WITH point({latitude: $lat, longitude: $lon}) AS c "
                    "MATCH (j:Junction {block: $bid}) WHERE point.distance(j.loc, c) < 950 "
                    "RETURN j.id AS id, j.loc.latitude AS lat, j.loc.longitude AS lon, "
                    "       j.block AS block, j.signal AS signal, j.stop AS stop",
                    {"lat": lat, "lon": lon, "bid": bid},
                ):
                    jmap[r["id"]] = r
            for br in item["rows"]:
                jmap[br["mid_id"]] = {
                    "id": br["mid_id"], "lat": br["mid_lat"], "lon": br["mid_lon"],
                    "block": None, "signal": True, "stop": True,
                }
                if br["ja_id"] not in jmap:
                    jmap[br["ja_id"]] = {
                        "id": br["ja_id"], "lat": br["ja_lat"], "lon": br["ja_lon"],
                        "block": a_id, "signal": False, "stop": False,
                    }
                if br["jb_id"] not in jmap:
                    jmap[br["jb_id"]] = {
                        "id": br["jb_id"], "lat": br["jb_lat"], "lon": br["jb_lon"],
                        "block": b_id, "signal": False, "stop": False,
                    }

        jids = list(jmap.keys())
        jid_set = set(jids)
        run_edges = [
            r for r in self._q(
                "UNWIND $ids AS id MATCH (a:Junction {id: id})-[r:RUN]->(b:Junction) "
                "RETURN a.id AS a, b.id AS b, r.len AS len",
                {"ids": jids},
            )
            if r["b"] in jid_set
        ]
        seg_bridges = []
        for item in bridges_by_pair:
            for br in item["rows"]:
                seg_bridges.append({"a": br["ja_id"], "b": br["mid_id"], "len": br["len1"]})
                seg_bridges.append({"a": br["mid_id"], "b": br["jb_id"], "len": br["len2"]})

        # Build isolated in-memory Relate store and execute the What-If inside an explicit rolled-back transaction.
        sim = relate.connect(":memory:")
        tx_ms = 0.0
        junctions_cleared = 0
        run_edges_added = 0
        link_edges_updated = 0
        merged_components: list[dict] = []
        sim_results: list[dict] = []
        try:
            sim.execute("CREATE CONSTRAINT sim_j_id FOR (j:Junction) REQUIRE j.id IS UNIQUE")
            sim.execute("CREATE CONSTRAINT sim_b_id FOR (b:Block) REQUIRE b.id IS UNIQUE")
            sim.execute("UNWIND $rows AS r CREATE (:Block {id: r.id, m: r.m})", {"rows": blocks})
            sim.execute(
                "UNWIND $rows AS r MATCH (a:Block {id: r.a}), (b:Block {id: r.b}) CREATE (a)-[:LINK {signal: true}]->(b)",
                {"rows": [{"a": a, "b": b} for a, b in valid_pairs]},
            )
            sim.execute(
                "UNWIND $rows AS r CREATE (:Junction {id: r.id, loc: point({latitude: r.lat, longitude: r.lon}), "
                "block: r.block, signal: r.signal, stop: r.stop})",
                {"rows": list(jmap.values())},
            )
            sim.execute(
                "UNWIND $rows AS r MATCH (a:Junction {id: r.a}), (b:Junction {id: r.b}) CREATE (a)-[:RUN {len: r.len}]->(b)",
                {"rows": run_edges},
            )
            sim.execute(
                "UNWIND $rows AS r MATCH (a:Junction {id: r.a}), (b:Junction {id: r.b}) CREATE (a)-[:SEG {len: r.len}]->(b)",
                {"rows": seg_bridges},
            )
            sim.execute("CREATE INDEX sim_j_blk FOR (j:Junction) ON (j.block)")

            t_tx = time.perf_counter()
            sim.autocommit = False
            try:
                for a_id, b_id in valid_pairs:
                    lres = sim.execute(
                        "MATCH (a:Block {id: $a})-[l:LINK {signal: true}]-(b:Block {id: $b}) "
                        "SET l.signal = false, l.simulated = true "
                        "CREATE (a)-[:SIM_MERGED]->(b) "
                        "RETURN count(l) AS flipped",
                        {"a": a_id, "b": b_id},
                    ).fetchone()
                    link_edges_updated += int(lres["flipped"]) if lres else 0

                    bres = sim.execute(
                        "MATCH (ja:Junction {block: $a})-[s1:SEG]-(mid:Junction {signal: true})-[s2:SEG]-(jb:Junction {block: $b}) "
                        "WITH DISTINCT mid, ja, jb, s1, s2 "
                        "SET mid.signal = false, mid.stop = false "
                        "CREATE (ja)-[:RUN {len: s1.len, simulated: true}]->(mid) "
                        "CREATE (mid)-[:RUN {len: s2.len, simulated: true}]->(jb) "
                        "RETURN count(DISTINCT mid) AS mids, count(mid) * 2 AS added",
                        {"a": a_id, "b": b_id},
                    ).fetchone()
                    if bres:
                        junctions_cleared += int(bres["mids"])
                        run_edges_added += int(bres["added"])

                comp_rows = [
                    dict(r) for r in sim.execute(
                        "UNWIND $ids AS bid "
                        "MATCH (start:Block {id: bid}) "
                        "OPTIONAL MATCH (start)-[:SIM_MERGED*0..20]-(reach:Block) "
                        "WITH start, collect(DISTINCT reach) AS bs "
                        "RETURN [b IN bs | {id: b.id, m: round(b.m)}] AS members",
                        {"ids": block_ids},
                    )
                ]
                seen_comps: set[tuple[int, ...]] = set()
                for crow in comp_rows:
                    members = sorted(crow["members"], key=lambda m: int(m["id"]))
                    key = tuple(int(m["id"]) for m in members)
                    if not key or key in seen_comps:
                        continue
                    seen_comps.add(key)
                    after_m = sum(int(m["m"]) for m in members)
                    before_max_m = max(int(m["m"]) for m in members)
                    largest_id = max(members, key=lambda m: int(m["m"]))["id"]
                    merged_components.append({
                        "block_ids": list(key),
                        "block_count": len(key),
                        "before_max_m": before_max_m,
                        "after_merged_m": after_m,
                        "gained_m": after_m - before_max_m,
                        "label": block_places.get(int(largest_id), f"Block #{int(largest_id)}"),
                    })
                merged_components.sort(key=lambda c: c["after_merged_m"], reverse=True)

                for item in bridges_by_pair:
                    a_id, b_id = item["a_id"], item["b_id"]
                    ja_id, jb_id = item["rows"][0]["ja_id"], item["rows"][0]["jb_id"]
                    cand_a = [
                        r["id"] for r in sim.execute(
                            "MATCH (ja:Junction {id: $ja}), (fa:Junction {block: $a}) "
                            "WHERE point.distance(fa.loc, ja.loc) >= 120 AND point.distance(fa.loc, ja.loc) <= 900 "
                            "RETURN fa.id AS id ORDER BY abs(point.distance(fa.loc, ja.loc) - 520) ASC LIMIT 6",
                            {"ja": ja_id, "a": a_id},
                        )
                    ] or [ja_id]
                    cand_b = [
                        r["id"] for r in sim.execute(
                            "MATCH (jb:Junction {id: $jb}), (fb:Junction {block: $b}) "
                            "WHERE point.distance(fb.loc, jb.loc) >= 120 AND point.distance(fb.loc, jb.loc) <= 900 "
                            "RETURN fb.id AS id ORDER BY abs(point.distance(fb.loc, jb.loc) - 520) ASC LIMIT 6",
                            {"jb": jb_id, "b": b_id},
                        )
                    ] or [jb_id]
                    unlocked = None
                    for fa_id in cand_a:
                        for fb_id in cand_b:
                            row = sim.execute(
                                "MATCH (fa:Junction {id: $fa}), (fb:Junction {id: $fb}) "
                                "OPTIONAL MATCH p = SHORTEST 1 (fa)-[:RUN]-+(fb) "
                                "RETURN CASE WHEN p IS NULL THEN null ELSE length(p) END AS hops, "
                                "       CASE WHEN p IS NULL THEN null ELSE round(reduce(s = 0.0, r IN relationships(p) | s + r.len)) END AS metres, "
                                "       CASE WHEN p IS NULL THEN null ELSE size([n IN nodes(p) WHERE n.signal]) END AS signals, "
                                "       CASE WHEN p IS NULL THEN [] ELSE [n IN nodes(p) | [n.loc.latitude, n.loc.longitude]] END AS line",
                                {"fa": fa_id, "fb": fb_id},
                            ).fetchone()
                            if row and row["hops"] is not None:
                                unlocked = {
                                    "fa_id": fa_id,
                                    "fb_id": fb_id,
                                    "hops": int(row["hops"]),
                                    "metres": int(row["metres"]),
                                    "signals": int(row["signals"]),
                                    "line": row["line"] if geometry else [],
                                }
                                break
                        if unlocked:
                            break
                    sim_results.append({"item": item, "unlocked": unlocked})
            finally:
                sim.rollback()
                sim.autocommit = True
            tx_ms = round((time.perf_counter() - t_tx) * 1000, 1)

            rem_run = int(sim.execute("MATCH ()-[r:RUN {simulated: true}]-() RETURN count(r) AS c").fetchone()["c"])
            rem_merge = int(sim.execute("MATCH ()-[r:SIM_MERGED]-() RETURN count(r) AS c").fetchone()["c"])
            remaining_after_rollback = rem_run + rem_merge
        finally:
            sim.close()

        # Measure real BEFORE baselines on the untouched read-only city store for every unlocked pair.
        signals_removed: list[dict] = []
        for entry in sim_results:
            item = entry["item"]
            u = entry["unlocked"]
            before_nonstop_m = None
            before_detour_m = None
            before_shortest_m = None
            before_shortest_signals = None
            detour_saved_m = 0
            if u:
                b_run = self._q(
                    "MATCH (fa:Junction {id: $fa}), (fb:Junction {id: $fb}) "
                    "OPTIONAL MATCH p = SHORTEST 1 (fa)-[:RUN]-+(fb) "
                    "RETURN CASE WHEN p IS NULL THEN null ELSE round(reduce(s = 0.0, r IN relationships(p) | s + r.len)) END AS m",
                    {"fa": u["fa_id"], "fb": u["fb_id"]},
                )
                if b_run and b_run[0]["m"] is not None:
                    before_nonstop_m = int(b_run[0]["m"])
                b_rc = self._q(
                    "MATCH (fa:Junction {id: $fa}), (fb:Junction {id: $fb}) "
                    "OPTIONAL MATCH p = SHORTEST 1 (fa)-[:RUN|CROSS]-+(fb) "
                    "RETURN CASE WHEN p IS NULL THEN null ELSE round(reduce(s = 0.0, r IN relationships(p) | s + r.len)) END AS m",
                    {"fa": u["fa_id"], "fb": u["fb_id"]},
                )
                if b_rc and b_rc[0]["m"] is not None:
                    before_detour_m = int(b_rc[0]["m"])
                    detour_saved_m = max(0, before_detour_m - u["metres"])
                b_seg = self._q(
                    "MATCH (fa:Junction {id: $fa}), (fb:Junction {id: $fb}) "
                    "OPTIONAL MATCH p = SHORTEST 1 (fa)-[:SEG]-+(fb) "
                    "RETURN CASE WHEN p IS NULL THEN null ELSE round(reduce(s = 0.0, r IN relationships(p) | s + r.len)) END AS m, "
                    "       CASE WHEN p IS NULL THEN null ELSE size([n IN nodes(p) WHERE n.signal]) END AS sigs",
                    {"fa": u["fa_id"], "fb": u["fb_id"]},
                )
                if b_seg and b_seg[0]["m"] is not None:
                    before_shortest_m = int(b_seg[0]["m"])
                    before_shortest_signals = int(b_seg[0]["sigs"])

            rec = {
                "a_id": item["a_id"],
                "a_m": item["a_m"],
                "b_id": item["b_id"],
                "b_m": item["b_m"],
                "lat": item["lat"],
                "lon": item["lon"],
                "street": item["street"],
                "near_place": item["near_place"],
                "label": item["label"],
                "before_nonstop_m": before_nonstop_m,
                "after_nonstop_m": u["metres"] if u else None,
                "after_hops": u["hops"] if u else None,
                "after_signals": u["signals"] if u else None,
                "before_detour_m": before_detour_m,
                "detour_saved_m": detour_saved_m,
                "before_shortest_m": before_shortest_m,
                "before_shortest_signals": before_shortest_signals,
            }
            if geometry:
                rec["unlocked_line"] = u["line"] if u else []
            signals_removed.append(rec)

        largest_before_m = max((c["before_max_m"] for c in merged_components), default=0)
        largest_after_m = max((c["after_merged_m"] for c in merged_components), default=0)
        total_gained_m = sum(c["gained_m"] for c in merged_components)
        blocks_merged = sum(c["block_count"] for c in merged_components)
        total_ms = round((time.perf_counter() - t_start) * 1000, 1)

        first_a, first_b = valid_pairs[0]
        tx_cypher = (
            f"// Executed inside an explicit Relate {relate.__version__} transaction (rolled back after query)\n"
            f"MATCH (a:Block {{id: {first_a}}})-[l:LINK {{signal: true}}]-(b:Block {{id: {first_b}}})\n"
            "SET l.signal = false, l.simulated = true\n"
            "CREATE (a)-[:SIM_MERGED]->(b);\n"
            f"MATCH (ja:Junction {{block: {first_a}}})-[s1:SEG]-(mid:Junction {{signal: true}})-[s2:SEG]-(jb:Junction {{block: {first_b}}})\n"
            "SET mid.signal = false, mid.stop = false\n"
            "CREATE (ja)-[:RUN {len: s1.len, simulated: true}]->(mid)-[:RUN {len: s2.len, simulated: true}]->(jb);\n"
            "MATCH p = SHORTEST 1 (fa:Junction)-[:RUN]-+(fb:Junction)\n"
            "RETURN length(p) AS hops, round(reduce(s = 0.0, r IN relationships(p) | s + r.len)) AS metres;\n"
            "// ROLLBACK -> verified 0 simulated edges remain"
        )

        return {
            "signals_removed": signals_removed,
            "merged_components": merged_components,
            "summary": {
                "signals_simulated": len(signals_removed),
                "blocks_merged": blocks_merged,
                "largest_before_m": largest_before_m,
                "largest_after_m": largest_after_m,
                "total_gained_m": total_gained_m,
                "routes_unlocked": sum(1 for s in signals_removed if s["after_nonstop_m"] is not None),
            },
            "transaction": {
                "engine": f"Relate {relate.__version__} explicit transaction (rollback)",
                "junctions_cleared": junctions_cleared,
                "run_edges_added": run_edges_added,
                "link_edges_updated": link_edges_updated,
                "rolled_back": True,
                "remaining_simulated_edges": remaining_after_rollback,
                "tx_ms": tx_ms,
                "total_ms": total_ms,
                "cypher": tx_cypher,
            },
        }


_WRITE_CYPHER_RE = re.compile(
    r"\b(?:CREATE|MERGE|DELETE|DETACH|SET|REMOVE|DROP|ALTER|LOAD|COPY|FOREACH|GRANT|REVOKE|DENY|INSTALL|UNINSTALL)\b",
    re.IGNORECASE,
)


def validate_readonly_cypher(query: str) -> str:
    """Ensure a user-supplied Cypher query is read-only and single-statement."""
    text = (query or "").strip()
    if not text:
        raise ValueError("Cypher query cannot be empty.")
    if len(text) > 4000:
        raise ValueError("Cypher query exceeds maximum length (4000 characters).")
    # Strip string literals and comments before scanning for write clauses or statement separators.
    scrubbed = re.sub(r"//[^\n]*", " ", text)
    scrubbed = re.sub(r"/\*.*?\*/", " ", scrubbed, flags=re.DOTALL)
    scrubbed = re.sub(r"'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"", "''", scrubbed)
    if ";" in scrubbed.rstrip("; "):
        raise ValueError("Only a single read-only Cypher statement is allowed.")
    m = _WRITE_CYPHER_RE.search(scrubbed)
    if m:
        raise ValueError(f"Write/DDL keyword '{m.group(0).upper()}' is not allowed in the read-only Cypher console.")
    return text.rstrip("; \n\t")


def _json_safe(val):
    if val is None or isinstance(val, (bool, int, float, str)):
        return val
    if isinstance(val, dict):
        return {str(k): _json_safe(v) for k, v in val.items()}
    if isinstance(val, (list, tuple)):
        return [_json_safe(v) for v in val]
    if hasattr(val, "latitude") and hasattr(val, "longitude"):
        return {"lat": round(float(val.latitude), 6), "lon": round(float(val.longitude), 6)}
    if hasattr(val, "properties"):
        out = dict(_json_safe(getattr(val, "properties")))
        if hasattr(val, "labels"):
            out["_labels"] = list(val.labels)
        elif hasattr(val, "type"):
            out["_type"] = str(val.type)
        return out
    return str(val)


def _build_workout_summary(kind: str, main: dict, approach: dict | None,
                           reps: int | None = None, geometry: bool = False) -> dict:
    app_m = int(approach["metres"]) if approach else 0
    main_m = int(main["metres"])
    app_line = (approach or {}).get("line") or []
    main_line = main.get("line") or []

    if kind == "long":
        summary = {
            "warmup_m": app_m,
            "outbound_m": main_m,
            "return_m": main_m,
            "cooldown_m": app_m,
            "total_m": 2 * (app_m + main_m),
            "label": f"{round(2 * main_m / 1000, 1)} km out-and-back, 0 traffic lights",
        }
        if geometry and main_line:
            summary["full_line"] = app_line + main_line + main_line[::-1] + app_line[::-1]
        return summary

    n_reps = reps if reps and 1 <= reps <= 20 else (6 if kind == "hills" else 4)
    if kind == "hills":
        # Each hill repeat climbs up then jogs back down, ending cleanly at main_line[0].
        total_m = 2 * app_m + n_reps * 2 * main_m
        summary = {
            "warmup_m": app_m,
            "reps": n_reps,
            "effort_block_m": main_m,
            "total_gain_m": round(n_reps * float(main.get("gain", 0)), 1),
            "cooldown_m": app_m,
            "total_m": total_m,
            "label": f"{n_reps} x {main_m} m hill repeats (+{round(n_reps * float(main.get('gain', 0)))} m gain)",
        }
        if geometry and main_line:
            body = []
            for _ in range(n_reps):
                body.extend(main_line)
                body.extend(main_line[::-1])
            summary["full_line"] = app_line + body + app_line[::-1]
        return summary

    # Odd interval counts finish at main_line[-1]; add a jog-back so the track stays continuous to app_line[::-1].
    return_jog_m = main_m if n_reps % 2 == 1 else 0
    total_m = 2 * app_m + n_reps * main_m + return_jog_m
    summary = {
        "warmup_m": app_m,
        "reps": n_reps,
        "effort_block_m": main_m,
        "cooldown_m": app_m + return_jog_m,
        "total_m": total_m,
        "label": f"{n_reps} x {main_m} m flat intervals",
    }
    if geometry and main_line:
        body = []
        for i in range(n_reps):
            body.extend(main_line if i % 2 == 0 else main_line[::-1])
        if n_reps % 2 == 1:
            body.extend(main_line[::-1])
        summary["full_line"] = app_line + body + app_line[::-1]
    return summary


def to_gpx(line: list[list[float]], name: str = "repeats") -> str:
    """A GPX track a watch or phone app can import."""
    pts = "".join(f'<trkpt lat="{la:.6f}" lon="{lo:.6f}"/>' for la, lo in line)
    safe_name = xml_escape(str(name))
    return (
        '<?xml version="1.0" encoding="UTF-8"?><gpx version="1.1" creator="repeats" '
        f'xmlns="http://www.topografix.com/GPX/1/1"><trk><name>{safe_name}</name><trkseg>{pts}</trkseg></trk></gpx>'
    )
