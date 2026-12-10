"""AI Running Coach powered by Google ADK + Gemini, with a multi-turn local fallback.

When GEMINI_API_KEY (in .env, environment, or passed explicitly) is available, a
Google ADK LlmAgent maintains multi-turn session history and calls vetted Relate
graph tools. Without an API key, a multi-turn local parser merges follow-up
adjustments onto the previous workout so the demo always works out of the box.

TODO: Add Anthropic (Claude) and OpenAI provider backends behind the same interface.
"""
from __future__ import annotations

import os
import re
import unicodedata
import uuid

from .mcp_server import slim
from .planner import Planner, compute_block_length

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

KNOWN_PLACES = (
    "parc du mirail", "parc de la mairie", "parc bordelais", "jardin public",
    "quais de bordeaux", "quai des chartrons", "place des quinconces", "quinconces",
    "chartrons", "bastide", "lormont", "cenon", "floirac", "mirail", "victoire",
    "merignac", "talence", "pessac", "begles", "darwin", "bordeaux lac", "quais",
)

COACH_INSTRUCTION = """You are repeats, an expert running coach backed by a local Relate graph database of Bordeaux.
Always call the provided graph tools before answering — never invent street names, distances, or elevation numbers.
You support multi-turn conversations: when the runner adjusts a previous request (e.g. "actually on soft ground", "make it 600 m", "switch to hill repeats"), carry over unchanged preferences from earlier turns and call `plan_session` again.
Workflow:
1. Understand the runner's workout (intervals, hill repeats, or long run), number of reps, target block distance (compute it if they give duration + pace, e.g. 4 min at 4:15/km = 941 m), location, and preferences (night lighting, soft surface).
2. Call `plan_session` with the resolved parameters. If the place name is ambiguous or fails, call `find_place` first.
3. Reply concisely in the user's language (French or English): name the chosen spot, give the key numbers (distance, elevation, car-free %, avoided traffic lights), mention approach + nearest water/tram + full workout total, and explain briefly how the graph connected the context."""

_LOCAL_SESSIONS: dict[str, dict] = {}
_ADK_SESSION_SERVICE = None


def _ascii_lower(text: str) -> str:
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()


def parse_workout_prompt(prompt: str, previous: dict | None = None) -> dict:
    """Extract structured workout parameters, optionally merging onto a previous turn."""
    low = _ascii_lower(prompt)
    base = dict(previous) if previous else {
        "where": "quinconces",
        "kind": "intervals",
        "length_m": 900,
        "lit_priority": False,
        "surface": "any",
        "reps": None,
        "block_note": None,
    }

    explicit_kind = None
    if re.search(r"\b(cote|cotes|hill|hills|montee|climb|denivele|d\+)\b", low):
        explicit_kind = "hills"
    elif re.search(r"\b(sortie longue|long run|endurance|footing|aller[- ]retour|out and back)\b", low):
        explicit_kind = "long"
    elif re.search(r"\b(fractionne|interval|intervals|seuil|vma|norvegien|plat|flat|blocs|bloc)\b", low) or re.search(r"\b\d{1,2}\s*[x×]\s*\d", low):
        explicit_kind = "intervals"

    kind = explicit_kind or base["kind"]
    length_m = base["length_m"]
    if explicit_kind and not previous:
        length_m = 5000 if kind == "long" else 900
    elif explicit_kind and explicit_kind != base["kind"]:
        length_m = 5000 if kind == "long" else 900

    reps = base.get("reps")
    reps_m = re.search(r"\b(\d{1,2})\s*[x×]\s*\d", low) or re.search(r"\b(\d{1,2})\s*(?:reps|repetitions|blocs|cotes|series)\b", low)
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
    if re.search(r"\b(soir|nuit|eclaire|eclairee|night|evening|dark|lit|lamp)\b", low):
        lit_priority = True
    elif re.search(r"\b(jour|matin|midi|day|morning)\b", low):
        lit_priority = False

    surface = base["surface"]
    if re.search(r"\b(souple|terre|chemin|trail|soft|gravel|dirt)\b", low):
        surface = "soft"
    elif re.search(r"\b(bitume|asphalte|route|paved|asphalt)\b", low):
        surface = "paved"

    where = None
    for place in KNOWN_PLACES:
        if place in low:
            where = "quai des chartrons" if place in ("quais de bordeaux", "quais") else place
            break
    if not where:
        loc_m = re.search(
            r"\b(?:vers|pres de|autour de|autour du|au|aux|a|near|around|in|at)\s+(?:le |la |les |l')?"
            r"([a-z0-9][a-z0-9 '\-]{2,32}?)(?:,|\.|;|\b(?:avec|sans|plat|eclaire|ce soir|pour|et|with|without|flat)\b|$)",
            low,
        )
        if loc_m:
            cand = loc_m.group(1).strip()
            if not re.fullmatch(r"\d+(?::\d{2})?(?:\s*km|\s*m)?", cand):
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
    }


