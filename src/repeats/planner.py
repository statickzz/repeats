"""Vetted queries over the running graph, as plain Python functions.

Two rules keep every query fast in Relate on the 109k-node Bordeaux graph:
  - filter paths with relationship types (RUN, CROSS), never with a per-hop predicate;
  - bound every fan-out with LIMIT before a SHORTEST 1 path search.
"""
from __future__ import annotations

import re
import time
import unicodedata

import relate

GENERIC = {"parc", "park", "rue", "avenue", "av", "boulevard", "bd", "place", "quai", "chemin", "allee",
           "cours", "du", "de", "des", "la", "le", "les", "d", "l", "a", "au", "aux", "the", "of", "near"}

PLACES = """
MATCH (p:Place)
SEARCH p IN (FULLTEXT INDEX place_name FOR $text LIMIT 6) SCORE AS score
OPTIONAL MATCH (p)-[n:NEAR]->(g:Place) WHERE g.kind IN ['park', 'wood']
WITH p, score, g, n ORDER BY n.m
RETURN p.id AS id, p.name AS name, p.kind AS kind, p.loc.latitude AS lat, p.loc.longitude AS lon,
       round(score, 2) AS score,
       collect({id: g.id, name: g.name, m: n.m, lat: g.loc.latitude, lon: g.loc.longitude})[0..3] AS near
ORDER BY score DESC"""

STREETS = """
MATCH (s:Street)
SEARCH s IN (FULLTEXT INDEX street_name_ft FOR $text LIMIT 4) SCORE AS score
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
  WHERE e.block = b.id AND point.distance(e.loc, s.loc) >= 0.6 * $L AND point.distance(e.loc, s.loc) <= 1.05 * $L
  RETURN e LIMIT 25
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
ORDER BY ele_range / metres, from_m LIMIT 60"""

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
WITH s, e ORDER BY e.id % 97 LIMIT 12
MATCH p = SHORTEST 1 (s)-[:RUN|CROSS]-+(e)
WITH p, reduce(m = 0.0, r IN relationships(p) | m + r.len) AS metres
RETURN round(metres) AS metres, size([n IN nodes(p) WHERE n.stop]) AS interruptions,
       size([n IN nodes(p) WHERE n.signal]) AS traffic_lights, [n IN nodes(p) | n.id] AS ids,
       [n IN nodes(p) | round(n.ele, 1)] AS eles, [r IN relationships(p) | round(r.len, 1)] AS seg_lens
