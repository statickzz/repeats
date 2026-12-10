"""AI Running Coach powered by Google ADK + Gemini with persistent Relate graph memory.

Uses a warm StoreWorker for the read-only city topology graph and a writable
RunnerMemory Relate graph for cross-session preferences, avoided spots, and
logged workouts. Falls back to a stateful local workout parser when no Gemini
API key is configured.
"""
from __future__ import annotations

import os
import re
import unicodedata
import uuid

from .mcp_server import slim
from .memory import DEFAULT_MEMORY_STORE, get_runner_memory
from .planner import compute_block_length
from .store import get_store_worker

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

KNOWN_PLACES = (
    "parc des buttes-chaumont", "buttes-chaumont", "buttes chaumont", "jardin du luxembourg",
    "luxembourg", "bois de boulogne", "bois de vincennes", "quai de la tournelle",
    "quais de seine", "champs-elysees", "champs elysees", "montmartre", "parc monceau",
    "parc montsouris", "canal saint-martin", "tuileries", "jardin des tuileries",
    "champ de mars", "place de la concorde", "concorde", "bastille", "republique",
    "trocadero", "bercy", "la villette",
    "parc du mirail", "parc de la mairie", "parc bordelais", "jardin public",
    "bordeaux riverfront", "riverfront", "quais de bordeaux", "quai des chartrons",
    "place des quinconces", "quinconces", "chartrons", "bastide", "lormont", "cenon",
    "floirac", "mirail", "victoire", "merignac", "talence", "pessac", "begles",
    "darwin", "bordeaux lac", "quais",
)

COACH_INSTRUCTION_TEMPLATE = """You are repeats, an expert running coach backed by two local Relate graph databases:
1. A read-only city street-topology graph of {city_name} (uninterrupted blocks, hills, traffic-light-free routes, athletics tracks, parks, water fountains, toilets, tram stops).
2. A persistent read-write Runner Memory graph storing the user's preferences, avoided spots, and workout history.

Rules:
- Always call the provided graph tools before answering. Never invent street names, distances, or elevation numbers.
- Always reply in clean, concise English and NEVER use emojis.
- On the first turn of a session, check `get_runner_profile` so you respect saved preferences (such as preferred surface, night lighting, or avoided spots).
- Whenever the user states a lasting preference, call `remember_preference` using ONLY canonical keys: `lit_priority` ("true"/"false"), `surface` ("soft"/"paved"/"any"), `target_pace` (e.g. "4:15/km"), or `home_area`. For places to avoid, call `avoid_place`.
- When the user asks for athletics tracks or a 400 m oval, call `find_tracks`. Note that `is_oval: true` means the track geometry is a closed loop/oval, NOT that the facility is closed to the public.
- When planning a workout (intervals, hills, or long run):
  - For intervals, compute block length if duration and pace are given (e.g. 4 min at 4:15/km = 941 m).
  - For long runs (`kind="long"`), the route is OUT-AND-BACK, so ALWAYS pass `length_m = total_distance_m / 2` (for a "10 km long run", pass `length_m=5000`, NOT `10000`).
  - Apply saved preferences unless overridden, and call `plan_session`.
- Support multi-turn adjustments cleanly: carry over unchanged parameters from earlier turns and call `plan_session` again.
- In your reply, name the chosen spot, cite the key numbers (distance, elevation, car-free %, avoided traffic lights, approach, nearby water/toilets/tram, full workout volume), and briefly explain how the Relate graph connected the context."""

_LOCAL_SESSIONS: dict[str, dict] = {}
_ADK_SESSION_SERVICE = None


def _ascii_lower(text: str) -> str:
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()


