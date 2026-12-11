"""AI Running Coach powered by Google ADK + Gemini with persistent Relate graph memory.

Uses a warm StoreWorker for the read-only city topology graph and a writable
RunnerMemory Relate graph for cross-session preferences, avoided spots, and
logged workouts. Falls back to a stateful local workout parser when no Gemini
API key is configured.
"""
from __future__ import annotations

from collections import OrderedDict
import os
import re
from typing import Optional
import unicodedata
import uuid

from .mcp_server import slim
from .memory import default_memory_store_for, get_runner_memory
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
1. A read-only city street-topology graph of {city_name} (uninterrupted blocks, hills, traffic-light-free routes, athletics tracks, parks, water fountains, toilets, tram stops). Loaded cities on this server: {available_cities}.
2. A persistent read-write Runner Memory graph storing the user's preferences, avoided spots, and workout history.

Rules:
- Always call the provided graph tools before answering workout or track requests. Never invent street names, distances, or elevation numbers.
- Always reply in clean, concise English and NEVER use emojis.
- If the user asks for a route in a city NOT in [{available_cities}] (for example Lyon, Marseille, London, or New York), DO NOT call `plan_session` or map it onto an unrelated street in {city_name}. Honestly explain that only {available_cities} are currently loaded, offer to plan in one of those cities, and mention that any custom city graph can be built with `python -m repeats.build`.
- On the first turn of a session, check `get_runner_profile` so you respect saved preferences (such as preferred surface, night lighting, or avoided spots).
- Call `remember_preference` ONLY when the user states a lasting/recurring preference (e.g. "remember", "I always...", "I prefer...", "never..."), NOT for one-off session modifiers like "tonight". Use ONLY canonical keys: `lit_priority` ("true"/"false"), `surface` ("soft"/"paved"/"any"), `target_pace` (e.g. "4:15/km"), or `home_area`. For places to avoid, call `avoid_place`.
- When the user asks for athletics tracks or a 400 m oval, call `find_tracks`. Note that `is_oval: true` means the track geometry is a closed loop/oval, NOT that the facility is closed to the public.
- When planning a workout (intervals, hills, or long run):
  - If the user only names the city ("{city_name}") without a specific park or street, pass `where="{default_where}"` rather than the bare city name.
  - For distance-based intervals (e.g. 10x400 m, 5x1000 m), pass the exact single-rep distance directly in `length_m` (e.g. `length_m=400`, `reps=10`) and omit `duration_min` and `pace_per_km`.
  - For time-based intervals (e.g. 4x4 at 2:00/km, 4x4 min at 4:15/km), ALWAYS pass `duration_min` (e.g. `4`) and `pace_per_km` (e.g. `"2:00/km"`) to `plan_session` so the tool computes the exact block length deterministically. Never guess `length_m` in your head.
  - For long runs (`kind="long"`), the route is OUT-AND-BACK, so ALWAYS pass `length_m = total_distance_m / 2` (for a "10 km long run", pass `length_m=5000`, NOT `10000`).
  - Apply saved preferences unless overridden, and call `plan_session`.
