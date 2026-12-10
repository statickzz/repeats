"""Elevation lookup: IGN RGE ALTI inside France, Open-Meteo (Copernicus DEM) worldwide."""
from __future__ import annotations

import json
import time
import urllib.request


def in_france(south: float, west: float, north: float, east: float) -> bool:
    return 41.0 <= south and north <= 51.5 and -5.5 <= west and east <= 10.0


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
