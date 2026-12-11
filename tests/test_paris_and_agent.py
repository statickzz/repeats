"""End-to-end tests for Paris graph quality, Relate runner memory, ADK tools, and browser slices."""
import json
import os
import time
from pathlib import Path

import pytest

from repeats.agent import _build_adk_tools
from repeats.memory import RunnerMemory
from repeats.store import get_store_worker

ROOT = Path(__file__).resolve().parents[1]
PARIS_STORE = str(ROOT / "data" / "paris.rl")
BORDEAUX_STORE = str(ROOT / "data" / "bordeaux.rl")
pytestmark = pytest.mark.skipif(not os.path.exists(PARIS_STORE), reason="data/paris.rl is not built")


def test_paris_iconic_places_resolve_accurately():
    worker = get_store_worker(PARIS_STORE)
    expected = {
        "Jardin du Luxembourg": "Jardin du Luxembourg",
        "Parc Monceau": "Parc Monceau",
        "Place de la Concorde": "Place de la Concorde",
        "Champ de Mars": "Champ-de-Mars",
        "Parc des Buttes-Chaumont": "Parc des Buttes-Chaumont",
    }

    def _check(pl):
        for query, target in expected.items():
            loc = pl.locate(query)
            assert loc["place"]["name"] == target, f"{query!r} resolved to {loc['place']['name']!r}"
        boulogne = pl.locate("Bois de Boulogne")
        assert "boulogne" in boulogne["place"]["name"].lower()

    worker.run(_check)


def test_paris_parc_monceau_curved_stretch_and_block_links():
    worker = get_store_worker(PARIS_STORE)
    plan = worker.run(lambda pl: pl.session("Parc Monceau", kind="intervals", length=900, geometry=True))
    assert plan["main"] is not None
    assert 900 <= plan["main"]["metres"] <= 1200
    assert plan["main"]["carfree"] >= 0.8
    assert plan.get("connectivity") and plan["connectivity"]["linked_blocks"] >= 1


def test_paris_buttes_chaumont_hills_and_luxembourg_long_run():
    worker = get_store_worker(PARIS_STORE)
    hills = worker.run(lambda pl: pl.session("Parc des Buttes-Chaumont", kind="hills"))
    assert hills["main"] is not None and hills["main"]["gain"] >= 25

    long_plan = worker.run(lambda pl: pl.session("Jardin du Luxembourg", kind="long", length=5000, geometry=True))
    assert long_plan["main"] is not None
    assert long_plan["main"]["traffic_lights"] == 0
    assert long_plan["main"]["round_trip_m"] >= 8000
    assert long_plan["approach"]["metres"] == 0 and long_plan["approach"]["line"] == []
    assert long_plan["comparison"]["type"] == "classic_route"
    assert long_plan["comparison"]["traffic_lights"] >= 5


def test_paris_bois_de_vincennes_all_workout_types():
    worker = get_store_worker(PARIS_STORE)
    for kind, length in (("intervals", 900), ("hills", 300), ("long", 5000)):
        plan = worker.run(lambda pl: pl.session("Bois de Vincennes", kind=kind, length=length, geometry=True))
        assert plan["main"] is not None, f"Bois de Vincennes {kind} returned no route"


def test_paris_soft_surface_pushdown_finds_park_trails():
    worker = get_store_worker(PARIS_STORE)
    soft_plan = worker.run(lambda pl: pl.session("Jardin du Luxembourg", kind="intervals", length=900, surface="soft"))
    assert soft_plan["main"] is not None and soft_plan["main"]["soft"] >= 0.4


def test_custom_city_introspection_computes_real_bounds(tmp_path):
    import shutil
    from repeats.cities import discover_cities, point_in_bounds

    custom = tmp_path / "custom_paris.rl"
    shutil.copy2(PARIS_STORE, custom)
    cities, cid = discover_cities(str(custom))
    assert cid == "custom_paris"
    meta = cities[cid]
    assert 48.80 <= meta["center"][0] <= 48.92 and 2.20 <= meta["center"][1] <= 2.45
    assert point_in_bounds(meta["bounds"], 48.8566, 2.3522) is True
    assert point_in_bounds(meta["bounds"], 44.8440, -0.5738) is False
    assert len(meta["presets"]) == 3


def test_paris_tracks_and_warm_store_speed():
    worker = get_store_worker(PARIS_STORE)
    t0 = time.perf_counter()
    tracks = worker.run(lambda pl: pl.tracks(48.8566, 2.3522, radius=3000, n=5))
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert len(tracks) >= 1
    assert elapsed_ms < 500, f"warm StoreWorker query took {elapsed_ms:.1f} ms"