- Support multi-turn adjustments cleanly: carry over unchanged parameters from earlier turns and call `plan_session` again.
- Whenever the user asks to log or save a planned or completed workout, call `save_workout` so it persists in Relate memory.
- When the user asks what would change if runners could cross a bottleneck traffic light without stopping, or asks about removing such a light (for example "what if runners could cross at Rue de Crimee without stopping?" or "what if Paris removes the traffic light at Rue de Crimee?"), call `simulate_nonstop_crossing`. Explain that a plain crossing still stops runners once its light is gone, so the tool models a footbridge, an underpass, or a car-free street. Report the merged uninterrupted km, the new nonstop route length, how much longer today's light-free detour is, and that the Relate transaction rolled back with 0 simulated relationships left.
- Always report the exact spot name (`spot`) and exact numbers (`metres`, `gain`, `ele_range`) returned by your latest `plan_session` or `find_tracks` tool call. NEVER copy distances or spot names from older `recent_workouts` in runner memory. Strict grounding: ONLY state facts explicitly returned by the tools. Never invent compass directions (north/south/east/west), landmark names, or amenities not in the tool output, only mention lighting when `lit_priority` is true, and note that `carfree` means car-free share (NOT unpaved/soft surface share).
- Keep your reply tight and practical (2 to 4 short sentences, no long bulleted spec sheets, no em dashes). An interactive workout card right below your message already displays all metrics, elevation profile, avoided traffic lights, amenities, and GPX exports, so name the chosen spot, give the headline takeaway and one useful running note (lighting, surface, approach, or transit), and invite a quick adjustment if needed."""

_LOCAL_SESSIONS: OrderedDict[str, dict] = OrderedDict()
_MAX_LOCAL_SESSIONS = 256
_ADK_SESSION_SERVICE = None


def _save_local_session(sid: str, state: dict) -> None:
    _LOCAL_SESSIONS[sid] = state
    _LOCAL_SESSIONS.move_to_end(sid)
    while len(_LOCAL_SESSIONS) > _MAX_LOCAL_SESSIONS:
        _LOCAL_SESSIONS.popitem(last=False)


def clear_local_sessions() -> None:
    _LOCAL_SESSIONS.clear()


_NON_PLACE_WORDS = {
    "night", "evening", "morning", "day", "daytime", "tonight", "noon", "midnight",
    "same area", "the same area", "soft", "paved", "lit", "dark", "flat", "home",
    "any", "all", "time", "intervals", "hills", "long", "run", "running", "tracks",
}

_AVOID_PATTERNS = (
    r"\b(?:avoid|skip|stay away from|never route(?:\s+me)?\s+(?:through|via|past|near)|do not go(?: through| via| near)?|don't go(?: through| via| near)?)\s+"
    r"(?:the\s+)?([a-z0-9][a-z0-9 '\-]{2,45}?)(?=\s*(?:,|\.|;|\b(?:and\s+(?:plan|find|give|show|prefer|remember)|plan|find|for|with|because|since)\b|$))",
    r"\b(?:evite|eviter|pas par|jamais par)\s+"
    r"(?:le |la |les |l')?([a-z0-9][a-z0-9 '\-]{2,45}?)(?=\s*(?:,|\.|;|\b(?:et\s+(?:planifie|trouve|prefere)|pour|avec|car|parce)\b|$))",
)


def _strip_avoid_clauses(low: str) -> str:
    cleaned = low
    for pat in _AVOID_PATTERNS:
        cleaned = re.sub(pat, " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _extract_avoid_updates(prompt: str) -> list[str]:
    """Detect explicit place-avoidance instructions in local-fallback mode."""
    low = _ascii_lower(prompt)
    found: list[str] = []
    for pat in _AVOID_PATTERNS:
        for m in re.finditer(pat, low):
            raw = m.group(1).strip(" .,-")
            if not raw or raw in _NON_PLACE_WORDS or re.fullmatch(r"\d+(?:\s*m|\s*km)?", raw):
                continue
            if re.search(r"\b(traffic lights?|signals?|crossings?|feux|cars?)\b", raw):
                continue
            if raw not in found:
                found.append(raw)
    return found


def _ascii_lower(text: str) -> str:
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()


_NEGATED_PREF_RE = re.compile(
    r"\b(?:not|no|never|without|avoid|pas|sans|jamais)\s+(?:on\s+)?(?:a\s+|the\s+|de\s+|des\s+|du\s+)?"
    r"(?:(?:soft|paved|asphalt|gravel|dirt|park|bitume|asphalte|goudron|terre|souple|tarmac|lit|night|evening)\s+){0,2}"
    r"(?:soft|paved|asphalt|gravel|dirt|trails?|paths?|roads?|bitume|asphalte|goudron|terre|souple|tarmac|lit|night|evening)\b"
)


def _damerau_levenshtein(a: str, b: str) -> int:
    """Optimal string alignment distance supporting single-character transpositions (e.g. bordaeux -> bordeaux)."""
    la, lb = len(a), len(b)
    d = [[0] * (lb + 1) for _ in range(la + 1)]
    for i in range(la + 1):
        d[i][0] = i
    for j in range(lb + 1):
        d[0][j] = j
    for i in range(1, la + 1):
        for j in range(1, lb + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            d[i][j] = min(d[i - 1][j] + 1, d[i][j - 1] + 1, d[i - 1][j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                d[i][j] = min(d[i][j], d[i - 2][j - 2] + 1)
    return d[la][lb]


def _fuzzy_matches_city(word: str, target: str) -> bool:
    if word == target:
        return True
    if len(target) >= 6:
        return len(word) >= 5 and word[:2] == target[:2] and _damerau_levenshtein(word, target) <= 2
    if len(target) == 5:
        # Guard against real words like 'parcs'/'parks'/'parts' while catching transpositions/doubled letters.
        return word in (target, f"{target}s") or (
            len(word) == len(target) and sorted(word) == sorted(target) and _damerau_levenshtein(word, target) == 1
        )
    return False


_LOC_PHRASE_RE = re.compile(
    r"\b(?:vers|pres de|autour de|autour du|sur|au|aux|a|near|around|along|from|in|at)\s+(?:le |la |les |l'|the )?"
    r"([a-z0-9][a-z0-9 '\-]{2,36}?)"
    r"(?=\s*(?:,|\.|;|\(|\)|\b(?:avec|sans|plat|eclaire|ce soir|pour|et|je|tu|mon|ma|mes|cour|cours|coure|allure|rythme|with|without|flat|lit|tonight|night|evening|morning|day|and|i|my|pace|prefer|always|soft|paved|trails?|run|running|near|around|along|from|in|at|vers|sur)\b|$))"
)


def extract_location_candidates(prompt: str) -> list[str]:
    """Extract candidate place/street phrases from a natural-language workout prompt."""
    loc_low = _strip_avoid_clauses(_ascii_lower(prompt))
    found: list[str] = []
    for loc_m in _LOC_PHRASE_RE.finditer(loc_low):
        cand = loc_m.group(1).strip()
        first_word = cand.split()[0] if cand else ""
        if (
            cand
            and cand not in _NON_PLACE_WORDS
            and first_word not in _NON_PLACE_WORDS
            and not re.match(r"^\d+\s*(?:[:'x×]|min\b|mn\b|km\b|m\b|par\s*km)", cand)
            and not re.fullmatch(r"\d+(?::\d{2})?(?:\s*km|\s*m)?", cand)
            and cand not in found
        ):
            found.append(cand)
    return found


def _normalize_bare_city_where(where: str, city_name: str, default_where: str) -> str:
    """Map bare city queries (including typos like 'bordaeux' or 'bordaux') to the city's central running hub."""
    norm = re.sub(r"[^a-z0-9]+", " ", _ascii_lower(where)).strip()
    city_key = _ascii_lower(city_name).strip()
    if not norm:
        return default_where
    words = [w for w in norm.split() if w not in ("centre", "center", "ville", "france")]
    if len(words) == 1 and _fuzzy_matches_city(words[0], city_key):
        return default_where
    return where


