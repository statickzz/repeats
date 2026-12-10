"""Local web server (`repeats ui`) exposing the full Relate graph and Gemini ADK Coach."""
from __future__ import annotations

import os
from pathlib import Path

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from .agent import ask_coach
from .planner import Planner, to_gpx


def _web_dir() -> Path:
    here = Path(__file__).resolve()
    for parent in (here.parents[2], Path.cwd()):
        cand = parent / "web"
        if cand.is_dir():
            return cand
    raise FileNotFoundError("web/ directory not found")


def create_app(store: str) -> Starlette:
    store_path = str(Path(store).resolve())

    def stats() -> dict:
        pl = Planner(store_path)
        try:
            j = pl._q("MATCH (j:Junction) RETURN count(j) AS n")[0]["n"]
            r = pl._q("MATCH ()-[r:RUN]->() RETURN count(r) AS n")[0]["n"]
            p = pl._q("MATCH (p:Place) RETURN count(p) AS n")[0]["n"]
            return {"junctions": j, "run": r, "places": p}
        finally:
            pl.close()

    graph_stats = stats()

    async def health(_request: Request):
        return JSONResponse({
            "mode": "local",
            "store": Path(store_path).name,
            "has_gemini_key": bool(os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")),
            **graph_stats,
        })

    async def api_session(request: Request):
        q = request.query_params
        where = q.get("where", "").strip()
        if not where:
            return JSONResponse({"error": "Missing 'where' parameter"}, status_code=400)
        kind = q.get("kind", "intervals")
        length = int(q.get("length", 5000 if kind == "long" else 900))
        lit_priority = q.get("lit", "false").lower() in ("1", "true", "yes")
        surface = q.get("surface", "any")
        pl = Planner(store_path)
        try:
            plan = pl.session(
                where, kind=kind, length=length, geometry=True,
                lit_priority=lit_priority, surface=surface, include_trace=True,
            )
            return JSONResponse(plan)
        except LookupError as e:
            return JSONResponse({"error": str(e)}, status_code=404)
        finally:
            pl.close()

    async def api_coach(request: Request):
        body = await request.json()
        prompt = str(body.get("prompt", "")).strip()
        if not prompt:
            return JSONResponse({"error": "Missing 'prompt'"}, status_code=400)
        api_key = body.get("api_key") or None
        model = body.get("model") or "gemini-2.5-flash"
        session_id = body.get("session_id") or None
        result = await ask_coach(store_path, prompt, api_key=api_key, model=model, session_id=session_id)
        return JSONResponse(result)

    async def api_gpx(request: Request):
        body = await request.json()
        line = body.get("line") or []
        name = str(body.get("name") or "repeats")
        if not line:
            return JSONResponse({"error": "Empty line"}, status_code=400)
        xml = to_gpx(line, name)
        return Response(
            content=xml,
            media_type="application/gpx+xml",
            headers={"Content-Disposition": 'attachment; filename="repeats-workout.gpx"'},
        )

    routes = [
        Route("/api/health", health, methods=["GET"]),
        Route("/api/session", api_session, methods=["GET"]),
        Route("/api/coach", api_coach, methods=["POST"]),
        Route("/api/gpx", api_gpx, methods=["POST"]),
        Mount("/", app=StaticFiles(directory=str(_web_dir()), html=True), name="web"),
    ]
    return Starlette(routes=routes)


def run_server(store: str, host: str = "127.0.0.1", port: int = 8766):
    import uvicorn

    app = create_app(store)
    uvicorn.run(app, host=host, port=port, log_level="info")