def test_runner_memory_persists_across_reopen(tmp_path):
    mem_path = str(tmp_path / "runner.rl")
    m1 = RunnerMemory(mem_path)
    m1.set_preference("preferred_surface", "soft", "prefers park paths")
    m1.set_preference("night_lit_priority", "true", "runs after work")
    m1.set_preference("pace", "4:15/km", "threshold")
    m1.avoid_spot("Tunnel Concorde", "heavy traffic")
    m1.log_workout("Paris", "Parc des Buttes-Chaumont", "hills", 289, "6 x 289 m")
    m1.close()

    m2 = RunnerMemory(mem_path)
    try:
        prof = m2.get_profile()
        assert prof["preferences"] == {"lit_priority": "true", "surface": "soft", "target_pace": "4:15/km"}
        assert prof["avoided"][0]["name"] == "Tunnel Concorde"
        assert prof["recent_workouts"][0]["place"] == "Parc des Buttes-Chaumont"
        m2.clear()
        assert m2.get_profile()["preferences"] == {}
    finally:
        m2.close()


def test_adk_toolset_wiring_and_no_env_mutation(tmp_path):
    mem = RunnerMemory(str(tmp_path / "adk_mem.rl"))
    captured = {"plan": None, "tracks": [], "tool_calls": []}
    before_env = os.environ.get("GOOGLE_API_KEY")
    try:
        tools = {fn.__name__: fn for fn in _build_adk_tools(PARIS_STORE, "Paris", mem, captured)}
        assert set(tools) == {
            "get_runner_profile", "remember_preference", "avoid_place",
            "find_place", "find_tracks", "plan_session", "save_workout",
            "simulate_nonstop_crossing",
        }
        assert tools["remember_preference"]("surface", "soft")["stored"] is True
        assert tools["get_runner_profile"]()["preferences"]["surface"] == "soft"
        assert tools["find_tracks"]("Champ de Mars", 2500)["tracks"]
        summary = tools["plan_session"]("Jardin du Luxembourg", "intervals", 900, False, "any", 4)
        assert summary["main"]["metres"] >= 900
        first_start = captured["plan"]["main"]["start"]["id"]
        first_street = next(a.rsplit(" ", 2)[0] for a in captured["plan"]["main"]["along"] if not a.startswith("("))
        tools["avoid_place"](first_street, "crowded")
        summary2 = tools["plan_session"]("Jardin du Luxembourg", "intervals", 900, False, "any", 4)
        assert summary2["main"]["metres"] >= 900
        assert captured["plan"]["main"]["start"]["id"] != first_start
        err_plan = tools["plan_session"]("zzzzqqqq_unknown", "intervals", 900)
        assert "error" in err_plan and "hint" in err_plan
        err_tracks = tools["find_tracks"]("zzzzqqqq_unknown", 2500)
        assert "error" in err_tracks and "hint" in err_tracks
        assert os.environ.get("GOOGLE_API_KEY") == before_env
    finally:
        mem.close()


def test_browser_slices_contain_zone_places_and_tracks():
    expected = {
        "slice_paris.json": "buttes-chaumont",
        "slice_centre.json": "quinconces",
        "slice.json": "mirail",
    }
    for fname, token in expected.items():
        data = json.loads((ROOT / "web" / fname).read_text(encoding="utf-8"))
        names = [p["name"].lower() for p in data["places"]]
        assert any(token in n for n in names), f"{token!r} missing from web/{fname}"
        assert len(data.get("tracks", [])) >= 1, f"no tracks exported in web/{fname}"
        assert len(data.get("toilets", [])) >= 1, f"no toilets exported in web/{fname}"


def test_runner_memory_normalizes_legacy_keys_on_read(tmp_path):
    import time
    import relate

    mem_path = str(tmp_path / "legacy.rl")
    now = int(time.time())
    conn = relate.connect(mem_path)
    try:
        conn.execute(
            "CREATE (:Runner {id: 'default'})-[:PREFERS]->(:Preference {key: 'night_lit_priority', value: 'true', note: '', updated_at: $ts})",
            {"ts": now},
        )
    finally:
        conn.close()

    m = RunnerMemory(mem_path)
    try:
        assert m.get_profile()["preferences"] == {"lit_priority": "true"}
        # Updating canonical key in the same second must cleanly override and remove legacy alias.
        m.set_preference("lit_priority", "false", "switched to mornings")
        assert m.get_profile()["preferences"] == {"lit_priority": "false"}
    finally:
        m.close()