def _parse_pace_seconds(pace_per_km: str | None) -> int | None:
    """Parse a pace string like '2:00/km', '4:15', '3\\' par km', or '2 min/km' into seconds per km."""
    if not pace_per_km:
        return None
    low = _ascii_lower(str(pace_per_km)).strip()
    m = re.search(r"(\d{1,2})\s*[:'m]\s*(\d{2})\b", low)
    if m:
        sec = int(m.group(1)) * 60 + int(m.group(2))
        return sec if 90 <= sec <= 600 else None
    m2 = re.search(r"\b(\d{1,2})\b", low)
    if m2:
        sec = int(m2.group(1)) * 60
        return sec if 90 <= sec <= 600 else None
    return None


def _strip_negated_prefs(low: str) -> str:
    return re.sub(r"\s+", " ", _NEGATED_PREF_RE.sub(" ", low)).strip()


def parse_workout_prompt(prompt: str, previous: dict | None = None,
                         default_where: str = "quinconces",
                         saved_prefs: dict[str, str] | None = None,
                         city_name: str = "Paris") -> dict:
    """Extract structured workout parameters, merging onto a previous turn and saved runner preferences."""
    low = _ascii_lower(prompt)
    pref_low = _strip_negated_prefs(low)
    loc_low = _strip_avoid_clauses(low)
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
    reps = base.get("reps")
    if explicit_kind and (not previous or explicit_kind != base["kind"]):
        length_m = 5000 if kind == "long" else 900
        reps = None

    reps_m = re.search(r"\b(\d{1,2})\s*[x×]\s*\d", low) or re.search(r"\b(\d{1,2})\s*(?:reps|repetitions|blocs|blocks|cotes|hills|series)\b", low)
    if reps_m:
        reps = max(1, min(20, int(reps_m.group(1))))

    block_note = None
    has_distance_spec = False
    dur_m = (
        re.search(r"(?:\d+\s*[x×]\s*)?(\d+)\s*(?:(?:min|mn)\b|')(?!\s*(?:/|par|au)\s*km)", low)
        or re.search(r"\b\d{1,2}\s*[x×]\s*(\d{1,2})\s*(?:norvegien|norwegian)\b", low)
        or re.search(r"\b\d{1,2}\s*[x×]\s*([1-9]|1[0-5])\b(?!\s*(?:m|km)\b)", low)
    )
    pace_m = re.search(r"(\d)[:'m](\d{2})\s*(?:/\s*km|par\s*km|au\s*km|min/km)?", low)
    pace_whole_m = None if pace_m else re.search(r"\b(\d)\s*(?:'|min|mn)\s*(?:/\s*km|par\s*km|au\s*km)\b", low)
    if dur_m and (pace_m or pace_whole_m) and kind == "intervals":
        duration_s = int(dur_m.group(1)) * 60
        if pace_m:
            p_min, p_sec = int(pace_m.group(1)), int(pace_m.group(2))
        else:
            p_min, p_sec = int(pace_whole_m.group(1)), 0
        pace_s = p_min * 60 + p_sec
        if 90 <= pace_s <= 600 and 30 <= duration_s <= 1800:
            length_m = compute_block_length(duration_s, pace_s)
            block_note = f"{dur_m.group(1)} min @ {p_min}:{p_sec:02d}/km -> {length_m} m"
            has_distance_spec = True
    else:
        km_m = re.search(r"(\d+(?:[.,]\d+)?)\s*km\b", low)
        m_m = re.search(r"(?:\d+\s*[x×]\s*)?(\d{3,4})\s*m\b", low)
        if km_m:
            has_distance_spec = True
            km = float(km_m.group(1).replace(",", "."))
            if km >= 4 and not explicit_kind and not re.search(r"\b(fractionne|interval|seuil|vma|norvegien)\b", low):
                kind = "long"
            if kind == "long":
                one_way = km * 1000 if re.search(r"\b(aller simple|one[- ]way)\b", low) else km * 500
                length_m = int(max(2000, min(12000, round(one_way))))
            else:
                length_m = int(max(200, min(3000, round(km * 1000))))
        elif m_m and kind == "intervals":
            has_distance_spec = True
            length_m = int(max(200, min(3000, int(m_m.group(1)))))

    lit_priority = base["lit_priority"]
    if re.search(r"\b(soir|nuit|eclaire|eclairee|night|tonight|evening|dark|lit|lamp)\b", pref_low):
        lit_priority = True
    elif re.search(r"\b(jour|matin|midi|day|daytime|morning)\b", pref_low):
        lit_priority = False

    surface = base["surface"]
    if re.search(r"\b(souple|terre|chemin|trail|trails|soft|gravel|dirt)\b", pref_low):
        surface = "soft"
    elif re.search(r"\b(bitume|asphalte|goudron|paved|asphalt|tarmac)\b", pref_low):
        surface = "paved"

    explicit_where = None
    is_paris = city_name.strip().lower() == "paris"
    for place in KNOWN_PLACES:
        if place in loc_low:
            if place in ("bordeaux riverfront", "quais de bordeaux"):
                explicit_where = "quai des chartrons"
            elif place in ("riverfront", "quais"):
                explicit_where = "quai de la tournelle" if is_paris else "quai des chartrons"
            else:
                explicit_where = place
            break
    if not explicit_where:
        cands = extract_location_candidates(prompt)
        if cands:
            explicit_where = cands[0]
    where = _normalize_bare_city_where(explicit_where or base["where"], city_name, default_where)
    has_workout_intent = bool(explicit_kind or has_distance_spec or wants_tracks or explicit_where or reps_m)

    return {
        "where": where,
        "kind": kind,
        "length_m": length_m,
        "lit_priority": lit_priority,
        "surface": surface,
        "reps": reps,
        "block_note": block_note,
        "wants_tracks": wants_tracks,
        "has_workout_intent": has_workout_intent,
    }