def parse_workout_prompt(prompt: str, previous: dict | None = None,
                         default_where: str = "quinconces",
                         saved_prefs: dict[str, str] | None = None) -> dict:
    """Extract structured workout parameters, merging onto a previous turn and saved runner preferences."""
    low = _ascii_lower(prompt)
    prefs = saved_prefs or {}
    default_lit = str(prefs.get("lit_priority", "")).lower() in ("true", "yes", "1")
    default_surface = prefs.get("surface") if prefs.get("surface") in ("paved", "soft") else "any"

    base = dict(previous) if previous else {
        "where": default_where,
        "kind": "intervals",
        "length_m": 900,
        "lit_priority": default_lit,
        "surface": default_surface,
        "reps": None,
        "block_note": None,
        "wants_tracks": False,
    }

    wants_tracks = bool(re.search(r"\b(track|tracks|oval|piste|pistes|stade|athletics)\b", low))

    explicit_kind = None
    if re.search(r"\b(cote|cotes|hill|hills|montee|climb|denivele|d\+)\b", low):
        explicit_kind = "hills"
    elif re.search(r"\b(sortie longue|long run|endurance|footing|aller[- ]retour|out and back)\b", low):
        explicit_kind = "long"
    elif re.search(r"\b(fractionne|interval|intervals|seuil|vma|norvegien|plat|flat|blocs|bloc|blocks|block)\b", low) or re.search(r"\b\d{1,2}\s*[x×]\s*\d", low):
        explicit_kind = "intervals"

    kind = explicit_kind or base["kind"]
    length_m = base["length_m"]
    if explicit_kind and (not previous or explicit_kind != base["kind"]):
        length_m = 5000 if kind == "long" else 900

    reps = base.get("reps")
    reps_m = re.search(r"\b(\d{1,2})\s*[x×]\s*\d", low) or re.search(r"\b(\d{1,2})\s*(?:reps|repetitions|blocs|blocks|cotes|hills|series)\b", low)
    if reps_m:
        reps = max(1, min(20, int(reps_m.group(1))))

    block_note = None
    dur_m = re.search(r"(?:\d+\s*[x×]\s*)?(\d+)\s*(?:min|mn|')\b", low)
    pace_m = re.search(r"(\d)[:'m](\d{2})\s*(?:/\s*km|au\s*km|min/km)?", low)
    if dur_m and pace_m and kind == "intervals":
        duration_s = int(dur_m.group(1)) * 60
        pace_s = int(pace_m.group(1)) * 60 + int(pace_m.group(2))
        if 150 <= pace_s <= 600 and 30 <= duration_s <= 1800:
            length_m = compute_block_length(duration_s, pace_s)
            block_note = f"{dur_m.group(1)} min @ {pace_m.group(1)}:{pace_m.group(2)}/km -> {length_m} m"
    else:
        km_m = re.search(r"(\d+(?:[.,]\d+)?)\s*km\b", low)
        m_m = re.search(r"(?:\d+\s*[x×]\s*)?(\d{3,4})\s*m\b", low)
        if km_m:
            km = float(km_m.group(1).replace(",", "."))
            if km >= 4 and not explicit_kind and not re.search(r"\b(fractionne|interval|seuil|vma|norvegien)\b", low):
                kind = "long"
            if kind == "long":
                one_way = km * 1000 if re.search(r"\b(aller simple|one[- ]way)\b", low) else km * 500
                length_m = int(max(2000, min(12000, round(one_way))))
            else:
                length_m = int(max(200, min(3000, round(km * 1000))))
        elif m_m and kind == "intervals":
            length_m = int(max(200, min(3000, int(m_m.group(1)))))

    lit_priority = base["lit_priority"]
    if re.search(r"\b(soir|nuit|eclaire|eclairee|night|tonight|evening|dark|lit|lamp)\b", low):
        lit_priority = True
    elif re.search(r"\b(jour|matin|midi|day|daytime|morning)\b", low):
        lit_priority = False

    surface = base["surface"]
    if re.search(r"\b(souple|terre|chemin|trail|trails|soft|gravel|dirt)\b", low):
        surface = "soft"
    elif re.search(r"\b(bitume|asphalte|route|paved|asphalt)\b", low):
        surface = "paved"

    where = None
    for place in KNOWN_PLACES:
        if place in low:
            where = "quai des chartrons" if place in ("bordeaux riverfront", "riverfront", "quais de bordeaux", "quais") else place
            break
    if not where:
        loc_m = re.search(
            r"\b(?:vers|pres de|autour de|autour du|au|aux|a|near|around|along|from|in|at)\s+(?:le |la |les |l'|the )?"
            r"([a-z0-9][a-z0-9 '\-]{2,32}?)(?:,|\.|;|\b(?:avec|sans|plat|eclaire|ce soir|pour|et|with|without|flat|lit|tonight)\b|$)",
            low,
        )
        if loc_m:
            cand = loc_m.group(1).strip()
            if not re.fullmatch(r"\d+(?::\d{2})?(?:\s*km|\s*m)?", cand) and cand not in ("night", "same area", "the same area"):
                where = cand
    if not where:
        where = base["where"]

    return {
        "where": where,
        "kind": kind,
        "length_m": length_m,
        "lit_priority": lit_priority,
        "surface": surface,
        "reps": reps,
        "block_note": block_note,
        "wants_tracks": wants_tracks,
    }


