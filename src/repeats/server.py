"""Local web server (`repeats ui`) exposing warm Relate city graphs, runner memory, and Gemini ADK Coach."""
from __future__ import annotations

import json
import math
import os
import re
from difflib import SequenceMatcher
from pathlib import Path

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from .agent import (
    _ascii_lower,
    _fuzzy_matches_city,
    _strip_avoid_clauses,
    ask_coach,
    clear_local_sessions,
    extract_location_candidates,
)
from .cities import discover_cities, point_in_bounds
from .memory import default_memory_store_for, get_runner_memory
from .planner import to_gpx
from .store import get_store_worker


def _web_dir() -> Path:
    here = Path(__file__).resolve()
    for parent in (here.parents[2], Path.cwd()):
        cand = parent / "web"
        if cand.is_dir():
            return cand
    raise FileNotFoundError("web/ directory not found")


def _parse_latlon(text: str) -> tuple[float, float] | None:
    m = re.fullmatch(r"\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*", text)
    return (float(m.group(1)), float(m.group(2))) if m else None


def _norm_place(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", _ascii_lower(text)).strip()


async def _detect_city_from_prompt(prompt: str, cities: dict[str, dict], workers: dict, fallback_cid: str) -> str:
    """Route a prompt to the matching loaded city using Damerau-Levenshtein city matching and Relate full-text scoring."""
    if len(cities) <= 1:
        return fallback_cid
    loc_low = _strip_avoid_clauses(_ascii_lower(prompt))
    words = re.findall(r"[a-z]{4,}", loc_low)

    # 1. Typo-tolerant match against dynamically discovered city names/ids (zero hardcoded city lists).
    for cid, meta in cities.items():
        targets = {cid, _ascii_lower(meta["name"])}
        for target in targets:
            if any(_fuzzy_matches_city(w, target) for w in words):
                return cid

    # 2. Query Relate's native FULLTEXT INDEX across loaded city stores and compare corpus-independent lexical similarity.
    candidates = extract_location_candidates(prompt)
    if not candidates:
        return fallback_cid
    best_cid = fallback_cid
    best_margin = 0.0
    for cand in candidates:
        nc = _norm_place(cand)
        if len(nc) < 4:
            continue
        scores: dict[str, float] = {}
        for cid, worker in workers.items():
            hits = await worker.arun(lambda pl, q=cand: pl.find_place(q)[:8])
            top = 0.0
            for h in hits:
                sim = SequenceMatcher(None, nc, _norm_place(h["name"])).ratio()
                if h.get("kind") in ("park", "wood", "neighbourhood", "suburb"):
                    sim = min(1.0, sim + 0.04)
                if sim > top:
                    top = sim
            scores[cid] = top
        cur_score = scores.get(fallback_cid, 0.0)
        top_cid = max(scores, key=lambda c: scores[c])
        top_score = scores[top_cid]
        margin = top_score - cur_score
        if top_cid != fallback_cid and top_score >= 0.72 and margin >= 0.07 and margin > best_margin:
            best_cid = top_cid
            best_margin = margin
    return best_cid


def create_app(store: str, memory_store: str | None = None) -> Starlette:
    cities, default_city = discover_cities(store)
    workers = {cid: get_store_worker(meta["store"]) for cid, meta in cities.items()}
    resolved_memory = memory_store or default_memory_store_for(store)
    memory = get_runner_memory(resolved_memory)

    def _stats(cid: str) -> dict:
        return workers[cid].run(lambda pl: {
            "junctions": pl._q("MATCH (j:Junction) RETURN count(j) AS n")[0]["n"],
            "run": pl._q("MATCH ()-[r:RUN]->() RETURN count(r) AS n")[0]["n"],
            "places": pl._q("MATCH (p:Place) RETURN count(p) AS n")[0]["n"],
            "tracks": pl._q("MATCH (t:Track) RETURN count(t) AS n")[0]["n"],
        })

    city_info: dict[str, dict] = {}
    for cid, meta in cities.items():
        city_info[cid] = {
            "id": cid,
            "name": meta["name"],
            "store": Path(meta["store"]).name,
            "center": meta["center"],
            "bounds": meta["bounds"],
            "default_where": meta["default_where"],
            "presets": meta["presets"],
            **_stats(cid),
        }

    def _resolve_city(cid: str | None) -> tuple[str, dict]:
        chosen = cid if cid in cities else default_city
        return chosen, cities[chosen]

    async def health(_request: Request):
        cur = city_info[default_city]
        return JSONResponse({
            "mode": "local",
            "default_city": default_city,
            "cities": city_info,
            "has_gemini_key": bool(os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")),
            "memory": memory.get_profile(),
            **cur,
        })

    async def api_session(request: Request):
        q = request.query_params
        where = q.get("where", "").strip()
        if not where:
            return JSONResponse({"error": "Missing 'where' parameter"}, status_code=400)
        cid, meta = _resolve_city(q.get("city"))
        coords = _parse_latlon(where)
        if coords and not point_in_bounds(meta["bounds"], coords[0], coords[1]):
            return JSONResponse(
                {"error": f"That point is outside the loaded {meta['name']} graph. Click inside the highlighted zone or switch city."},
                status_code=400,
            )
        kind = q.get("kind", "intervals")
        if kind not in ("intervals", "hills", "long"):
            return JSONResponse({"error": f"Invalid kind {kind!r}; expected intervals, hills, or long"}, status_code=400)
        raw_len = q.get("length")
        try:
            length = int(raw_len) if raw_len is not None else (5000 if kind == "long" else 900)
        except ValueError:
            return JSONResponse({"error": f"Invalid length {raw_len!r}; expected an integer in metres"}, status_code=400)
        if not (150 <= length <= 15000):
            return JSONResponse({"error": "length must be between 150 and 15000 metres"}, status_code=400)
        lit_priority = q.get("lit", "false").lower() in ("1", "true", "yes")
        surface = q.get("surface", "any")
        if surface not in ("any", "paved", "soft"):
            return JSONResponse({"error": f"Invalid surface {surface!r}; expected any, paved, or soft"}, status_code=400)
        avoided = [a["name"] for a in memory.get_profile().get("avoided", [])]
        try:
            plan = await workers[cid].arun(lambda pl: pl.session(
                where, kind=kind, length=length, geometry=True,
                lit_priority=lit_priority, surface=surface, include_trace=True, avoided=avoided,
            ))
            plan["city"] = cid
            return JSONResponse(plan)
        except LookupError as e:
            return JSONResponse({"error": str(e)}, status_code=404)

    async def api_coach(request: Request):
        try:
            body = await request.json()
        except (json.JSONDecodeError, ValueError):
            return JSONResponse({"error": "Invalid JSON body"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "JSON body must be an object"}, status_code=400)
        prompt = str(body.get("prompt", "")).strip()
        if not prompt:
            return JSONResponse({"error": "Missing 'prompt'"}, status_code=400)
        requested_cid, _ = _resolve_city(body.get("city"))
        cid = await _detect_city_from_prompt(prompt, cities, workers, requested_cid)
        meta = cities[cid]
        api_key = body.get("api_key") or None
        model = body.get("model") or None
        session_id = body.get("session_id") or None
        if cid != requested_cid:
            session_id = None
        result = await ask_coach(
            meta["store"], prompt, api_key=api_key, model=model,
            session_id=session_id, city_name=meta["name"], default_where=meta["default_where"],
            memory_store=resolved_memory, available_cities=[m["name"] for m in cities.values()],
        )
        result["city"] = cid
        return JSONResponse(result)

    async def api_memory(request: Request):
        if request.method == "DELETE":
            memory.clear()
            clear_local_sessions()
        return JSONResponse(memory.get_profile())

    async def api_xray(request: Request):
        cid, _ = _resolve_city(request.query_params.get("city"))
        data = await workers[cid].arun(lambda pl: pl.graph_xray())
        data["city"] = cid
        return JSONResponse(data)

    async def api_simulate(request: Request):
        try:
            body = await request.json()
        except (json.JSONDecodeError, ValueError):
            return JSONResponse({"error": "Invalid JSON body"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "JSON body must be an object"}, status_code=400)
        cid, _ = _resolve_city(body.get("city"))
        raw_pairs = body.get("pairs")
        pairs: list[tuple[int, int]] | None = None
        if raw_pairs is not None:
            if not isinstance(raw_pairs, list) or not raw_pairs or len(raw_pairs) > 6:
                return JSONResponse({"error": "'pairs' must be a list of 1 to 6 [a_id, b_id] pairs"}, status_code=400)
            pairs = []
            for item in raw_pairs:
                if not isinstance(item, (list, tuple)) or len(item) != 2:
                    return JSONResponse({"error": "Each pair must be [a_id, b_id]"}, status_code=400)
                try:
                    pairs.append((int(item[0]), int(item[1])))
                except (TypeError, ValueError):
                    return JSONResponse({"error": "Block IDs in 'pairs' must be integers"}, status_code=400)
        where = str(body.get("where") or "").strip() or None
        try:
            top_n = max(1, min(6, int(body.get("top_n", 1))))
        except (TypeError, ValueError):
            return JSONResponse({"error": "Invalid 'top_n'"}, status_code=400)
        try:
            data = await workers[cid].arun(
                lambda pl: pl.simulate_nonstop_crossing(pairs=pairs, top_n=top_n, where=where, geometry=True)
            )
            data["city"] = cid
            return JSONResponse(data)
        except LookupError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def api_cypher(request: Request):
        try:
            body = await request.json()
        except (json.JSONDecodeError, ValueError):
            return JSONResponse({"error": "Invalid JSON body"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "JSON body must be an object"}, status_code=400)
        query = str(body.get("query", "")).strip()
        target = str(body.get("target") or "city").strip().lower()
        if target not in ("city", "memory"):
            return JSONResponse({"error": "target must be 'city' or 'memory'"}, status_code=400)
        cid, meta = _resolve_city(body.get("city"))
        try:
            if target == "memory":
                res = memory.run_readonly_cypher(query)
                res["target"] = "memory"
                res["store"] = Path(resolved_memory).name
            else:
                res = await workers[cid].arun(lambda pl: pl.run_readonly_cypher(query))
                res["target"] = "city"
                res["city"] = cid
                res["store"] = Path(meta["store"]).name
            return JSONResponse(res)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except Exception as exc:
            return JSONResponse({"error": f"Cypher error: {exc}"}, status_code=400)

    async def api_gpx(request: Request):
        try:
            body = await request.json()
        except (json.JSONDecodeError, ValueError):
            return JSONResponse({"error": "Invalid JSON body"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "JSON body must be an object"}, status_code=400)
        raw_line = body.get("line")
        name = str(body.get("name") or "repeats")
        if not isinstance(raw_line, list) or not raw_line:
            return JSONResponse({"error": "Empty or invalid 'line'"}, status_code=400)
        clean_line: list[list[float]] = []
        for pt in raw_line:
            if not isinstance(pt, (list, tuple)) or len(pt) != 2:
                return JSONResponse({"error": "Each point in 'line' must be a [lat, lon] pair"}, status_code=400)
            try:
                lat_v, lon_v = float(pt[0]), float(pt[1])
            except (TypeError, ValueError):
                return JSONResponse({"error": "Coordinates in 'line' must be numeric"}, status_code=400)
            if not (math.isfinite(lat_v) and math.isfinite(lon_v)):
                return JSONResponse({"error": "Coordinates in 'line' must be finite"}, status_code=400)
            clean_line.append([lat_v, lon_v])
        xml = to_gpx(clean_line, name)
        return Response(
            content=xml,
            media_type="application/gpx+xml",
            headers={"Content-Disposition": 'attachment; filename="repeats-workout.gpx"'},
        )

    routes = [
        Route("/api/health", health, methods=["GET"]),
        Route("/api/session", api_session, methods=["GET"]),
        Route("/api/coach", api_coach, methods=["POST"]),
        Route("/api/memory", api_memory, methods=["GET", "DELETE"]),
        Route("/api/xray", api_xray, methods=["GET"]),
        Route("/api/simulate", api_simulate, methods=["POST"]),
        Route("/api/cypher", api_cypher, methods=["POST"]),
        Route("/api/gpx", api_gpx, methods=["POST"]),
        Mount("/", app=StaticFiles(directory=str(_web_dir()), html=True), name="web"),
    ]
    return Starlette(routes=routes)


def run_server(store: str, host: str = "127.0.0.1", port: int = 8766):
    import uvicorn

    app = create_app(store)
    uvicorn.run(app, host=host, port=port, log_level="info")