def test_run_gemini_adk_scripted_tool_loop_and_thought_filtering(tmp_path):
    import asyncio
    from google.adk.models.base_llm import BaseLlm
    from google.adk.models.llm_response import LlmResponse
    from google.genai import types
    from pydantic import ConfigDict
    from repeats.agent import _run_gemini_adk

    class ScriptedLlm(BaseLlm):
        model_config = ConfigDict(extra="allow")

        def __init__(self, turns):
            super().__init__(model="scripted-gemini")
            self._turns = list(turns)
            self._idx = 0

        async def generate_content_async(self, llm_request, stream=False):
            parts = self._turns[min(self._idx, len(self._turns) - 1)]
            self._idx += 1
            yield LlmResponse(content=types.Content(role="model", parts=parts))

    mem = RunnerMemory(str(tmp_path / "adk_loop.rl"))
    try:
        tool_llm = ScriptedLlm([
            [types.Part(function_call=types.FunctionCall(
                name="plan_session",
                args={"where": "Champ de Mars", "kind": "intervals", "length_m": 900, "reps": 4},
            ))],
            [
                types.Part(thought=True, text="INTERNAL REASONING DO NOT SHOW"),
                types.Part(text="Run 4 x 953 m flat intervals near Champ de Mars."),
            ],
        ])
        res = asyncio.run(_run_gemini_adk(
            PARIS_STORE, "4x4 min near Champ de Mars", "fake-key", "scripted-gemini",
            {}, "test-adk-tool-loop", "Paris", "jardin du luxembourg", mem, llm=tool_llm,
        ))
        assert res["mode"] == "gemini-adk"
        assert "INTERNAL REASONING" not in res["answer"]
        assert "Champ de Mars" in res["answer"]
        assert res["plan"] is not None and res["plan"]["main"]["metres"] >= 900
        assert len(res["plan"]["options"]) >= 2
        assert res["plan"]["options"][1]["approach"]["line"], "option 2 must carry its own exact approach geometry"

        # Purely conversational reply with no tool call must NOT attach an unrelated fallback route.
        chat_llm = ScriptedLlm([
            [types.Part(text="A Norwegian 4x4 consists of four 4-minute threshold intervals with 3-minute jogs.")],
        ])
        chat_res = asyncio.run(_run_gemini_adk(
            PARIS_STORE, "What is a Norwegian 4x4?", "fake-key", "scripted-gemini",
            {}, "test-adk-chat-only", "Paris", "jardin du luxembourg", mem, llm=chat_llm,
        ))
        assert chat_res["plan"] is None
        assert "Norwegian 4x4" in chat_res["answer"]
    finally:
        mem.close()


def test_build_module_is_importable():
    import repeats.build as b

    assert callable(b.build_graph)


def test_parse_norwegian_4x4_whole_minute_pace_and_bare_city():
    from repeats.agent import parse_workout_prompt

    parsed = parse_workout_prompt(
        "je veux faire un 4x4 norvégien a bordaux (je coure à 3' par km)",
        default_where="quinconces",
        city_name="Bordeaux",
    )
    assert parsed["kind"] == "intervals"
    assert parsed["reps"] == 4
    assert parsed["length_m"] == 1333
    assert parsed["where"] == "quinconces"

    paris_bare = parse_workout_prompt(
        "4x4 min at 4:00/km in Paris",
        default_where="jardin du luxembourg",
        city_name="Paris",
    )
    assert paris_bare["length_m"] == 1000
    assert paris_bare["where"] == "jardin du luxembourg"

    # Pace appearing before 4x4 ('2min par km 4x4') must never mistake 2min/km for interval duration.
    fast_pace = parse_workout_prompt(
        "je veux une run sur bordeaux, jcoure a 2min par km 4x4",
        default_where="quinconces",
        city_name="Bordeaux",
    )
    assert fast_pace["reps"] == 4
    assert fast_pace["length_m"] == 2000
    assert fast_pace["where"] == "quinconces"


def test_adk_bare_city_where_normalizes_to_default_hub(tmp_path):
    from repeats.agent import _build_adk_tools

    mem = RunnerMemory(str(tmp_path / "bare_city.rl"))
    try:
        captured = {"plan": None, "tracks": [], "tool_calls": []}
        tools = {fn.__name__: fn for fn in _build_adk_tools(PARIS_STORE, "Paris", mem, captured, default_where="jardin du luxembourg")}
        res = tools["plan_session"](where="Paris", kind="intervals", length_m=800, duration_min=4, pace_per_km="2:00/km")
        assert res.get("spot") and "fruitier" not in res["spot"].lower()
        assert captured["tool_calls"][-1]["args"]["where"] == "jardin du luxembourg"
        assert captured["tool_calls"][-1]["args"]["length_m"] == 2000
        assert res["target_length_m"] == 2000
    finally:
        mem.close()