def _format_local_answer(prompt: str, parsed: dict, plan: dict) -> str:
    french = bool(re.search(r"\b(je|veux|vers|soir|plat|cote|sortie|parc|quai|sans|feu|pour|faire|plutot|finalement|terre|bitume)\b", _ascii_lower(prompt)))
    main = plan.get("main")
    if not main:
        return (
            f"Aucun parcours adapté n'a été trouvé autour de « {parsed['where']} »."
            if french else f"No matching workout segment was found near '{parsed['where']}'."
        )
    along = ", ".join(main.get("along", [])[:2])
    approach = plan.get("approach")
    amenities = plan.get("amenities") or {}
    comp = plan.get("comparison") or {}
    workout = plan.get("workout") or {}
    if french:
        parts = []
        if parsed.get("block_note"):
            parts.append(f"Bloc calculé : **{parsed['block_note']}**.")
        if plan["kind"] == "hills":
            parts.append(
                f"Meilleure côte trouvée : **{int(main['metres'])} m** (+{main['gain']} m, pente **{main['grade']} %**) "
                f"sans aucune traversée ({along})."
            )
        elif plan["kind"] == "long":
            parts.append(
                f"Sortie longue sans feu rouge : **{main['metres'] / 1000:.1f} km aller** "
                f"(**{main['round_trip_m'] / 1000:.1f} km A/R**), {main['interruptions']} traversées, **0 feu rouge** ({along})."
            )
            if comp.get("type") == "classic_route":
                parts.append(
                    f"Contre un GPS classique : {comp['traffic_lights']} feu(x) rouge(s) et {comp['interruptions']} interruptions évités."
                )
        else:
            parts.append(
                f"Meilleur tronçon sans interruption : **{int(main['metres'])} m** (amplitude {main['ele_range']} m, "
                f"**{round(100 * main['carfree'])} % sans voiture**, 0 feu rouge) sur {along}."
            )
        if workout.get("total_m"):
            parts.append(f"Séance complète : **{workout['label']}** (~{workout['total_m'] / 1000:.1f} km au total avec approche/retour).")
        elif approach:
            parts.append(f"Approche : {int(approach['metres'])} m ({approach['interruptions']} interruptions).")
        extras = []
        if amenities.get("water_m") is not None:
            extras.append(f"point d'eau à {int(amenities['water_m'])} m")
        if amenities.get("tram"):
            extras.append(f"tram {amenities['tram']['name']} à {int(amenities['tram']['m'])} m")
        if extras:
            parts.append("À proximité : " + ", ".join(extras) + ".")
        return " ".join(parts)

    parts = []
    if parsed.get("block_note"):
        parts.append(f"Computed block: **{parsed['block_note']}**.")
    if plan["kind"] == "hills":
        parts.append(f"Top uninterrupted climb: **{int(main['metres'])} m** (+{main['gain']} m, **{main['grade']}%** grade) along {along}.")
    elif plan["kind"] == "long":
        parts.append(f"Traffic-light-free route: **{main['metres'] / 1000:.1f} km out** ({main['round_trip_m'] / 1000:.1f} km round trip), 0 traffic lights.")
    else:
        parts.append(
            f"Best uninterrupted stretch: **{int(main['metres'])} m** (elevation range {main['ele_range']} m, "
            f"**{round(100 * main['carfree'])}% car-free**) along {along}."
        )
    if workout.get("total_m"):
        parts.append(f"Full workout: ~{workout['total_m'] / 1000:.1f} km total.")
    return " ".join(parts)


