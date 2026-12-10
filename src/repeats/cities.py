"""City catalog and coverage bounds for local Relate stores."""
from __future__ import annotations

from pathlib import Path

CITY_CATALOG = {
    "paris": {
        "id": "paris",
        "name": "Paris",
        "store": "data/paris.rl",
        "center": [48.8566, 2.3522],
        "bounds": [48.815, 2.245, 48.902, 2.418],
        "default_where": "jardin du luxembourg",
        "presets": [
            "4x4 min at 4:15/km tonight near Champ de Mars, flat, lit, and zero traffic lights",
            "Hill repeats at Parc des Buttes-Chaumont",
            "10 km long run from Jardin du Luxembourg with zero traffic lights",
        ],
    },
    "bordeaux": {
        "id": "bordeaux",
        "name": "Bordeaux",
        "store": "data/bordeaux.rl",
        "center": [44.8440, -0.5738],
        "bounds": [44.78, -0.70, 44.94, -0.44],
        "default_where": "quinconces",
        "presets": [
            "4x4 min at 4:15/km tonight along Quai des Chartrons, flat, lit, and zero traffic lights",
            "Hill repeats at Parc du Mirail",
            "10 km long run from Quinconces with zero traffic lights",
        ],
    },
}


def _introspect_custom_city(store: Path) -> dict:
    """Derive exact map bounds, center, and starter presets directly from any custom .rl store."""
    import relate

    cid = store.stem.lower()
    name = store.stem.replace("_", " ").replace("-", " ").title()
    bounds = [-90.0, -180.0, 90.0, 180.0]
    center = [0.0, 0.0]
    default_where = name.lower()
    top_places: list[str] = []
    if store.exists():
        conn = relate.connect(str(store), read_only=True)
        try:
            b = list(conn.execute(
                "MATCH (j:Junction) RETURN min(j.loc.latitude) AS s, min(j.loc.longitude) AS w, "
                "max(j.loc.latitude) AS n, max(j.loc.longitude) AS e"
            ))
            if b and b[0]["s"] is not None:
                s, w, n, e = float(b[0]["s"]), float(b[0]["w"]), float(b[0]["n"]), float(b[0]["e"])
                bounds = [round(s, 5), round(w, 5), round(n, 5), round(e, 5)]
                center = [round((s + n) / 2.0, 5), round((w + e) / 2.0, 5)]
            places = list(conn.execute(
                "MATCH (j:Junction)-[:IN_PLACE]->(p:Place) WHERE p.name <> '' "
                "RETURN p.name AS name, count(j) AS n ORDER BY n DESC LIMIT 3"
            ))
            top_places = [r["name"] for r in places if r.get("name")]
            if top_places:
                default_where = top_places[0].lower()
            elif bounds != [-90.0, -180.0, 90.0, 180.0]:
                default_where = f"{center[0]:.5f},{center[1]:.5f}"
        finally:
            conn.close()
    p0 = top_places[0] if top_places else default_where
    p1 = top_places[1] if len(top_places) > 1 else p0
    return {
        "id": cid,
        "name": name,
        "store": str(store),
        "center": center,
        "bounds": bounds,
        "default_where": default_where,
        "presets": [
            f"4x4 min at 4:15/km tonight near {p0}, flat, lit, and zero traffic lights",
            f"Hill repeats at {p1}",
            f"10 km long run from {p0} with zero traffic lights",
        ],
    }


def discover_cities(primary_store: str) -> tuple[dict[str, dict], str]:
    """Return available cities whose .rl files exist on disk, plus the default city id."""
    primary = Path(primary_store).resolve()
    data_dir = primary.parent
    available: dict[str, dict] = {}
    default_id = None

    for cid, meta in CITY_CATALOG.items():
        cand = data_dir / Path(meta["store"]).name
        if cand.exists():
            available[cid] = {**meta, "store": str(cand)}
            if cand.resolve() == primary:
                default_id = cid

    if not default_id:
        custom = _introspect_custom_city(primary)
        available[custom["id"]] = custom
        default_id = custom["id"]
    return available, default_id


def point_in_bounds(bounds: list[float], lat: float, lon: float) -> bool:
    s, w, n, e = bounds
    return s <= lat <= n and w <= lon <= e