def test_server_coach_auto_switches_city_from_prompt(tmp_path, monkeypatch):
    from starlette.testclient import TestClient
    from repeats.server import create_app

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    app = create_app(PARIS_STORE, memory_store=str(tmp_path / "switch_mem.rl"))
    client = TestClient(app)
    res = client.post("/api/coach", json={
        "city": "paris",
        "prompt": "jveux faire un 4x4 à bordaeux je coure a 3' par km",
    })
    assert res.status_code == 200
    body = res.json()
    assert body["city"] == "bordeaux"
    assert body["plan"] is not None
    assert body["plan"]["main"]["metres"] >= 1300
    assert body["plan"]["from"]["lat"] < 46.0
    assert "artigues" not in (body["plan"].get("spot") or "").lower()

    # Relate native full-text multi-store routing must switch cities on landmarks with zero hardcoded lists.
    res_landmark_bdx = client.post("/api/coach", json={
        "city": "paris",
        "prompt": "4x4 min intervals along Quai des Chartrons",
    })
    assert res_landmark_bdx.status_code == 200
    assert res_landmark_bdx.json()["city"] == "bordeaux"

    res_landmark_paris = client.post("/api/coach", json={
        "city": "bordeaux",
        "prompt": "Hill repeats at Parc des Buttes-Chaumont",
    })
    assert res_landmark_paris.status_code == 200
    assert res_landmark_paris.json()["city"] == "paris"

    # Common French/English words like 'parcs' / 'bois' must NOT falsely switch cities.
    res_stay = client.post("/api/coach", json={
        "city": "bordeaux",
        "prompt": "4x4 min in soft parks near Jardin Public",
    })
    assert res_stay.status_code == 200
    assert res_stay.json()["city"] == "bordeaux"


def test_graph_xray_and_readonly_cypher_endpoints(tmp_path):
    from starlette.testclient import TestClient
    from repeats.server import create_app

    app = create_app(PARIS_STORE, memory_store=str(tmp_path / "xray_cypher_mem.rl"))
    client = TestClient(app)

    # 1. Graph X-Ray works on both Paris and Bordeaux and returns real blocks + signal bottlenecks
    for cid in ("paris", "bordeaux"):
        r = client.get(f"/api/xray?city={cid}")
        assert r.status_code == 200
        body = r.json()
        assert body["city"] == cid
        assert body["summary"]["total_blocks"] > 1000
        assert body["summary"]["total_uninterrupted_km"] > 500
        assert len(body["blocks"]) >= 3 and body["blocks"][0]["segments"]
        assert len(body["bottlenecks"]) >= 2
        bn = body["bottlenecks"][0]
        assert bn["merged_m"] >= bn["a_m"] + bn["b_m"] - 2
        assert isinstance(bn["lat"], float) and isinstance(bn["lon"], float)

    # 2. Live read-only Cypher console works on city topology graph with row cap
    rc = client.post("/api/cypher", json={
        "city": "paris",
        "target": "city",
        "query": "MATCH (b:Block) RETURN b.id AS id, round(b.m) AS m ORDER BY m DESC LIMIT 5",
    })
    assert rc.status_code == 200
    cbody = rc.json()
    assert cbody["row_count"] == 5 and cbody["columns"] == ["id", "m"] and not cbody["truncated"]

    # Row cap at 50 even if query requests 100
    rc_cap = client.post("/api/cypher", json={
        "city": "paris",
        "target": "city",
        "query": "MATCH (b:Block) RETURN b.id AS id LIMIT 100",
    })
    assert rc_cap.status_code == 200
    assert rc_cap.json()["row_count"] == 50 and rc_cap.json()["truncated"] is True

    # 3. Read-only Cypher works on persistent runner memory graph
    rm = client.post("/api/cypher", json={
        "target": "memory",
        "query": "MATCH (r:Runner) RETURN r.id AS id",
    })
    assert rm.status_code == 200
    assert rm.json()["target"] == "memory"

    # 4. Write/DDL and multi-statement queries must be cleanly rejected with HTTP 400
    for bad_q in (
        "CREATE (:Injected {x: 1})",
        "MATCH (n) DETACH DELETE n",
        "MERGE (:Runner {id: 'hack'})",
        "MATCH (b:Block) RETURN b LIMIT 1; MATCH (b:Block) RETURN b LIMIT 1",
    ):
        rb = client.post("/api/cypher", json={"city": "paris", "target": "city", "query": bad_q})
        assert rb.status_code == 400, f"Write/multi query should be rejected: {bad_q}"


