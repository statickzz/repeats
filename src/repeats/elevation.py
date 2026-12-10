"""Elevation lookup: IGN RGE ALTI inside France, Open-Meteo (Copernicus DEM) worldwide."""
from __future__ import annotations

import json
import time
import urllib.request


# Simplified metropolitan France + Corsica polygons (lat, lon) so neighbouring European cities
# (Brussels, Geneva, Zurich, Milan, Luxembourg, Bilbao) route to Open-Meteo Copernicus DEM.
_FRANCE_MAINLAND = (
    (51.09, 2.55), (50.95, 1.85), (50.10, 1.50), (49.70, -1.95),
    (48.65, -4.80), (47.80, -4.35), (46.30, -1.55), (43.38, -1.79),
    (42.80, -0.50), (42.44, 3.17), (43.35, 3.55), (43.10, 5.90),
    (43.78, 7.50), (44.30, 6.90), (45.90, 6.85), (46.18, 6.00),
    (46.50, 6.10), (47.58, 7.58), (48.97, 8.23), (49.15, 7.60),
    (49.50, 6.36), (49.55, 5.45), (50.15, 4.80), (50.35, 4.15),
    (50.75, 3.25),
)
_CORSICA = (
    (43.05, 9.45), (42.65, 8.50), (41.85, 8.52), (41.33, 9.15), (41.38, 9.45), (42.25, 9.60),
)


def _point_in_poly(lat: float, lon: float, poly: tuple[tuple[float, float], ...]) -> bool:
    inside = False
    n = len(poly)
    for i in range(n):
        y1, x1 = poly[i]
        y2, x2 = poly[(i + 1) % n]
        if (y1 > lat) != (y2 > lat):
            x_intersect = (x2 - x1) * (lat - y1) / (y2 - y1) + x1
            if lon < x_intersect:
                inside = not inside
    return inside


def _point_in_france(lat: float, lon: float) -> bool:
    return _point_in_poly(lat, lon, _FRANCE_MAINLAND) or _point_in_poly(lat, lon, _CORSICA)


def in_france(south: float, west: float, north: float, east: float) -> bool:
    pts = (
        (south, west),
        (south, east),
        (north, west),
        (north, east),
        ((south + north) / 2.0, (west + east) / 2.0),
    )
    return all(_point_in_france(lat, lon) for lat, lon in pts)


def fetch_ign_elevations(coords: list[tuple[float, float]]) -> list[float]:
    body = json.dumps({
        "lon": "|".join(f"{lo:.6f}" for _, lo in coords),
        "lat": "|".join(f"{la:.6f}" for la, _ in coords),
        "resource": "ign_rge_alti_wld",
        "delimiter": "|",
        "zonly": "true",
    }).encode()
    for attempt in range(4):
        try:
            req = urllib.request.Request(
                "https://data.geopf.fr/altimetrie/1.0/calcul/alti/rest/elevation.json",
                data=body,
                headers={"Content-Type": "application/json", "User-Agent": "repeats-graph-build"},
            )
            with urllib.request.urlopen(req, timeout=120) as resp:
                vals = json.loads(resp.read())["elevations"]
            return [float(v) for v in vals]
        except Exception as ex:
            if attempt == 3:
                raise RuntimeError(f"IGN elevation failed: {ex}") from ex
            time.sleep(5 + 5 * attempt)
    return []


def fetch_global_elevations(coords: list[tuple[float, float]]) -> list[float]:
    """Fetch worldwide elevations from Open-Meteo (Copernicus DEM, free, no API key)."""
    out: list[float] = []
    for i in range(0, len(coords), 100):
        chunk = coords[i:i + 100]
        lat_s = ",".join(f"{la:.5f}" for la, _ in chunk)
        lon_s = ",".join(f"{lo:.5f}" for _, lo in chunk)
        url = f"https://api.open-meteo.com/v1/elevation?latitude={lat_s}&longitude={lon_s}"
        for attempt in range(4):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "repeats-graph-build"})
                with urllib.request.urlopen(req, timeout=60) as resp:
                    vals = json.loads(resp.read())["elevation"]
                out.extend(float(v) for v in vals)
                break
            except Exception as ex:
                if attempt == 3:
                    raise RuntimeError(f"Open-Meteo elevation failed: {ex}") from ex
                time.sleep(2 + 3 * attempt)
        time.sleep(0.15)
    return out