def _extract_preference_updates(prompt: str) -> list[tuple[str, str]]:
    """Detect explicit preference statements in local-fallback mode."""
    low = _ascii_lower(prompt)
    if not re.search(r"\b(remember|prefer|always|usually|save my|note that|je prefere|retiens|toujours)\b", low):
        return []
    pref_low = _strip_negated_prefs(low)
    updates: list[tuple[str, str]] = []
    if re.search(r"\b(night|evening|lit|soir|nuit|eclaire)\b", pref_low):
        updates.append(("lit_priority", "true"))
    if re.search(r"\b(souple|terre|chemin|trail|trails|soft|gravel|dirt)\b", pref_low):
        updates.append(("surface", "soft"))
    elif re.search(r"\b(bitume|asphalte|goudron|paved|asphalt|tarmac)\b", pref_low):
        updates.append(("surface", "paved"))
    pace_m = re.search(r"(\d)[:'m](\d{2})\s*(?:/\s*km|min/km)", low)
    if pace_m:
        updates.append(("target_pace", f"{pace_m.group(1)}:{pace_m.group(2)}/km"))
    return updates


def _format_local_answer(prompt: str, parsed: dict, plan: dict | None,
                         saved_updates: list[tuple[str, str]] | None = None,
                         saved_avoided: list[str] | None = None,
                         tracks: list[dict] | None = None,
                         fallback_notice: str | None = None) -> str:
    parts = []
    if fallback_notice:
        parts.append(fallback_notice)
    if saved_updates:
        summary = ", ".join(f"{k}={v}" for k, v in saved_updates)
        parts.append(f"Saved to your Relate runner memory ({summary}).")
    if saved_avoided:
        parts.append(f"Added to avoided places in Relate memory ({', '.join(saved_avoided)}).")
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
                f"Compared to the shortest path: avoided {comp['traffic_lights']} traffic light(s) and {comp['interruptions']} crossings."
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
                    memory_store: str | None = None, available_cities: list[str] | None = None,
                    include_eval_trace: bool = False) -> dict:
    """Answer a runner's request using Google ADK + Gemini or the stateful local fallback."""
    sid = session_id or uuid.uuid4().hex
    key = (api_key or os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
    chosen_model = (model or os.environ.get("GEMINI_MODEL") or "gemini-3.5-flash-lite").strip()

    memory = get_runner_memory(memory_store or default_memory_store_for(store))
    profile = memory.get_profile()
    prev = _LOCAL_SESSIONS.get(sid)
    parsed = parse_workout_prompt(
        prompt, previous=prev, default_where=default_where,
        saved_prefs=profile["preferences"], city_name=city_name,
    )

    if not key:
        _save_local_session(sid, parsed)
        return await _run_local_fallback(store, prompt, parsed, sid, default_where, memory)

    try:
        res = await _run_gemini_adk(
            store, prompt, key, chosen_model, parsed, sid, city_name, default_where,
            memory, available_cities=available_cities, include_eval_trace=include_eval_trace,
        )
        _save_local_session(sid, parsed)
        return res
    except Exception as exc:
        _save_local_session(sid, parsed)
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

    saved_avoided = _extract_avoid_updates(prompt)
    for spot in saved_avoided:
        memory.avoid_spot(spot, reason="Runner requested avoidance")
        tool_calls.append({"name": "avoid_place", "args": {"name": spot}})

    if (saved_updates or saved_avoided) and not parsed.get("has_workout_intent"):
        return {
            "session_id": session_id,
            "mode": "local-fallback",
            "model": "local-parser",
            "answer": _format_local_answer(prompt, parsed, None, saved_updates=saved_updates, saved_avoided=saved_avoided),
            "tool_calls": tool_calls,
            "plan": None,
            "parsed": parsed,
            "memory": memory.get_profile(),
        }

    low_prompt = _ascii_lower(prompt)
    if re.search(r"\b(what\s*if|simulate|simulation|remove\s+(?:the\s+)?(?:top\s+\d+\s+)?(?:bottleneck|traffic\s+light|signal)|supprim\w*\s+.*feu)\b", low_prompt):
        n_m = re.search(r"\b(?:top\s+)?([1-6])\s+(?:bottleneck|traffic|signal|light|feu)", low_prompt)
        top_n = int(n_m.group(1)) if n_m else 1
        cands = extract_location_candidates(prompt)
        use_where = cands[0] if cands and not re.fullmatch(r"(?:paris|bordeaux)", cands[0]) else None
        try:
            sim = await worker.arun(lambda pl: pl.simulate_nonstop_crossing(top_n=top_n, where=use_where, geometry=True))
        except (LookupError, ValueError):
            sim = await worker.arun(lambda pl: pl.simulate_nonstop_crossing(top_n=top_n, geometry=True))
        tool_calls.append({"name": "simulate_nonstop_crossing", "args": {"where": use_where, "top_n": top_n}})
        s = sim["summary"]
        tx = sim["transaction"]
        first = sim["signals_removed"][0] if sim["signals_removed"] else None
        route_note = (
            f" Runners could then cover {first['after_nonstop_m']} m nonstop across {first['label']}."
            if first and first.get("after_nonstop_m")
            else ""
        )
        n_sim = s["signals_simulated"]
        ans = (
            f"Simulated a nonstop crossing, such as a footbridge or an underpass, at {n_sim} bottleneck traffic "
            f"light{'' if n_sim == 1 else 's'}. Removing a light alone would leave a plain crossing, which still stops runners. "
            f"The largest uninterrupted network grows from {s['largest_before_m'] / 1000:.1f} km to {s['largest_after_m'] / 1000:.1f} km "
            f"(+{s['total_gained_m'] / 1000:.1f} km across {s['blocks_merged']} merged blocks).{route_note} "
            f"The Relate transaction added {tx['run_edges_added']} temporary [:RUN] relationships in {tx['tx_ms']} ms "
            f"and rolled back with {tx['remaining_simulated_edges']} left."
        )
        return {
            "session_id": session_id,
            "mode": "local-fallback",
            "model": "local-parser",
            "answer": ans,
            "tool_calls": tool_calls,
            "plan": None,
            "simulation": sim,
            "parsed": parsed,
            "memory": memory.get_profile(),
        }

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
    fallback_notice = None
    if used_where != parsed["where"]:
        fallback_notice = f"Could not find '{parsed['where']}' in this city graph; showing options near '{used_where}' instead."
        parsed = {**parsed, "where": used_where}
        _save_local_session(session_id, parsed)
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
        "answer": _format_local_answer(
            prompt, parsed, plan, saved_updates=saved_updates, saved_avoided=saved_avoided,
            tracks=tracks, fallback_notice=fallback_notice,
        ),
        "tool_calls": tool_calls,
        "plan": plan,
        "parsed": parsed,
        "memory": memory.get_profile(),
    }