def test_transactional_what_if_simulation_and_rollback_immutability(tmp_path, monkeypatch):
    import hashlib
    import json
    from starlette.testclient import TestClient
    from repeats.mcp_server import TOOLS, run_tool, slim
    from repeats.planner import Planner
    from repeats.server import create_app

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)

    paris_sha_before = hashlib.sha256(Path(PARIS_STORE).read_bytes()).hexdigest()
    bdx_sha_before = hashlib.sha256(Path(BORDEAUX_STORE).read_bytes()).hexdigest()

    app = create_app(PARIS_STORE, memory_store=str(tmp_path / "sim_mem.rl"))
    client = TestClient(app)

    # 1. Multi-signal compounding simulation on Paris (#1 + #2 share block 140 -> 3 merged blocks)
    xray = client.get("/api/xray?city=paris").json()
    top2 = [[b["a_id"], b["b_id"]] for b in xray["bottlenecks"][:2]]
    res = client.post("/api/simulate", json={"city": "paris", "pairs": top2})
    assert res.status_code == 200
    body = res.json()
    assert body["city"] == "paris"
    assert body["summary"]["signals_simulated"] == 2
    assert body["summary"]["routes_unlocked"] == 2
    assert body["summary"]["largest_after_m"] > body["summary"]["largest_before_m"]
    assert body["merged_components"][0]["block_count"] >= 3
    tx = body["transaction"]
    assert tx["rolled_back"] is True
    assert tx["remaining_simulated_edges"] == 0
    assert tx["run_edges_added"] >= 4
    for s in body["signals_removed"]:
        assert s["before_nonstop_m"] is None
        assert s["after_nonstop_m"] is not None and s["after_nonstop_m"] >= 400
        assert s["after_signals"] == 0
        assert len(s["unlocked_line"]) >= 3

    # 2. Location-based simulation on Bordeaux
    res_bdx = client.post("/api/simulate", json={"city": "bordeaux", "where": "Quai Deschamps", "top_n": 1})
    assert res_bdx.status_code == 200
    bdx_body = res_bdx.json()
    assert bdx_body["summary"]["signals_simulated"] == 1
    assert bdx_body["transaction"]["remaining_simulated_edges"] == 0
    assert bdx_body["signals_removed"][0]["after_signals"] == 0

    # 3. Invalid pair payloads are cleanly rejected with HTTP 400
    assert client.post("/api/simulate", json={"city": "paris", "pairs": []}).status_code == 400
    assert client.post("/api/simulate", json={"city": "paris", "pairs": [[999999, 888888]]}).status_code == 400

    # 4. Local coach handles natural-language what-if prompt and attaches simulation payload
    for prompt in (
        "What if runners could cross at Rue de Crimee without stopping?",
        "What if Paris removes the traffic light at Rue de Crimee?",
    ):
        res_coach = client.post("/api/coach", json={"city": "paris", "prompt": prompt})
        assert res_coach.status_code == 200
        cbody = res_coach.json()
        assert cbody.get("simulation") is not None
        assert cbody["simulation"]["signals_removed"][0]["label"].startswith("Rue de Crim")
        assert cbody["simulation"]["transaction"]["rolled_back"] is True
        assert cbody["simulation"]["transaction"]["remaining_simulated_edges"] == 0
        assert "plain crossing" in cbody["answer"]

    # 5. MCP tool exposes compact simulate_nonstop_crossing without geometry bloat
    assert any(t["name"] == "simulate_nonstop_crossing" for t in TOOLS)
    pl = Planner(PARIS_STORE)
    try:
        mcp_out = slim(run_tool(pl, "simulate_nonstop_crossing", {"top_n": 2}))
        encoded = json.dumps(mcp_out)
        assert len(encoded) < 4096
        assert "unlocked_line" not in encoded
        assert mcp_out["transaction"]["remaining_simulated_edges"] == 0
    finally:
        pl.close()

    # 6. Both committed .rl stores remain bit-for-bit identical on disk
    assert hashlib.sha256(Path(PARIS_STORE).read_bytes()).hexdigest() == paris_sha_before
    assert hashlib.sha256(Path(BORDEAUX_STORE).read_bytes()).hexdigest() == bdx_sha_before
