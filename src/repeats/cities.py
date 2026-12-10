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
        if "paris" in available:
            default_id = "paris"
        elif "bordeaux" in available:
            default_id = "bordeaux"
        else:
            cid = primary.stem.lower()
            available[cid] = {
                "id": cid,
                "name": primary.stem.title(),
                "store": str(primary),
                "center": [44.8440, -0.5738],
                "bounds": [44.78, -0.70, 44.94, -0.44],
                "default_where": "center",
                "presets": [],
            }
            default_id = cid
    return available, default_id


def point_in_bounds(bounds: list[float], lat: float, lon: float) -> bool:
    s, w, n, e = bounds
    return s <= lat <= n and w <= lon <= e