def _build_adk_tools(store: str, city_name: str, memory, captured: dict,
                     default_where: str = "jardin du luxembourg") -> list:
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
        resolved_query = _normalize_bare_city_where(query, city_name, default_where)
        res = worker.run(lambda pl: pl.find_place(resolved_query))
        captured["tool_calls"].append({"name": "find_place", "args": {"query": resolved_query}})
        return res

    def find_tracks(where: str, radius_m: int = 2500) -> dict:
        """Find nearby athletics tracks (length, surface, lighting, is_oval) around a place or 'lat,lon'."""
        resolved_where = _normalize_bare_city_where(where, city_name, default_where)

        def _op(pl):
            loc = pl.locate(resolved_where)
            return {"resolved": loc["evidence"], "tracks": pl.tracks(loc["lat"], loc["lon"], radius=int(radius_m))}

        try:
            res = worker.run(_op)
        except LookupError as exc:
            captured["tool_calls"].append({"name": "find_tracks", "args": {"where": resolved_where, "radius_m": int(radius_m)}})
            return {"error": str(exc), "hint": "Call find_place first to resolve a valid place name in this city."}
        captured["tracks"] = res["tracks"]
        captured["tool_calls"].append({"name": "find_tracks", "args": {"where": resolved_where, "radius_m": int(radius_m)}})
        return res

    def plan_session(where: str, kind: str = "intervals", length_m: int = 900,
                     lit_priority: Optional[bool] = None, surface: Optional[str] = None, reps: int = 0,
                     duration_min: Optional[float] = None, pace_per_km: Optional[str] = None) -> dict:
        """Plan a complete running session (intervals, hills, or long) with approach, water, toilets, tram, GPS comparison, and graph evidence.

        Args:
            where: Place name, street name, or 'lat,lon' in the active city.
            kind: One of 'intervals', 'hills', or 'long'.
            length_m: Target length in metres. For intervals: single effort block (200-3000), automatically overridden when duration_min and pace_per_km are supplied. For long runs (out-and-back): ONE-WAY distance = total_m / 2 (e.g. pass 5000 for a 10 km round-trip long run).
            lit_priority: Prioritize lit segments for night/evening runs. Omit to inherit saved runner memory.
            surface: Preferred surface: 'any', 'paved', or 'soft'. Omit to inherit saved runner memory.
            reps: Optional number of repetitions (e.g. 4 for 4x4 min, 6 for hill repeats; 0 for default).
            duration_min: Optional single-interval effort duration in minutes (e.g. 4 for 4x4 min). Pass together with pace_per_km for exact deterministic block-length computation.
            pace_per_km: Optional running pace per km (e.g. '2:00/km', '3:00/km', '4:15/km').
        """
        resolved_where = _normalize_bare_city_where(where, city_name, default_where)
        eff_length_m = int(length_m)
        if kind == "intervals" and duration_min is not None and duration_min > 0 and pace_per_km:
            pace_s = _parse_pace_seconds(pace_per_km)
            if pace_s is not None:
                eff_length_m = compute_block_length(round(float(duration_min) * 60), pace_s)
        prof = memory.get_profile()
        prefs = prof.get("preferences") or {}
        avoided_names = [a["name"] for a in prof.get("avoided") or []]
        eff_lit = bool(lit_priority) if lit_priority is not None else str(prefs.get("lit_priority", "")).lower() in ("true", "yes", "1")
        eff_surface = surface if surface in ("any", "paved", "soft") else (prefs.get("surface") if prefs.get("surface") in ("paved", "soft") else "any")
        try:
            full = worker.run(lambda pl: pl.session(
                resolved_where, kind=kind, length=eff_length_m, geometry=True,
                lit_priority=eff_lit, surface=eff_surface, include_trace=True,
                reps=int(reps) if reps > 0 else None, avoided=avoided_names,
            ))
        except LookupError as exc:
            captured["tool_calls"].append({"name": "plan_session", "args": {"where": resolved_where, "kind": kind, "length_m": eff_length_m}})
            return {"error": str(exc), "hint": "Call find_place first to resolve a valid place or street name in this city."}
        captured["plan"] = full
        captured["tool_calls"].append({
            "name": "plan_session",
            "args": {
                "where": resolved_where, "kind": kind, "length_m": eff_length_m,
                "lit_priority": eff_lit, "surface": eff_surface,
            },
        })
        out = slim({k: v for k, v in full.items() if k != "trace"})
        out["target_length_m"] = eff_length_m
        return out

    def save_workout(where: str, kind: str, length_m: int, summary: str) -> dict:
        """Save a planned or completed workout into the runner's persistent Relate memory graph."""
        res = memory.log_workout(city=city_name, place=where, kind=kind, length_m=int(length_m), summary=summary)
        captured["tool_calls"].append({"name": "save_workout", "args": {"where": where, "kind": kind, "length_m": int(length_m)}})
        return res

    def simulate_nonstop_crossing(where: Optional[str] = None, top_n: int = 1) -> dict:
        """Simulate a nonstop crossing (footbridge, underpass, or car-free street) at 1 to 6 bottleneck traffic lights.

        A plain crossing still stops runners once its light is gone, so use this tool for questions
        about removing a light too. It runs inside a rolled-back Relate transaction.

        Args:
            where: Optional place or street name near the bottleneck traffic light.
            top_n: Number of top bottleneck traffic lights to turn into nonstop crossings at once (1 to 6).
        """
        resolved = _normalize_bare_city_where(where, city_name, default_where) if where else None
        use_where = None if (where and resolved == default_where) else where
        count = max(1, min(6, int(top_n)))
        try:
            full = worker.run(lambda pl: pl.simulate_nonstop_crossing(top_n=count, where=use_where, geometry=True))
        except (LookupError, ValueError) as exc:
            captured["tool_calls"].append({"name": "simulate_nonstop_crossing", "args": {"where": use_where, "top_n": count}})
            return {"error": str(exc)}
        captured["simulation"] = full
        captured["tool_calls"].append({"name": "simulate_nonstop_crossing", "args": {"where": use_where, "top_n": count}})
        return slim({k: v for k, v in full.items() if k != "transaction"} | {
            "transaction": {k: v for k, v in full["transaction"].items() if k != "cypher"}
        })

    return [get_runner_profile, remember_preference, avoid_place, find_place, find_tracks, plan_session, save_workout, simulate_nonstop_crossing]