def _extract_preference_updates(prompt: str) -> list[tuple[str, str]]:
    """Detect explicit preference statements in local-fallback mode."""
    low = _ascii_lower(prompt)
    if not re.search(r"\b(remember|prefer|always|usually|save my|note that|je prefere|retiens|toujours)\b", low):
        return []
    updates: list[tuple[str, str]] = []
    if re.search(r"\b(night|evening|lit|soir|nuit|eclaire)\b", low):
        updates.append(("lit_priority", "true"))
    if re.search(r"\b(soft|trail|trails|park|terre|souple)\b", low):
        updates.append(("surface", "soft"))
    elif re.search(r"\b(paved|asphalt|bitume)\b", low):
        updates.append(("surface", "paved"))
    pace_m = re.search(r"(\d)[:'m](\d{2})\s*(?:/\s*km|min/km)", low)
    if pace_m:
        updates.append(("target_pace", f"{pace_m.group(1)}:{pace_m.group(2)}/km"))
    return updates


def _format_local_answer(prompt: str, parsed: dict, plan: dict | None,
                         saved_updates: list[tuple[str, str]] | None = None,
                         tracks: list[dict] | None = None) -> str:
    parts = []
    if saved_updates:
        summary = ", ".join(f"{k}={v}" for k, v in saved_updates)
        parts.append(f"Saved to your Relate runner memory ({summary}).")
    if tracks:
        top_t = ", ".join(f"{t['name']} ({t['len_m']} m, {int(t['from_m'])} m away)" for t in tracks[:3])
        parts.append(f"Nearby athletics tracks: {top_t}.")
    plan = plan or {}
    main = plan.get("main")
    if not main:
        if parts:
            return " ".join(parts)
        return f"No matching workout segment was found near '{parsed['where']}'."
    along = ", ".join(main.get("along", [])[:2])
    approach = plan.get("approach")
    amenities = plan.get("amenities") or {}
    comp = plan.get("comparison") or {}
    workout = plan.get("workout") or {}
    if parsed.get("block_note"):
        parts.append(f"Computed block: **{parsed['block_note']}**.")
    if plan["kind"] == "hills":
        parts.append(
            f"Best uninterrupted climb: **{int(main['metres'])} m** (+{main['gain']} m, **{main['grade']}%** avg grade) "
            f"with zero road crossings ({along})."
        )
    elif plan["kind"] == "long":
        parts.append(
            f"Traffic-light-free long run: **{main['metres'] / 1000:.1f} km out** "
            f"(**{main['round_trip_m'] / 1000:.1f} km round trip**), {main['interruptions']} crossings, **0 traffic lights** ({along})."
        )
        if comp.get("type") == "classic_route":
            parts.append(
                f"Compared to a classic GPS route: avoided {comp['traffic_lights']} traffic light(s) and {comp['interruptions']} crossings."
            )
    else:
        parts.append(
            f"Best uninterrupted stretch: **{int(main['metres'])} m** ({main['ele_range']} m elevation range, "
            f"**{round(100 * main['carfree'])}% car-free**, 0 traffic lights) along {along}."
        )
    if workout.get("total_m"):
        parts.append(f"Full workout: **{workout['label']}** (~{workout['total_m'] / 1000:.1f} km total including approach and return).")
    elif approach:
        parts.append(f"Approach: {int(approach['metres'])} m ({approach['interruptions']} crossings).")
    extras = []
    if amenities.get("water_m") is not None:
        extras.append(f"drinking water {int(amenities['water_m'])} m away")
    if amenities.get("toilets_m") is not None:
        extras.append(f"toilets {int(amenities['toilets_m'])} m away")
    if amenities.get("tram"):
        extras.append(f"tram {amenities['tram']['name']} {int(amenities['tram']['m'])} m away")
    if extras:
        parts.append("Nearby: " + ", ".join(extras) + ".")
    return " ".join(parts)


