"""Export a slice of the running graph as JSON for the in-browser demo.

Relate's WebAssembly build cannot open a .rl file, so the page rebuilds a slice in memory.

Usage: python -m repeats.slice <store.rl> <out.json> <lat> <lon> <radius m>
"""
import json
import sys

import relate


def export(store: str, out: str, lat: float, lon: float, radius: float) -> dict:
    conn = relate.connect(store, read_only=True)

    def q(statement, params=None):
        return [dict(r) for r in conn.execute(statement, params or {})]

    c = {"lat": lat, "lon": lon, "r": radius}
    junctions = q(
        """MATCH (j:Junction)
WHERE point.distance(j.loc, point({latitude: $lat, longitude: $lon})) < $r
RETURN j.id AS id, round(j.loc.latitude, 6) AS lat, round(j.loc.longitude, 6) AS lon, round(j.ele, 1) AS ele,
       j.stop AS stop, j.signal AS signal, j.block AS block""",
        c,
    )
    ids = {j["id"] for j in junctions}
    run = [
        r for r in q(
            """MATCH (a:Junction)-[r:RUN]->(b:Junction)
WHERE point.distance(a.loc, point({latitude: $lat, longitude: $lon})) < $r
RETURN a.id AS a, b.id AS b, round(r.len, 1) AS len, r.tier AS tier, r.lit AS lit, r.ground AS ground""",
            c,
        )
        if r["b"] in ids
    ]
    cross = [
        r for r in q(
            """MATCH (a:Junction)-[r:CROSS]->(b:Junction)
WHERE point.distance(a.loc, point({latitude: $lat, longitude: $lon})) < $r
RETURN a.id AS a, b.id AS b, round(r.len, 1) AS len""",
            c,
        )
        if r["b"] in ids
    ]
    places = q(
        """MATCH (p:Place)
WHERE point.distance(p.loc, point({latitude: $lat, longitude: $lon})) < $r + 1000
RETURN p.id AS id, p.name AS name, p.kind AS kind, round(p.loc.latitude, 6) AS lat, round(p.loc.longitude, 6) AS lon""",
        c,
    )
    pids = {p["id"] for p in places}
    water = q(
        """MATCH (w:Water)
WHERE point.distance(w.loc, point({latitude: $lat, longitude: $lon})) < $r
RETURN round(w.loc.latitude, 6) AS lat, round(w.loc.longitude, 6) AS lon""",
        c,
    )
    toilets = q(
        """MATCH (w:Toilet)
WHERE point.distance(w.loc, point({latitude: $lat, longitude: $lon})) < $r
RETURN round(w.loc.latitude, 6) AS lat, round(w.loc.longitude, 6) AS lon""",
        c,
    )
    trams = q(
        """MATCH (t:TramStop)
WHERE point.distance(t.loc, point({latitude: $lat, longitude: $lon})) < $r
RETURN t.name AS name, round(t.loc.latitude, 6) AS lat, round(t.loc.longitude, 6) AS lon""",
        c,
    )
    tracks = q(
        """MATCH (t:Track)
WHERE point.distance(t.loc, point({latitude: $lat, longitude: $lon})) < $r
  AND NOT t.access IN ['private', 'no']
RETURN t.id AS id, t.name AS name, t.len AS len_m, t.surface AS surface, t.lit AS lit,
       t.closed AS closed, round(t.loc.latitude, 6) AS lat, round(t.loc.longitude, 6) AS lon""",
        c,
    )
    data = {
        "center": [lat, lon],
        "radius": radius,
        "junctions": junctions,
        "run": run,
        "cross": cross,
        "places": places,
        "water": water,
        "toilets": toilets,
        "trams": trams,
        "tracks": tracks,
        "in_place": [
            r for r in q("MATCH (j:Junction)-[:IN_PLACE]->(p:Place) RETURN j.id AS j, p.id AS p")
            if r["j"] in ids and r["p"] in pids
        ],
        "near": [
            r for r in q("MATCH (a:Place)-[n:NEAR]->(b:Place) RETURN a.id AS a, b.id AS b, n.m AS m")
            if r["a"] in pids and r["b"] in pids
        ],
    }
    conn.close()
    with open(out, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    return {k: len(v) for k, v in data.items() if isinstance(v, list) and k != "center"}


if __name__ == "__main__":
    print(export(sys.argv[1], sys.argv[2], float(sys.argv[3]), float(sys.argv[4]), float(sys.argv[5])))