async def _run_gemini_adk(store: str, prompt: str, api_key: str, model: str,
                          parsed: dict, session_id: str, city_name: str,
                          default_where: str, memory, llm=None,
                          available_cities: list[str] | None = None,
                          include_eval_trace: bool = False) -> dict:
    global _ADK_SESSION_SERVICE
    from google.adk.agents import LlmAgent
    from google.adk.models.google_llm import Gemini
    from google.adk.runners import Runner
    from google.adk.sessions import InMemorySessionService
    from google.genai import types

    if _ADK_SESSION_SERVICE is None:
        _ADK_SESSION_SERVICE = InMemorySessionService()

    captured: dict = {"plan": None, "tracks": [], "simulation": None, "tool_calls": []}
    tools = _build_adk_tools(store, city_name, memory, captured, default_where=default_where)
    cities_str = ", ".join(available_cities) if available_cities else city_name
    instruction = COACH_INSTRUCTION_TEMPLATE.format(
        city_name=city_name, default_where=default_where, available_cities=cities_str,
    )

    # Pass api_key directly via Gemini.client_kwargs to stay concurrency-safe without mutating os.environ.
    chosen_llm = llm if llm is not None else Gemini(model=model, client_kwargs={"api_key": api_key})
    agent = LlmAgent(
        name="repeats_coach",
        model=chosen_llm,
        instruction=instruction,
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
    eval_events: list[dict] = []
    async for event in runner.run_async(user_id=user_id, session_id=session_id, new_message=message):
        if event.content and event.content.parts:
            if include_eval_trace and not event.is_final_response():
                eval_events.append({"author": event.author or "repeats_coach", "content": event.content})
            if event.is_final_response():
                for part in event.content.parts:
                    if getattr(part, "text", None) and not getattr(part, "thought", False):
                        answer_parts.append(part.text)

    answer = "\n".join(answer_parts).strip()
    plan = captured["plan"]
    if plan is None:
        if captured["tracks"]:
            plan = {"kind": "tracks", "main": None, "options": [], "tracks": captured["tracks"], "evidence": [], "graph_hops": [], "trace": []}
        elif not captured["tool_calls"] and not answer:
            fallback = await _run_local_fallback(store, prompt, parsed, session_id, default_where, memory)
            plan = fallback["plan"]
    elif captured["tracks"]:
        plan["tracks"] = captured["tracks"]

    if not answer:
        if plan is not None:
            answer = _format_local_answer(prompt, parsed, plan, tracks=captured["tracks"])
        elif captured["tool_calls"]:
            names = ", ".join(t["name"] for t in captured["tool_calls"])
            answer = f"Updated via {names}."
        else:
            answer = "No matching workout found."
    out = {
        "session_id": session_id,
        "mode": "gemini-adk",
        "model": model,
        "answer": answer,
        "tool_calls": captured["tool_calls"],
        "plan": plan,
        "simulation": captured["simulation"],
        "parsed": parsed,
        "memory": memory.get_profile(),
    }
    if include_eval_trace:
        out["_eval_events"] = eval_events
        out["_eval_instruction"] = instruction
    return out