async def ask_coach(store: str, prompt: str, api_key: str | None = None,
                    model: str | None = None, session_id: str | None = None,
                    city_name: str = "Paris", default_where: str = "jardin du luxembourg",
                    memory_store: str = DEFAULT_MEMORY_STORE) -> dict:
    """Answer a runner's request using Google ADK + Gemini or the stateful local fallback."""
    sid = session_id or uuid.uuid4().hex
    key = (api_key or os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
    chosen_model = (model or os.environ.get("GEMINI_MODEL") or "gemini-3.5-flash-lite").strip()

    memory = get_runner_memory(memory_store)
    profile = memory.get_profile()
    prev = _LOCAL_SESSIONS.get(sid)
    parsed = parse_workout_prompt(prompt, previous=prev, default_where=default_where, saved_prefs=profile["preferences"])
    _LOCAL_SESSIONS[sid] = parsed

    if not key:
        return await _run_local_fallback(store, prompt, parsed, sid, default_where, memory)

    try:
        return await _run_gemini_adk(store, prompt, key, chosen_model, parsed, sid, city_name, default_where, memory)
    except Exception as exc:
        fallback = await _run_local_fallback(store, prompt, parsed, sid, default_where, memory)
        fallback["llm_error"] = f"{type(exc).__name__}: {exc}"
        return fallback


async def _run_local_fallback(store: str, prompt: str, parsed: dict, session_id: str,
                              default_where: str, memory) -> dict:
    worker = get_store_worker(store)
    tool_calls: list[dict] = []

    saved_updates = _extract_preference_updates(prompt)
    for k, v in saved_updates:
        memory.set_preference(k, v, note=prompt[:120])
        tool_calls.append({"name": "remember_preference", "args": {"key": k, "value": v}})

    def _query(pl):
        avoided_names = [a["name"] for a in memory.get_profile().get("avoided", [])]
        try:
            plan = pl.session(
                parsed["where"],
                kind=parsed["kind"],
                length=parsed["length_m"],
                geometry=True,
                lit_priority=parsed["lit_priority"],
                surface=parsed["surface"],
                include_trace=True,
                reps=parsed.get("reps"),
                avoided=avoided_names,
            )
            used_where = parsed["where"]
        except LookupError:
            used_where = default_where
            plan = pl.session(
                default_where,
                kind=parsed["kind"],
                length=parsed["length_m"],
                geometry=True,
                lit_priority=parsed["lit_priority"],
                surface=parsed["surface"],
                include_trace=True,
                reps=parsed.get("reps"),
                avoided=avoided_names,
            )
        tracks = []
        if parsed.get("wants_tracks"):
            tracks = pl.tracks(plan["from"]["lat"], plan["from"]["lon"])
        return plan, used_where, tracks

    plan, used_where, tracks = await worker.arun(_query)
    if used_where != parsed["where"]:
        parsed = {**parsed, "where": used_where}
        _LOCAL_SESSIONS[session_id] = parsed
    if tracks:
        plan["tracks"] = tracks
        tool_calls.append({"name": "find_tracks", "args": {"where": used_where}})

    tool_args = {
        "where": parsed["where"],
        "kind": parsed["kind"],
        "length_m": parsed["length_m"],
        "lit_priority": parsed["lit_priority"],
        "surface": parsed["surface"],
    }
    if parsed.get("reps"):
        tool_args["reps"] = parsed["reps"]
    tool_calls.append({"name": "plan_session", "args": tool_args})

    return {
        "session_id": session_id,
        "mode": "local-fallback",
        "model": "local-parser",
        "answer": _format_local_answer(prompt, parsed, plan, saved_updates=saved_updates, tracks=tracks),
        "tool_calls": tool_calls,
        "plan": plan,
        "parsed": parsed,
        "memory": memory.get_profile(),
    }


def _build_adk_tools(store: str, city_name: str, memory, captured: dict) -> list:
    worker = get_store_worker(store)

    def get_runner_profile() -> dict:
        """Read the runner's persistent preferences, avoided places, and recent workout logs from Relate memory."""
        prof = memory.get_profile()
        captured["tool_calls"].append({"name": "get_runner_profile", "args": {}})
        return prof

    def remember_preference(key: str, value: str, note: str = "") -> dict:
        """Persist a runner preference in the Relate memory graph.

        Use canonical keys: 'lit_priority' ('true'/'false'), 'surface' ('soft'/'paved'/'any'),
        'target_pace' (e.g. '4:15/km'), or 'home_area'.
        """
        res = memory.set_preference(key, value, note=note)
        captured["tool_calls"].append({"name": "remember_preference", "args": {"key": res["key"], "value": value}})
        return res

    def avoid_place(name: str, reason: str = "") -> dict:
        """Record a place or park the runner wants to avoid in the Relate memory graph."""
        res = memory.avoid_spot(name, reason=reason)
        captured["tool_calls"].append({"name": "avoid_place", "args": {"name": name, "reason": reason}})
        return res

    def find_place(query: str) -> list[dict]:
        """Resolve a place or street name in the active city graph, including nearby parks and sports grounds."""
        res = worker.run(lambda pl: pl.find_place(query))
        captured["tool_calls"].append({"name": "find_place", "args": {"query": query}})
        return res

    def find_tracks(where: str, radius_m: int = 2500) -> dict:
        """Find nearby athletics tracks (length, surface, lighting, is_oval) around a place or 'lat,lon'."""
        def _op(pl):
            loc = pl.locate(where)
            return {"resolved": loc["evidence"], "tracks": pl.tracks(loc["lat"], loc["lon"], radius=int(radius_m))}

        try:
            res = worker.run(_op)
        except LookupError as exc:
            captured["tool_calls"].append({"name": "find_tracks", "args": {"where": where, "radius_m": int(radius_m)}})
            return {"error": str(exc), "hint": "Call find_place first to resolve a valid place name in this city."}
        captured["tracks"] = res["tracks"]
        captured["tool_calls"].append({"name": "find_tracks", "args": {"where": where, "radius_m": int(radius_m)}})
        return res

    def plan_session(where: str, kind: str = "intervals", length_m: int = 900,
                     lit_priority: bool = False, surface: str = "any", reps: int = 0) -> dict:
        """Plan a complete running session (intervals, hills, or long) with approach, water, toilets, tram, GPS comparison, and graph evidence.

        Args:
            where: Place name, street name, or 'lat,lon' in the active city.
            kind: One of 'intervals', 'hills', or 'long'.
            length_m: Target length in metres. For intervals: single effort block (200-3000). For long runs (out-and-back): ONE-WAY distance = total_m / 2 (e.g. pass 5000 for a 10 km round-trip long run).
            lit_priority: Prioritize lit segments for night/evening runs.
            surface: Preferred surface: 'any', 'paved', or 'soft'.
            reps: Optional number of repetitions (e.g. 4 for 4x4 min, 6 for hill repeats; 0 for default).
        """
        avoided_names = [a["name"] for a in memory.get_profile().get("avoided", [])]
        try:
            full = worker.run(lambda pl: pl.session(
                where, kind=kind, length=int(length_m), geometry=True,
                lit_priority=bool(lit_priority), surface=surface, include_trace=True,
                reps=int(reps) if reps > 0 else None, avoided=avoided_names,
            ))
        except LookupError as exc:
            captured["tool_calls"].append({"name": "plan_session", "args": {"where": where, "kind": kind, "length_m": int(length_m)}})
            return {"error": str(exc), "hint": "Call find_place first to resolve a valid place or street name in this city."}
        captured["plan"] = full
        captured["tool_calls"].append({
            "name": "plan_session",
            "args": {
                "where": where, "kind": kind, "length_m": int(length_m),
                "lit_priority": bool(lit_priority), "surface": surface,
            },
        })
        return slim({k: v for k, v in full.items() if k != "trace"})

    def save_workout(where: str, kind: str, length_m: int, summary: str) -> dict:
        """Save a planned or completed workout into the runner's persistent Relate memory graph."""
        res = memory.log_workout(city=city_name, place=where, kind=kind, length_m=int(length_m), summary=summary)
        captured["tool_calls"].append({"name": "save_workout", "args": {"where": where, "kind": kind, "length_m": int(length_m)}})
        return res

    return [get_runner_profile, remember_preference, avoid_place, find_place, find_tracks, plan_session, save_workout]


async def _run_gemini_adk(store: str, prompt: str, api_key: str, model: str,
                          parsed: dict, session_id: str, city_name: str,
                          default_where: str, memory) -> dict:
    global _ADK_SESSION_SERVICE
    from google.adk.agents import LlmAgent
    from google.adk.models.google_llm import Gemini
    from google.adk.runners import Runner
    from google.adk.sessions import InMemorySessionService
    from google.genai import types

    if _ADK_SESSION_SERVICE is None:
        _ADK_SESSION_SERVICE = InMemorySessionService()

    captured: dict = {"plan": None, "tracks": [], "tool_calls": []}
    tools = _build_adk_tools(store, city_name, memory, captured)

    # Pass api_key directly via Gemini.client_kwargs to stay concurrency-safe without mutating os.environ.
    llm = Gemini(model=model, client_kwargs={"api_key": api_key})
    agent = LlmAgent(
        name="repeats_coach",
        model=llm,
        instruction=COACH_INSTRUCTION_TEMPLATE.format(city_name=city_name),
        tools=tools,
    )
    app_name = "repeats"
    user_id = "runner"
    existing = await _ADK_SESSION_SERVICE.get_session(app_name=app_name, user_id=user_id, session_id=session_id)
    if existing is None:
        await _ADK_SESSION_SERVICE.create_session(app_name=app_name, user_id=user_id, session_id=session_id)
    runner = Runner(agent=agent, app_name=app_name, session_service=_ADK_SESSION_SERVICE)
    message = types.Content(role="user", parts=[types.Part(text=prompt)])

    answer_parts: list[str] = []
    async for event in runner.run_async(user_id=user_id, session_id=session_id, new_message=message):
        if event.content and event.content.parts:
            for part in event.content.parts:
                if getattr(part, "text", None) and event.is_final_response():
                    answer_parts.append(part.text)

    plan = captured["plan"]
    if plan is None:
        if captured["tracks"]:
            plan = {"kind": "tracks", "main": None, "options": [], "tracks": captured["tracks"], "evidence": [], "graph_hops": [], "trace": []}
        elif not captured["tool_calls"]:
            fallback = await _run_local_fallback(store, prompt, parsed, session_id, default_where, memory)
            plan = fallback["plan"]
    elif captured["tracks"]:
        plan["tracks"] = captured["tracks"]

    answer = "\n".join(answer_parts).strip()
    if not answer:
        if plan is not None:
            answer = _format_local_answer(prompt, parsed, plan, tracks=captured["tracks"])
        elif captured["tool_calls"]:
            names = ", ".join(t["name"] for t in captured["tool_calls"])
            answer = f"Updated via {names}."
        else:
            answer = "No matching workout found."
    return {
        "session_id": session_id,
        "mode": "gemini-adk",
        "model": model,
        "answer": answer,
        "tool_calls": captured["tool_calls"],
        "plan": plan,
        "parsed": parsed,
        "memory": memory.get_profile(),
    }