ORDER BY abs(metres - $target) / $target + interruptions * 1000.0 / metres * 0.2 LIMIT 3"""

ENTRY = """
WITH point({latitude: $lat, longitude: $lon}) AS c
MATCH (j:Junction)-[:IN_BLOCK]->(b:Block) WHERE point.distance(j.loc, c) < 600
WITH b, j ORDER BY point.distance(j.loc, c)
WITH b, collect(j)[0] AS s ORDER BY b.m DESC LIMIT 1
RETURN s.id AS id, b.id AS zone, round(b.m) AS zone_m"""

APPROACH = """
WITH point({latitude: $lat, longitude: $lon}) AS c
MATCH (a:Junction) WHERE point.distance(a.loc, c) < 200
WITH a ORDER BY point.distance(a.loc, c) LIMIT 1
MATCH p = SHORTEST 1 (a)-[:SEG]-+(e:Junction {id: $to})
RETURN round(reduce(m = 0.0, r IN relationships(p) | m + r.len)) AS metres,
       size([n IN nodes(p) WHERE n.stop]) AS interruptions,
       size([n IN nodes(p) WHERE n.signal]) AS traffic_lights,
       [n IN nodes(p) | n.id] AS ids"""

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


def _fulltext(text: str) -> str:
    """Turn free text into a safe full-text query: drop operators and generic words, allow one typo."""
    plain = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    words = [w for w in re.findall(r"[a-z0-9]+", plain) if w]
    kept = [w for w in words if w not in GENERIC] or words
    return " ".join(f"{w}~" if len(w) >= 5 else w for w in kept[:6])


def _distinct(rows, n):
    kept, seen = [], set()
    for r in rows:
        if seen.isdisjoint(r["ids"]):
            kept.append(r)
            seen.update(r["ids"])
        if len(kept) == n:
            break
    return kept


def _build_profile(eles: list[float] | None, seg_lens: list[float] | None) -> list[list[float]]:
    if not eles or not seg_lens or len(eles) != len(seg_lens) + 1:
        return []
    dist = 0.0
    pts = [[0.0, eles[0]]]
    for seg_len, ele in zip(seg_lens, eles[1:]):
        dist += seg_len
        pts.append([round(dist, 1), ele])
    return pts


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

    def find_place(self, text: str) -> list[dict]:
        """Named places and streets matching free text, each with the parks next to it."""
        query = _fulltext(text)
        if not query:
            return []
        out = []
        for r in self._q(PLACES, {"text": query}, title=f'Full-text place search for "{query}"'):
            r["near"] = [g for g in r["near"] if g.get("name")]
            out.append({"type": "place", **r})
        for r in self._q(STREETS, {"text": query}, title=f'Full-text street search for "{query}"'):
            out.append({"type": "street", "id": None, "kind": "street", "near": [], **r})
        # Scores of two different indexes are not comparable: named places come before streets.
        return sorted(out, key=lambda r: (r["type"] != "place", -r["score"]))[:6]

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
        hops = [{"node": top["name"], "label": top["kind"]}]
        loc = {
            "lat": top["lat"],
            "lon": top["lon"],
            "place": top,
            "park": None,
            "evidence": [f"« {where} » correspond à {top['name']} ({top['kind']})"],
            "graph_hops": hops,
        }
        if top["kind"] in ("park", "wood"):
            loc["park"] = {"id": top["id"], "name": top["name"]}
        elif top["near"]:
            g = top["near"][0]
            loc["park"] = {"id": g["id"], "name": g["name"]}
            loc["evidence"].append(f"{top['name']} est à {int(g['m'])} m de {g['name']} (relation NEAR)")
            hops.append({"rel": f"NEAR ({int(g['m'])} m)", "node": g["name"], "label": "park"})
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
                  lit_priority: bool = False, surface: str = "any") -> list[dict]:
        """Uninterrupted stretches of about `length` metres, flattest and most car-free first."""
        rows = self._q(
            STRETCH,
            {"lat": lat, "lon": lon, "radius": radius, "L": length},
            title=f"Uninterrupted {int(length)} m stretches via SHORTEST 1 [:RUN]",
        )

        def score(r):
            s = (
                100 * r["ele_range"] / r["metres"]
                + 2.5 * (1 - r["carfree"])
                + r["from_m"] / 1000
                + 0.5 * (1 - r["straight"])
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
        return [
            {
                **{k: v for k, v in r.items() if k not in drop},
                **self.describe(r["ids"], geometry, r.get("eles"), r.get("seg_lens")),
                "ids": r["ids"],
            }
            for r in _distinct(rows, n)
        ]

    def hills(self, lat=None, lon=None, radius=1500, place=None, n=5, min_m=150, max_m=400, geometry=False):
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
        return [
            {
                **{k: v for k, v in r.items() if k not in drop},
                **self.describe(r["ids"], geometry, r.get("eles"), r.get("seg_lens")),
                "ids": r["ids"],
            }
            for r in _distinct(rows, n)
        ]

    def long_route(self, lat, lon, one_way_m=5000, geometry=False) -> dict | None:
        """A one-way route of about `one_way_m` metres that never meets a traffic light."""
        entry = self._q(ENTRY, {"lat": lat, "lon": lon}, title="Find largest nearby uninterrupted block")
        if not entry:
            return None
        rows = self._q(
            LONG_ROUTE,
            {"s": entry[0]["id"], "target": float(one_way_m), "dmin": 0.42 * one_way_m, "dmax": 0.62 * one_way_m},
            title=f"Traffic-light-free {int(one_way_m)} m route via SHORTEST 1 [:RUN|CROSS]",
        )
        if not rows:
            return None
        r = rows[0]
        drop = {"ids", "eles", "seg_lens"}
        return {
            **{k: v for k, v in r.items() if k not in drop},
            "round_trip_m": 2 * r["metres"],
            "per_km": round(r["interruptions"] * 1000 / r["metres"], 1),
            **self.describe(r["ids"], geometry, r.get("eles"), r.get("seg_lens")),
            "ids": r["ids"],
        }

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
                title="Classic GPS shortest path baseline via SHORTEST 1 [:SEG]",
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
                reps: int | None = None) -> dict:
        """Plan one session from a place name or a coordinate, and say which relationships led there."""
        self._trace = [] if include_trace else None
        try:
            loc = self.locate(where)
            lat, lon = loc["lat"], loc["lon"]
            evidence = list(loc["evidence"])
            hops = list(loc["graph_hops"])
            plan = {"kind": kind, "from": {"lat": lat, "lon": lon}, "main": None}
            if kind == "hills":
                found = []
                if loc.get("park"):
                    found = self.hills(place=loc["park"]["id"], n=3, geometry=geometry)
                    if found:
                        evidence.append(
                            f"{len(found)} côte(s) dont les carrefours sont dans {loc['park']['name']} (IN_PLACE), "
                            "chaque saut montant d'au moins 3 % (RUN)"
                        )
                        hops.append({"rel": "IN_PLACE + RUN (>=3%)", "node": f"{int(found[0]['metres'])} m (+{found[0]['gain']} m)", "label": "climb"})
                if not found:
                    found = self.hills(lat, lon, n=3, geometry=geometry)
                    if found:
                        evidence.append(f"{len(found)} côte(s) à moins de 1,5 km, sans traversée (RUN)")
                        hops.append({"rel": "RUN (>=3%)", "node": f"{int(found[0]['metres'])} m (+{found[0]['gain']} m)", "label": "climb"})
                plan["options"] = found
            elif kind == "long":
                route = self.long_route(lat, lon, one_way_m=length if length > 1500 else 5000, geometry=geometry)
                plan["options"] = [route] if route else []
                if route:
                    evidence.append(
                        f"aller de {int(route['metres'])} m par les relations RUN et CROSS : "
                        f"{route['interruptions']} interruptions, {route['traffic_lights']} feu"
                    )
                    hops.append({"rel": "RUN|CROSS (0 signal)", "node": f"{int(route['metres'])} m", "label": "route"})
            else:
                found = self.stretches(
                    lat, lon, length=length, n=3, geometry=geometry,
                    lit_priority=lit_priority, surface=surface,
                )
                plan["options"] = found
                if found:
                    evidence.append(
                        f"tronçon de {int(found[0]['metres'])} m dans une zone sans interruption de "
                        f"{found[0]['zone_m'] / 1000:.1f} km (IN_BLOCK, RUN)"
                    )
                    hops.append({"rel": "IN_BLOCK + RUN", "node": f"{int(found[0]['metres'])} m plat", "label": "stretch"})
            if plan["options"]:
                main = plan["options"][0]
                plan["main"] = main
                app = self._q(
                    APPROACH,
                    {"lat": lat, "lon": lon, "to": main["ids"][0]},
                    title="Approach route via SHORTEST 1 [:SEG]",
                )
                if app:
                    approach = {k: v for k, v in app[0].items() if k != "ids"}
                    if geometry and len(app[0]["ids"]) >= 2:
                        approach["line"] = self.describe(app[0]["ids"], geometry=True).get("line", [])
                    plan["approach"] = approach
                    evidence.append(f"approche de {int(approach['metres'])} m, {approach['interruptions']} interruptions (SEG)")
                else:
                    plan["approach"] = None
                plan["amenities"] = self.amenities(main["ids"])
                a = plan["amenities"]
                if a.get("water_m") is not None:
                    evidence.append(f"point d'eau à {int(a['water_m'])} m du parcours")
                    hops.append({"rel": f"AT ({int(a['water_m'])} m)", "node": "Water", "label": "amenity"})
                if a.get("tram"):
                    evidence.append(f"arrêt de tram {a['tram']['name']} à {int(a['tram']['m'])} m")
                    hops.append({"rel": f"AT ({int(a['tram']['m'])} m)", "node": f"Tram {a['tram']['name']}", "label": "amenity"})
                plan["comparison"] = self.compare_classic(main["ids"], kind, geometry=geometry)
                plan["workout"] = _build_workout_summary(kind, main, plan["approach"], reps=reps, geometry=geometry)
            plan["evidence"] = evidence
            plan["graph_hops"] = hops
            if include_trace:
                plan["trace"] = self._trace
            return plan
        finally:
            self._trace = None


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
            "label": f"{round(2 * main_m / 1000, 1)} km A/R sans feu rouge",
        }
        if geometry and main_line:
            summary["full_line"] = app_line + main_line + main_line[::-1] + app_line[::-1]
        return summary

    n_reps = reps if reps and 1 <= reps <= 20 else (6 if kind == "hills" else 4)
    total_m = 2 * app_m + n_reps * main_m
    if kind == "hills":
        # Each hill repeat climbs up then jogs back down.
        total_m = 2 * app_m + n_reps * 2 * main_m
        summary = {
            "warmup_m": app_m,
            "reps": n_reps,
            "effort_block_m": main_m,
            "total_gain_m": round(n_reps * float(main.get("gain", 0)), 1),
            "cooldown_m": app_m,
            "total_m": total_m,
            "label": f"{n_reps} × {main_m} m côtes (+{round(n_reps * float(main.get('gain', 0)))} m D+)",
        }
    else:
        summary = {
            "warmup_m": app_m,
            "reps": n_reps,
            "effort_block_m": main_m,
            "cooldown_m": app_m,
            "total_m": total_m,
            "label": f"{n_reps} × {main_m} m fractionné plat",
        }
    if geometry and main_line:
        body = []
        for i in range(n_reps):
            body.extend(main_line if i % 2 == 0 else main_line[::-1])
        summary["full_line"] = app_line + body + app_line[::-1]
    return summary


def to_gpx(line: list[list[float]], name: str = "repeats") -> str:
    """A GPX track a watch or phone app can import."""
    pts = "".join(f'<trkpt lat="{la:.6f}" lon="{lo:.6f}"/>' for la, lo in line)
    return (
        '<?xml version="1.0" encoding="UTF-8"?><gpx version="1.1" creator="repeats" '
        f'xmlns="http://www.topografix.com/GPX/1/1"><trk><name>{name}</name><trkseg>{pts}</trkseg></trk></gpx>'
    )
