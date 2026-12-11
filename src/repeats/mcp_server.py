"""MCP server (stdio) with purpose-built tools over the running graph and runner memory.

Relate's own `relate serve --mcp` hands an agent raw Cypher: in our tests it returned
100,000 rows uncapped and had no time bound. These tools wrap vetted statements instead,
and every answer is a few kilobytes at most.

Run: python -m repeats.mcp_server <store.rl>
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from .memory import RunnerMemory, default_memory_store_for
from .planner import Planner, _matches_avoided, compute_block_length, to_gpx

WHERE = {"type": "string", "description": "A place or street name (typos tolerated), or 'lat,lon'."}
SURFACE = {"type": "string", "enum": ["any", "paved", "soft"], "default": "any"}
TOOLS = [
    {
        "name": "find_place",
        "description": "Resolve a place or street name to named places in the graph, each with nearby parks and sports grounds.",
        "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
    },
    {
        "name": "find_interval_stretch",
        "description": "Find uninterrupted stretches (no road crossing, no traffic light) of a given length for interval "
                       "training, flattest and most car-free first. Optionally prioritize lighting or surface.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "where": WHERE,
                "length_m": {"type": "integer", "minimum": 200, "maximum": 3000, "default": 900},
                "duration_s": {"type": "integer", "minimum": 30, "maximum": 1200},
                "pace_sec_per_km": {"type": "integer", "minimum": 150, "maximum": 600},
                "lit_priority": {"type": "boolean", "default": False},
                "surface": SURFACE,
            },
            "required": ["where"],
        },
    },
    {
        "name": "find_hills",
        "description": "Find uninterrupted climbs of 150 to 400 m for hill repeats, biggest elevation gain first. "
                       "If the place is or neighbours a park, climbs inside that park come first.",
        "inputSchema": {"type": "object", "properties": {"where": WHERE}, "required": ["where"]},
    },
    {
        "name": "plan_long_run",
        "description": "Plan a one-way route of a given length that never meets a traffic light; the run is out and back.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "where": WHERE,
                "one_way_km": {"type": "number", "minimum": 2, "maximum": 12, "default": 5},
            },
            "required": ["where"],
        },
    },
    {
        "name": "find_tracks",
        "description": "Find nearby athletics tracks (surface, lighting, length) around a place or 'lat,lon'.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "where": WHERE,
                "radius_m": {"type": "integer", "minimum": 300, "maximum": 8000, "default": 2500},
            },
            "required": ["where"],
        },
    },
    {
        "name": "plan_session",
        "description": "Plan a whole session: resolves the place, picks the main part (intervals, hills or long), adds "
                       "approach, water, toilets, tram stop, shortest-path comparison, and graph evidence.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "where": WHERE,
                "kind": {"type": "string", "enum": ["intervals", "hills", "long"]},
                "length_m": {
                    "type": "integer", "minimum": 200, "maximum": 12000, "default": 900,
                    "description": "Block length for intervals (200-3000 m), or ONE-WAY distance = total_m / 2 for out-and-back long runs (e.g. 5000 for 10 km).",
                },
                "duration_s": {"type": "integer", "minimum": 30, "maximum": 1200},
                "pace_sec_per_km": {"type": "integer", "minimum": 150, "maximum": 600},
                "lit_priority": {"type": "boolean", "default": False},
                "surface": SURFACE,
                "reps": {"type": "integer", "minimum": 1, "maximum": 20},
            },
            "required": ["where", "kind"],
        },
    },
    {
        "name": "export_gpx",
        "description": "Export the recommended workout segment as a GPX file ready for a GPS watch (Garmin, Coros, Strava). "
                       "Writes to output_path if given, otherwise returns point count and GPX XML.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "where": WHERE,
                "kind": {"type": "string", "enum": ["intervals", "hills", "long"], "default": "intervals"},
                "length_m": {
                    "type": "integer", "minimum": 200, "maximum": 12000, "default": 900,
                    "description": "Block length for intervals (200-3000 m), or ONE-WAY distance = total_m / 2 for out-and-back long runs (e.g. 5000 for 10 km).",
                },
                "lit_priority": {"type": "boolean", "default": False},
                "surface": SURFACE,
                "output_path": {"type": "string"},
            },
            "required": ["where"],
        },
    },
    {
        "name": "get_runner_profile",
        "description": "Read the runner's persistent preferences, avoided spots, and recent workouts from Relate graph memory.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "remember_preference",
        "description": "Store a runner preference in persistent Relate graph memory (canonical keys: lit_priority, surface, target_pace, home_area).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "key": {"type": "string"},
                "value": {"type": "string"},
                "note": {"type": "string", "default": ""},
            },
            "required": ["key", "value"],
        },
    },
    {
        "name": "avoid_place",
        "description": "Record a place or park the runner wants to avoid in persistent Relate graph memory; future route searches exclude it.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "reason": {"type": "string", "default": ""},
            },
            "required": ["name"],
        },
    },
    {
        "name": "save_workout",
        "description": "Log a planned or completed workout into persistent Relate graph memory.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "city": {"type": "string", "default": "Paris"},
                "where": WHERE,
                "kind": {"type": "string", "enum": ["intervals", "hills", "long"]},
                "length_m": {"type": "integer", "minimum": 100, "maximum": 50000},
                "summary": {"type": "string"},
            },
            "required": ["where", "kind", "length_m", "summary"],
        },
    },
    {
        "name": "simulate_nonstop_crossing",
        "description": "Simulate a nonstop crossing (footbridge, underpass, or car-free street) at 1 to 6 bottleneck "
                       "traffic lights inside a rolled-back Relate transaction. A plain crossing still stops runners once "
                       "its light is gone. Returns the merged uninterrupted areas and the new nonstop [:RUN] routes.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "where": {"type": "string", "description": "Optional place or street near a bottleneck light."},
                "top_n": {"type": "integer", "minimum": 1, "maximum": 6, "default": 1},
            },
        },
    },
]


def slim(item):
    """Drop internal ids and geometry so an answer stays small."""
    if isinstance(item, dict):
        return {k: slim(v) for k, v in item.items() if k not in ("ids", "line", "full_line", "profile", "signal_points", "unlocked_line")}
    if isinstance(item, list):
        return [slim(v) for v in item]
    return item


def _resolve_length(args: dict, default: int = 900) -> int:
    if args.get("duration_s") and args.get("pace_sec_per_km"):
        return compute_block_length(int(args["duration_s"]), int(args["pace_sec_per_km"]))
    return int(args.get("length_m", default))


def _memory_defaults(memory: RunnerMemory | None, args: dict) -> tuple[list[str], bool, str]:
    prof = memory.get_profile() if memory else {}
    prefs = prof.get("preferences") or {}
    avoided = [a["name"] for a in prof.get("avoided") or []]
    if "lit_priority" in args and args["lit_priority"] is not None:
        lit = bool(args["lit_priority"])
    else:
        lit = str(prefs.get("lit_priority", "")).lower() in ("true", "yes", "1")
    if args.get("surface") in ("any", "paved", "soft"):
        surface = str(args["surface"])
    else:
        surface = prefs.get("surface") if prefs.get("surface") in ("paved", "soft") else "any"
    return avoided, lit, surface


def _safe_gpx_path(raw_path: str) -> Path:
    """Confine MCP GPX writes to REPEATS_EXPORT_DIR (or CWD) with a .gpx suffix."""
    base = Path(os.environ.get("REPEATS_EXPORT_DIR") or Path.cwd()).resolve()
    candidate = Path(raw_path)
    resolved = (candidate if candidate.is_absolute() else base / candidate).resolve()
    try:
        resolved.relative_to(base)
    except ValueError as exc:
        raise ValueError(f"output_path must reside inside {base}") from exc
    if resolved.suffix.lower() != ".gpx":
        raise ValueError("output_path must end with .gpx")
    return resolved


def run_tool(planner: Planner, name: str, args: dict, memory: RunnerMemory | None = None):
    if name == "find_place":
        return planner.find_place(args["query"])
    if name == "find_interval_stretch":
        loc = planner.locate(args["where"])
        length = _resolve_length(args, 900)
        avoided, lit, surface = _memory_defaults(memory, args)
        return {
            "resolved": loc["evidence"],
            "target_length_m": length,
            "stretches": planner.stretches(
                loc["lat"], loc["lon"], length=length,
                lit_priority=lit, surface=surface, avoided=avoided,
            ),
        }
    if name == "find_hills":
        loc = planner.locate(args["where"])
        avoided, _, _ = _memory_defaults(memory, args)
        found = []
        if loc.get("park") and not _matches_avoided({"start": {"place": loc["park"]["name"]}}, avoided):
            found = planner.hills(place=loc["park"]["id"], avoided=avoided)
        scope = f"inside {loc['park']['name']}" if found else "within 1.5 km"
        return {
            "resolved": loc["evidence"],
            "scope": scope,
            "hills": found or planner.hills(loc["lat"], loc["lon"], avoided=avoided),
        }
    if name == "plan_long_run":
        loc = planner.locate(args["where"])
        avoided, _, _ = _memory_defaults(memory, args)
        return {
            "resolved": loc["evidence"],
            "route": planner.long_route(
                loc["lat"], loc["lon"], one_way_m=1000 * float(args.get("one_way_km", 5)), avoided=avoided,
            ),
        }
    if name == "find_tracks":
        loc = planner.locate(args["where"])
        return {
            "resolved": loc["evidence"],
            "tracks": planner.tracks(loc["lat"], loc["lon"], radius=int(args.get("radius_m", 2500))),
        }
    if name == "plan_session":
        length = _resolve_length(args, 900)
        avoided, lit, surface = _memory_defaults(memory, args)
        reps = int(args["reps"]) if args.get("reps") else None
        return planner.session(
            args["where"],
            kind=args["kind"],
            length=length,
            lit_priority=lit,
            surface=surface,
            reps=reps,
            avoided=avoided,
        )
    if name == "export_gpx":
        kind = args.get("kind", "intervals")
        length = _resolve_length(args, 5000 if kind == "long" else 900)
        avoided, lit, surface = _memory_defaults(memory, args)
        plan = planner.session(
            args["where"],
            kind=kind,
            length=length,
            geometry=True,
            lit_priority=lit,
            surface=surface,
            avoided=avoided,
        )
        main = plan.get("main")
        if not main or not main.get("line"):
            raise LookupError(f"no runnable {kind} segment found near {args['where']!r}")
        gpx = to_gpx(main["line"], f"repeats {kind} {args['where']}")
        out = {
            "kind": kind,
            "metres": main["metres"],
            "points": len(main["line"]),
            "evidence": plan["evidence"],
        }
        if args.get("output_path"):
            dest = _safe_gpx_path(str(args["output_path"]))
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(gpx, encoding="utf-8")
            out["written_to"] = str(dest)
        else:
            out["gpx"] = gpx
        return out
    if name == "get_runner_profile":
        return memory.get_profile() if memory else {"preferences": {}, "avoided": [], "recent_workouts": []}
    if name == "remember_preference":
        if not memory:
            raise RuntimeError("runner memory store is not attached")
        return memory.set_preference(args["key"], args["value"], note=str(args.get("note", "")))
    if name == "avoid_place":
        if not memory:
            raise RuntimeError("runner memory store is not attached")
        return memory.avoid_spot(args["name"], reason=str(args.get("reason", "")))
    if name == "save_workout":
        if not memory:
            raise RuntimeError("runner memory store is not attached")
        return memory.log_workout(
            city=str(args.get("city", "Paris")),
            place=args["where"],
            kind=args["kind"],
            length_m=int(args["length_m"]),
            summary=args["summary"],
        )
    if name == "simulate_nonstop_crossing":
        return planner.simulate_nonstop_crossing(
            top_n=int(args.get("top_n", 1)),
            where=str(args["where"]).strip() if args.get("where") else None,
            geometry=False,
        )
    raise KeyError(name)


def main(argv=None):
    argv = argv if argv is not None else sys.argv[1:]
    default_store = "data/paris.rl" if Path("data/paris.rl").exists() else "data/bordeaux.rl"
    store_path = argv[0] if len(argv) >= 1 else default_store
    planner = Planner(store_path)
    memory_path = argv[1] if len(argv) > 1 else default_memory_store_for(store_path)
    memory = RunnerMemory(memory_path)
    try:
        for raw in sys.stdin:
            raw = raw.strip()
            if not raw:
                continue
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError as exc:
                sys.stdout.write(
                    json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}}) + "\n"
                )
                sys.stdout.flush()
                continue
            if not isinstance(msg, dict):
                sys.stdout.write(
                    json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}) + "\n"
                )
                sys.stdout.flush()
                continue
            mid, method = msg.get("id"), msg.get("method")
            if mid is None:
                continue
            if method == "initialize":
                result = {
                    "protocolVersion": msg.get("params", {}).get("protocolVersion", "2025-06-18"),
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "repeats", "version": "0.3.0"},
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                params = msg.get("params", {})
                try:
                    out = slim(run_tool(planner, params.get("name"), params.get("arguments") or {}, memory=memory))
                    result = {"content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False)}]}
                except Exception as e:
                    result = {"isError": True, "content": [{"type": "text", "text": f"{type(e).__name__}: {e}"}]}
            else:
                sys.stdout.write(
                    json.dumps({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"unknown method {method}"}}) + "\n"
                )
                sys.stdout.flush()
                continue
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": result}, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    finally:
        planner.close()
        memory.close()


if __name__ == "__main__":
    main()