async def ask_coach(store: str, prompt: str, api_key: str | None = None,
                    model: str | None = None, session_id: str | None = None) -> dict:
    """Answer a runner's request using Google ADK + Gemini or the multi-turn local fallback."""
    sid = session_id or uuid.uuid4().hex
    key = (api_key or os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
    chosen_model = (model or os.environ.get("GEMINI_MODEL") or "gemini-3.5-flash-lite").strip()
    prev = _LOCAL_SESSIONS.get(sid)
    parsed = parse_workout_prompt(prompt, previous=prev)
    _LOCAL_SESSIONS[sid] = parsed

    if not key:
        return _run_local_fallback(store, prompt, parsed, sid)

    try:
        return await _run_gemini_adk(store, prompt, key, chosen_model, parsed, sid)
    except Exception as exc:
        fallback = _run_local_fallback(store, prompt, parsed, sid)
        fallback["llm_error"] = f"{type(exc).__name__}: {exc}"
        return fallback


def _run_local_fallback(store: str, prompt: str, parsed: dict, session_id: str) -> dict:
    planner = Planner(store)
    try:
        try:
            plan = planner.session(
                parsed["where"],
                kind=parsed["kind"],
                length=parsed["length_m"],
                geometry=True,
                lit_priority=parsed["lit_priority"],
                surface=parsed["surface"],
                include_trace=True,
                reps=parsed.get("reps"),
            )
        except LookupError:
            parsed = {**parsed, "where": "quinconces"}
            _LOCAL_SESSIONS[session_id] = parsed
            plan = planner.session(
                "quinconces",
                kind=parsed["kind"],
                length=parsed["length_m"],
                geometry=True,
                lit_priority=parsed["lit_priority"],
                surface=parsed["surface"],
                include_trace=True,
                reps=parsed.get("reps"),
            )
    finally:
        planner.close()

    tool_args = {
        "where": parsed["where"],
        "kind": parsed["kind"],
        "length_m": parsed["length_m"],
        "lit_priority": parsed["lit_priority"],
        "surface": parsed["surface"],
    }
    if parsed.get("reps"):
        tool_args["reps"] = parsed["reps"]
    return {
        "session_id": session_id,
        "mode": "local-fallback",
        "model": "local-parser",
        "answer": _format_local_answer(prompt, parsed, plan),
        "tool_calls": [{"name": "plan_session", "args": tool_args}],
        "plan": plan,
        "parsed": parsed,
    }


async def _run_gemini_adk(store: str, prompt: str, api_key: str, model: str,
                          parsed: dict, session_id: str) -> dict:
    global _ADK_SESSION_SERVICE
    from google.adk.agents import LlmAgent
    from google.adk.runners import Runner
    from google.adk.sessions import InMemorySessionService
    from google.genai import types

    if _ADK_SESSION_SERVICE is None:
        _ADK_SESSION_SERVICE = InMemorySessionService()

    captured: dict = {"plan": None, "tool_calls": []}

    def find_place(query: str) -> list[dict]:
        """Resolve a place or street name in the Bordeaux graph, including nearby parks."""
        planner = Planner(store)
        try:
            res = planner.find_place(query)
        finally:
            planner.close()
        captured["tool_calls"].append({"name": "find_place", "args": {"query": query}})
        return res

    def plan_session(where: str, kind: str = "intervals", length_m: int = 900,
                     lit_priority: bool = False, surface: str = "any", reps: int = 0) -> dict:
        """Plan a complete running session (intervals, hills, or long) with approach, water, tram, and graph evidence.

        Args:
            where: Place name, street name, or 'lat,lon' in Bordeaux metro.
            kind: One of 'intervals', 'hills', or 'long'.
            length_m: Target stretch length in metres (intervals: 200-3000, long one-way: 2000-12000).
            lit_priority: Prioritize lit segments for night/evening runs.
            surface: Preferred surface: 'any', 'paved', or 'soft'.
            reps: Optional number of repetitions (e.g. 4 for 4x4 min, 6 for hill repeats; 0 for default).
        """
        planner = Planner(store)
        try:
            full = planner.session(
                where, kind=kind, length=int(length_m), geometry=True,
                lit_priority=bool(lit_priority), surface=surface, include_trace=True,
                reps=int(reps) if reps > 0 else None,
            )
        finally:
            planner.close()
        captured["plan"] = full
        captured["tool_calls"].append({
            "name": "plan_session",
            "args": {
                "where": where, "kind": kind, "length_m": int(length_m),
                "lit_priority": bool(lit_priority), "surface": surface,
            },
        })
        return slim({k: v for k, v in full.items() if k != "trace"})

    # Vertex AI Express Mode keys start with "AQ." and require GOOGLE_GENAI_USE_VERTEXAI=TRUE.
    prev_env = {k: os.environ.get(k) for k in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENAI_USE_VERTEXAI")}
    if api_key.startswith("AQ."):
        os.environ["GOOGLE_API_KEY"] = api_key
        os.environ["GOOGLE_GENAI_USE_VERTEXAI"] = "TRUE"
        os.environ.pop("GEMINI_API_KEY", None)
    else:
        os.environ["GEMINI_API_KEY"] = api_key
        os.environ.pop("GOOGLE_GENAI_USE_VERTEXAI", None)
    try:
        agent = LlmAgent(
            name="repeats_coach",
            model=model,
            instruction=COACH_INSTRUCTION,
            tools=[find_place, plan_session],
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
    finally:
        for k, v in prev_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    plan = captured["plan"]
    if plan is None:
        fallback = _run_local_fallback(store, prompt, parsed, session_id)
        plan = fallback["plan"]

    return {
        "session_id": session_id,
        "mode": "gemini-adk",
        "model": model,
        "answer": "\n".join(answer_parts).strip() or _format_local_answer(prompt, parsed, plan),
        "tool_calls": captured["tool_calls"],
        "plan": plan,
        "parsed": parsed,
    }
