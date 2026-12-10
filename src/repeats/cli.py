"""Command line: repeats place|stretch|hills|long|session|coach|ui|serve.

Examples
  repeats session "parc du mirail" --kind hills
  repeats stretch "quinconces" --length 900 --gpx stretch.gpx
  repeats coach "4x4 min at 4:15/km tonight near Champ de Mars"
  repeats ui --port 8766
  repeats serve
"""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import sys

from .agent import ask_coach
from .mcp_server import main as serve, slim
from .planner import Planner, _hill_bounds, to_gpx


def resolve_cli_store(cmd: str, explicit_store: str | None) -> str:
    """Honor an explicit --store flag; otherwise prefer Paris when available."""
    if explicit_store:
        return explicit_store
    if Path("data/paris.rl").exists():
        return "data/paris.rl"
    return "data/bordeaux.rl"


def main(argv=None):
    ap = argparse.ArgumentParser(prog="repeats", description="Where to run today's session, from a running graph.")
    ap.add_argument("--store", default=None, help="path to the Relate store (.rl)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve", help="MCP server on stdio")

    p_ui = sub.add_parser("ui", help="launch the local web app with the full graph and AI coach")
    p_ui.add_argument("--host", default="127.0.0.1")
    p_ui.add_argument("--port", type=int, default=8766)

    p_coach = sub.add_parser("coach", help="ask the AI coach in natural language")
    p_coach.add_argument("prompt", help="workout request in French or English")
    p_coach.add_argument("--model", default="gemini-3.5-flash-lite")
    p_coach.add_argument("--gpx", help="write the chosen segment as a GPX file")
    p_coach.add_argument("--memory", help="path to runner memory Relate store (.rl)")

    p = sub.add_parser("place", help="resolve a place or street name")
    p.add_argument("query")
    for name, text in (
        ("stretch", "uninterrupted stretch for intervals"),
        ("hills", "climbs for hill repeats"),
        ("long", "long run without traffic lights"),
        ("session", "a whole session"),
    ):
        p = sub.add_parser(name, help=text)
        p.add_argument("where", help="place name or 'lat,lon'")
        default_len = 5000 if name == "long" else (None if name == "hills" else 900)
        p.add_argument("--length", type=int, default=default_len, help="metres")
        p.add_argument("--lit", action="store_true", help="prioritize lit segments")
        p.add_argument("--surface", choices=["any", "paved", "soft"], default="any")
        p.add_argument("--gpx", help="write the main part as a GPX file")
        if name == "session":
            p.add_argument("--kind", choices=["intervals", "hills", "long"], default="intervals")
    a = ap.parse_args(argv)
    store = resolve_cli_store(a.cmd, a.store)
    if a.cmd == "serve":
        return serve([store])
    if a.cmd == "ui":
        from .server import run_server

        return run_server(store, host=a.host, port=a.port)
    if a.cmd == "coach":
        from .cities import discover_cities

        cities, cid = discover_cities(store)
        meta = cities[cid]
        kwargs = {
            "model": a.model,
            "city_name": meta["name"],
            "default_where": meta["default_where"],
        }
        if a.memory:
            kwargs["memory_store"] = a.memory
        res = asyncio.run(ask_coach(meta["store"], a.prompt, **kwargs))
        main_part = (res.get("plan") or {}).get("main")
        if a.gpx and main_part and main_part.get("line"):
            with open(a.gpx, "w", encoding="utf-8") as f:
                f.write(to_gpx(main_part["line"], f"coach {a.prompt[:40]}"))
            print(f"GPX written to {a.gpx}", file=sys.stderr)
        print(json.dumps(slim(res), ensure_ascii=False, indent=2))
        return

    pl = Planner(store)
    try:
        if a.cmd == "place":
            out = main_part = pl.find_place(a.query)
            a.gpx = None
        elif a.cmd == "session":
            out = pl.session(
                a.where, kind=a.kind, length=a.length, geometry=bool(a.gpx),
                lit_priority=a.lit, surface=a.surface,
            )
            main_part = out.get("main")
        else:
            loc = pl.locate(a.where)
            if a.cmd == "stretch":
                found = pl.stretches(
                    loc["lat"], loc["lon"], length=a.length, geometry=bool(a.gpx),
                    lit_priority=a.lit, surface=a.surface,
                )
            elif a.cmd == "hills":
                min_m, max_m = _hill_bounds(a.length)
                found = (
                    pl.hills(place=loc["park"]["id"], min_m=min_m, max_m=max_m, geometry=bool(a.gpx))
                    if loc.get("park") else []
                ) or pl.hills(loc["lat"], loc["lon"], min_m=min_m, max_m=max_m, geometry=bool(a.gpx))
            else:
                r = pl.long_route(loc["lat"], loc["lon"], one_way_m=a.length, geometry=bool(a.gpx))
                found = [r] if r else []
            out = {"resolved": loc["evidence"], "results": found}
            main_part = found[0] if found else None
        if a.gpx and main_part and main_part.get("line"):
            with open(a.gpx, "w", encoding="utf-8") as f:
                f.write(to_gpx(main_part["line"], f"{a.cmd} {a.where}"))
            print(f"GPX written to {a.gpx}", file=sys.stderr)
        print(json.dumps(slim(out), ensure_ascii=False, indent=2))
    except LookupError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
    finally:
        pl.close()


if __name__ == "__main__":
    main()
