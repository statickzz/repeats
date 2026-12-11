"""End-to-end checks against the committed Bordeaux store."""
import json
import os
import subprocess
import sys
import time

import pytest

from repeats import Planner, to_gpx
from repeats.planner import _fulltext

STORE = os.path.join(os.path.dirname(__file__), "..", "data", "bordeaux.rl")
pytestmark = pytest.mark.skipif(not os.path.exists(STORE), reason="data/bordeaux.rl is not built")
QUINCONCES = (44.8440, -0.5738)


@pytest.fixture(scope="module")
def planner():
    p = Planner(STORE)
    yield p
    p.close()


def test_fulltext_query_is_sanitized():
    assert _fulltext("Parc du Mirail") == "mirail~"
    assert _fulltext("wal^x ~ * (rue) OR") == "wal x or"
    assert _fulltext("  ") == ""


def test_loose_name_resolves_through_the_neighbouring_quarter(planner):
    loc = planner.locate("parc du mirail")
    assert loc["place"]["name"] == "Le Mirail"
    assert loc["park"]["name"] == "Parc de la mairie"
    assert any("NEAR" in step for step in loc["evidence"])


def test_typo_and_accents_still_resolve(planner):
    assert planner.find_place("mirial")[0]["name"] in ("Le Mirail", "Résidence Le Mirail")
    assert any("Bétailhe" in h["name"] for h in planner.find_place("chateau betailhe"))


def test_hills_inside_the_park(planner):
    loc = planner.locate("parc du mirail")
    hills = planner.hills(place=loc["park"]["id"])
    assert hills and hills[0]["gain"] >= 20 and 150 <= hills[0]["metres"] <= 400
    assert hills[0]["grade"] >= 5


def test_interval_stretch_is_long_flat_and_uninterrupted(planner):
    found = planner.stretches(*QUINCONCES, length=900, geometry=True)
    assert found
    best = found[0]
    assert 900 <= best["metres"] <= 1170
    assert best["ele_range"] <= 0.012 * best["metres"]
    assert len(best["line"]) >= len(best["ids"])
    stops = planner._q("UNWIND $ids AS id MATCH (j:Junction {id: id}) WHERE j.stop RETURN count(j) AS n",
                       {"ids": best["ids"]})[0]["n"]
    assert stops == 0, "a stretch must not contain a crossing, a traffic light or a road intersection"


def test_long_route_meets_no_traffic_light(planner):
    route = planner.long_route(*QUINCONCES, one_way_m=5000)
    assert route and route["traffic_lights"] == 0
    assert 3000 <= route["metres"] <= 8000


def test_parc_bordelais_intervals_and_long_run(planner):
    iv = planner.session("Parc Bordelais", kind="intervals", length=900, geometry=True)
    assert iv["main"] is not None and 900 <= iv["main"]["metres"] <= 1170
    lr = planner.session("Parc Bordelais", kind="long", length=5000, geometry=True)
    assert lr["main"] is not None and lr["main"]["traffic_lights"] == 0


def test_session_explains_itself(planner):
    plan = planner.session("parc du mirail", kind="hills")
    assert plan["main"]["gain"] >= 20
    assert len(plan["evidence"]) >= 3
    assert plan["approach"]["metres"] > 0


def test_unknown_place_is_a_clear_error(planner):
    with pytest.raises(LookupError):
        planner.locate("zzzzqqqq")


def test_every_answer_is_fast(planner):
    t = time.perf_counter()
    planner.session("quinconces", kind="intervals")
    planner.session("parc du mirail", kind="hills")
    planner.session("quinconces", kind="long", length=5000)
    assert time.perf_counter() - t < 3.0


def test_gpx_export():
    import xml.etree.ElementTree as ET

    gpx = to_gpx([[44.84, -0.57], [44.85, -0.58]], "Parc <A> & B")
    assert gpx.count("<trkpt") == 2 and gpx.startswith("<?xml")
    assert "&lt;A&gt; &amp; B" in gpx
    root = ET.fromstring(gpx)
    assert root.tag.endswith("gpx")


def test_workout_full_line_continuity_for_hills_and_odd_intervals(planner):
    hills = planner.session("parc du mirail", kind="hills", geometry=True, reps=4)
    app_line = hills["approach"]["line"]
    main_line = hills["main"]["line"]
    w_hills = hills["workout"]
    assert w_hills["total_m"] == 2 * round(hills["approach"]["metres"]) + 4 * 2 * round(hills["main"]["metres"])
    assert len(w_hills["full_line"]) == 2 * len(app_line) + 4 * 2 * len(main_line)
    assert w_hills["full_line"][0] == w_hills["full_line"][-1]

    odd_iv = planner.session("quinconces", kind="intervals", length=900, geometry=True, reps=3)
    o_app = odd_iv["approach"]["line"]
    o_main = odd_iv["main"]["line"]
    w_odd = odd_iv["workout"]
    assert w_odd["total_m"] == 2 * round(odd_iv["approach"]["metres"]) + 4 * round(odd_iv["main"]["metres"])
    assert len(w_odd["full_line"]) == 2 * len(o_app) + 4 * len(o_main)
    assert w_odd["full_line"][0] == w_odd["full_line"][-1]

    even_iv = planner.session("quinconces", kind="intervals", length=900, geometry=True, reps=4)
    e_app = even_iv["approach"]["line"]
    e_main = even_iv["main"]["line"]
    w_even = even_iv["workout"]
    assert len(w_even["full_line"]) == 2 * len(e_app) + 4 * len(e_main)
    assert w_even["full_line"][0] == w_even["full_line"][-1]


def test_avoided_spots_are_excluded_from_planning(planner):
    baseline = planner.session("jardin public", kind="intervals", length=400)
    assert baseline["main"]["start"]["place"] == "Jardin Public"
    filtered = planner.session("jardin public", kind="intervals", length=400, avoided=["Jardin Public"])
    assert filtered["main"] is not None
    assert filtered["main"]["start"]["place"] != "Jardin Public"
    assert filtered["main"]["start"]["id"] != baseline["main"]["start"]["id"]

    hills_avoided = planner.session("parc du mirail", kind="hills", avoided=["Parc de la mairie"])
    assert hills_avoided["main"] is not None
    assert not any("inside Parc de la mairie" in e for e in hills_avoided["evidence"])


def test_mcp_server_roundtrip(tmp_path):
    mem_store = str(tmp_path / "mcp_mem.rl")
    proc = subprocess.Popen([sys.executable, "-m", "repeats.mcp_server", STORE, mem_store],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)

    def rpc(i, method, params=None):
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": i, "method": method, "params": params or {}}) + "\n")
        proc.stdin.flush()
        return json.loads(proc.stdout.readline())

    try:
        assert rpc(1, "initialize", {"protocolVersion": "2025-06-18"})["result"]["serverInfo"]["name"] == "repeats"
        tools = rpc(2, "tools/list")["result"]["tools"]
        assert {t["name"] for t in tools} == {
            "find_place", "find_interval_stretch", "find_hills", "plan_long_run",
            "find_tracks", "plan_session", "export_gpx", "get_runner_profile",
            "remember_preference", "avoid_place", "save_workout", "simulate_nonstop_crossing",
        }
        res = rpc(3, "tools/call", {"name": "plan_session", "arguments": {"where": "parc du mirail", "kind": "hills", "reps": 5}})
        text = res["result"]["content"][0]["text"]
        assert len(text) < 8000, "an answer must stay small enough for an agent's context"
        plan = json.loads(text)
        assert plan["main"]["gain"] >= 20 and "ids" not in plan["main"] and plan["workout"]["reps"] == 5
        gpx_res = rpc(4, "tools/call", {"name": "export_gpx", "arguments": {"where": "quinconces", "kind": "intervals", "length_m": 900}})
        gpx_payload = json.loads(gpx_res["result"]["content"][0]["text"])
        assert gpx_payload["points"] >= 5 and gpx_payload["gpx"].startswith("<?xml")
        mem_set = rpc(5, "tools/call", {"name": "remember_preference", "arguments": {"key": "night_lit_priority", "value": "true"}})
        mem_set_payload = json.loads(mem_set["result"]["content"][0]["text"])
        assert mem_set_payload["stored"] is True and mem_set_payload["key"] == "lit_priority"
        avoid_res = rpc(6, "tools/call", {"name": "avoid_place", "arguments": {"name": "Quai Richelieu", "reason": "crowded"}})
        assert json.loads(avoid_res["result"]["content"][0]["text"])["avoided"] is True
        save_res = rpc(7, "tools/call", {"name": "save_workout", "arguments": {"where": "Parc du Mirail", "kind": "hills", "length_m": 250, "summary": "5 x 250 m"}})
        assert json.loads(save_res["result"]["content"][0]["text"])["logged"] is True
        mem_get = rpc(8, "tools/call", {"name": "get_runner_profile", "arguments": {}})
        prof = json.loads(mem_get["result"]["content"][0]["text"])
        assert prof["preferences"]["lit_priority"] == "true"
        assert prof["avoided"][0]["name"] == "Quai Richelieu"
        assert prof["recent_workouts"][0]["place"] == "Parc du Mirail"
        tr_res = rpc(9, "tools/call", {"name": "find_tracks", "arguments": {"where": "quinconces", "radius_m": 3000}})
        assert "tracks" in json.loads(tr_res["result"]["content"][0]["text"])
        # Avoided spots must also apply to find_hills, find_interval_stretch, and export_gpx.
        rpc(10, "tools/call", {"name": "avoid_place", "arguments": {"name": "Parc de la mairie", "reason": "avoided"}})
        hills_res = json.loads(rpc(11, "tools/call", {"name": "find_hills", "arguments": {"where": "parc du mirail"}})["result"]["content"][0]["text"])
        assert hills_res["scope"] == "within 1.5 km"
        # Path traversal in export_gpx output_path must be rejected cleanly.
        trav = rpc(12, "tools/call", {"name": "export_gpx", "arguments": {"where": "quinconces", "output_path": "../escape.gpx"}})
        assert trav["result"]["isError"] and "ValueError" in trav["result"]["content"][0]["text"]
        # Malformed JSON must return JSON-RPC -32700 without terminating the server.
        proc.stdin.write("{not valid json\n")
        proc.stdin.flush()
        parse_err = json.loads(proc.stdout.readline())
        assert parse_err["error"]["code"] == -32700
        bad = rpc(13, "tools/call", {"name": "find_hills", "arguments": {"where": "zzzzqqqq"}})
        assert bad["result"]["isError"] and "LookupError" in bad["result"]["content"][0]["text"]
    finally:
        proc.stdin.close()
        proc.wait(timeout=10)


def test_mcp_server_anchors_memory_beside_store_regardless_of_cwd(tmp_path):
    import shutil

    store_dir = tmp_path / "city_store"
    store_dir.mkdir()
    copied_store = store_dir / "bordeaux.rl"
    shutil.copy2(STORE, copied_store)
    other_cwd = tmp_path / "unrelated_cwd"
    other_cwd.mkdir()

    proc = subprocess.Popen(
        [sys.executable, "-m", "repeats.mcp_server", str(copied_store)],
        cwd=str(other_cwd), stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )
    try:
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "remember_preference", "arguments": {"key": "surface", "value": "soft"}}}) + "\n")
        proc.stdin.flush()
        resp = json.loads(proc.stdout.readline())
        assert json.loads(resp["result"]["content"][0]["text"])["stored"] is True
        assert (store_dir / "runner_memory.rl").exists()
        assert not (other_cwd / "data").exists()
    finally:
        proc.stdin.close()
        proc.wait(timeout=10)


def test_workout_parser_and_local_coach(monkeypatch, tmp_path):
    import asyncio
    from repeats.agent import ask_coach, parse_workout_prompt

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    mem_store = str(tmp_path / "coach_mem.rl")

    p = parse_workout_prompt("4x4 min à 4:15/km ce soir vers les quais de Bordeaux, plat, éclairé et zéro feu rouge")
    assert p["kind"] == "intervals"
    assert 935 <= p["length_m"] <= 945
    assert p["lit_priority"] is True

    p_hills = parse_workout_prompt("Séance de côtes au parc du mirail")
    assert p_hills["kind"] == "hills" and p_hills["where"] == "parc du mirail"

    p_long = parse_workout_prompt("Sortie longue de 10 km vers quinconces")
    assert p_long["kind"] == "long" and p_long["length_m"] == 5000

    res = asyncio.run(ask_coach(STORE, "4x4 min à 4:15/km ce soir vers les quais de Bordeaux", api_key="", memory_store=mem_store))
    assert res["mode"] == "local-fallback"
    assert res["plan"]["main"] is not None
    assert len(res["plan"]["main"]["profile"]) >= 2
    assert len(res["plan"]["trace"]) >= 2
    assert len(res["plan"]["graph_hops"]) >= 2

    # Preference-only and avoidance-only prompts must not capture bogus places or trigger false 'paved'.
    p_pref = parse_workout_prompt("Remember I always run at night and prefer soft park trails", default_where="quinconces")
    assert p_pref["where"] == "quinconces" and p_pref["lit_priority"] is True and p_pref["surface"] == "soft"
    assert p_pref["has_workout_intent"] is False
    pref_res = asyncio.run(ask_coach(STORE, "Remember I always run at night and prefer soft park trails", api_key="", default_where="quinconces", memory_store=mem_store))
    assert pref_res["plan"] is None
    assert pref_res["memory"]["preferences"]["lit_priority"] == "true"
    assert pref_res["memory"]["preferences"]["surface"] == "soft"

    p_avoid = parse_workout_prompt("Never route me through Jardin Public", default_where="quinconces")
    assert p_avoid["where"] == "quinconces" and p_avoid["surface"] == "any" and p_avoid["has_workout_intent"] is False
    avoid_res = asyncio.run(ask_coach(STORE, "Never route me through Jardin Public", api_key="", default_where="quinconces", memory_store=mem_store))
    assert avoid_res["plan"] is None
    assert any("jardin public" in a["name"].lower() for a in avoid_res["memory"]["avoided"])

    # Negations, apostrophe minutes, city-aware 'quais', and transparent unknown-place fallback.
    p_neg = parse_workout_prompt("Remember I prefer paved roads, not soft trails", default_where="quinconces")
    assert p_neg["surface"] == "paved"
    p_apos = parse_workout_prompt("4x4' at 4:15/km near Champ de Mars", city_name="Paris")
    assert 935 <= p_apos["length_m"] <= 945 and p_apos["reps"] == 4
    assert parse_workout_prompt("intervals along the quais", city_name="Paris")["where"] == "quai de la tournelle"
    assert parse_workout_prompt("intervals along the quais", city_name="Bordeaux")["where"] == "quai des chartrons"
    p_multi_prep = parse_workout_prompt("10 km long run in the evening near Place des Vosges", city_name="Paris")
    assert p_multi_prep["where"] == "place des vosges" and p_multi_prep["kind"] == "long" and p_multi_prep["lit_priority"] is True
    unk = asyncio.run(ask_coach(STORE, "intervals near Atlantisxyz", api_key="", default_where="quinconces", city_name="Bordeaux", memory_store=mem_store))
    assert "could not find" in unk["answer"].lower() and unk["plan"]["main"] is not None


def test_web_api_endpoints(monkeypatch, tmp_path):
    from starlette.testclient import TestClient
    from repeats.server import create_app

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    mem_store = str(tmp_path / "api_mem.rl")
    client = TestClient(create_app(STORE, memory_store=mem_store))
    h = client.get("/api/health")
    assert h.status_code == 200 and h.json()["junctions"] > 90000

    s = client.get("/api/session", params={"where": "parc du mirail", "kind": "hills", "city": "bordeaux"})
    assert s.status_code == 200
    body = s.json()
    assert body["main"]["gain"] >= 20
    assert body["approach"]["line"]

    c = client.post("/api/coach", json={"prompt": "Sortie longue de 10 km vers quinconces", "city": "bordeaux"})
    assert c.status_code == 200
    body = c.json()
    assert body["plan"]["main"]["traffic_lights"] == 0
    assert body["plan"]["comparison"]["type"] == "classic_route"
    assert len(body["plan"]["workout"]["full_line"]) > len(body["plan"]["main"]["line"])

    # Multi-turn follow-up keeps the same location while switching workout parameters.
    sid = body["session_id"]
    c1 = client.post("/api/coach", json={"prompt": "4x4 min à 4:15/km ce soir vers les quais de Bordeaux", "city": "bordeaux", "session_id": sid})
    assert c1.status_code == 200 and c1.json()["parsed"]["length_m"] >= 930
    c2 = client.post("/api/coach", json={"prompt": "Plutôt des blocs de 600 m", "city": "bordeaux", "session_id": sid})
    assert c2.status_code == 200
    p2 = c2.json()["parsed"]
    assert p2["where"] == "quai des chartrons" and p2["length_m"] == 600 and p2["lit_priority"] is True

    # Clicking outside the active city coverage returns a clear 400 error.
    out_of_bounds = client.get("/api/session", params={"where": "40.7128,-74.0060", "city": "bordeaux"})
    assert out_of_bounds.status_code == 400
    assert "outside" in out_of_bounds.json()["error"].lower()

    assert client.get("/api/session", params={"where": "quinconces", "city": "bordeaux", "kind": "sprint"}).status_code == 400
    assert client.get("/api/session", params={"where": "quinconces", "city": "bordeaux", "length": "abc"}).status_code == 400
    assert client.get("/api/session", params={"where": "quinconces", "city": "bordeaux", "length": "50"}).status_code == 400
    assert client.get("/api/session", params={"where": "quinconces", "city": "bordeaux", "length": "25000"}).status_code == 400
    assert client.get("/api/session", params={"where": "quinconces", "city": "bordeaux", "surface": "sand"}).status_code == 400
    assert client.post("/api/coach", content="{bad json", headers={"content-type": "application/json"}).status_code == 400
    assert client.post("/api/gpx", content="{bad json", headers={"content-type": "application/json"}).status_code == 400
    assert client.post("/api/gpx", json={"line": ["bad"]}).status_code == 400
    assert client.post("/api/gpx", json={"line": [[44.84, "nan"]]}).status_code == 400
    gpx_ok = client.post("/api/gpx", json={"line": [[44.84, -0.57], [44.85, -0.58]], "name": "Quais & Parc"})
    assert gpx_ok.status_code == 200 and "&amp;" in gpx_ok.text

    # Clearing memory resets in-session fallback state too.
    assert client.delete("/api/memory").status_code == 200
    after_clear = client.post("/api/coach", json={"prompt": "4x4 min intervals near quinconces", "city": "bordeaux", "session_id": sid})
    assert after_clear.status_code == 200 and after_clear.json()["parsed"]["lit_priority"] is False


def test_cli_coach_uses_active_store_default(monkeypatch, tmp_path, capsys):
    from repeats.cli import main, resolve_cli_store
    from repeats.slice import export as export_slice

    assert resolve_cli_store("ui", "data/bordeaux.rl") == "data/bordeaux.rl"
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    mem_store = str(tmp_path / "cli_mem.rl")
    main(["--store", STORE, "coach", "4x4 min intervals", "--memory", mem_store])
    payload = json.loads(capsys.readouterr().out)
    assert payload["mode"] == "local-fallback"
    assert payload["plan"]["main"] is not None
    assert payload["parsed"]["where"] == "quinconces"

    # Direct CLI subcommands + clean LookupError handling + slice export roundtrip.
    main(["--store", STORE, "place", "quinconces"])
    assert json.loads(capsys.readouterr().out)
    main(["--store", STORE, "hills", "parc du mirail"])
    assert json.loads(capsys.readouterr().out)["results"][0]["gain"] >= 20
    with pytest.raises(SystemExit) as exc:
        main(["--store", STORE, "session", "zzzzqqqq"])
    assert exc.value.code == 1
    assert "Error:" in capsys.readouterr().err

    out_slice = tmp_path / "mini_slice.json"
    export_slice(STORE, str(out_slice), 44.8440, -0.5738, 600)
    sliced = json.loads(out_slice.read_text(encoding="utf-8"))
    assert len(sliced["junctions"]) > 100 and len(sliced["run"]) > 100


def test_hill_bounds_helper():
    from repeats.planner import _hill_bounds

    assert _hill_bounds(None) == (150, 400)
    assert _hill_bounds(900) == (150, 400)
    assert _hill_bounds(200) == (120, 280)


def test_elevation_region_detection():
    from repeats.elevation import in_france

    # French cities (mainland + Corsica) use IGN RGE ALTI
    assert in_france(48.815, 2.245, 48.902, 2.418) is True     # Paris
    assert in_france(44.78, -0.68, 44.91, -0.49) is True       # Bordeaux
    assert in_france(45.70, 4.77, 45.81, 4.90) is True         # Lyon
    assert in_france(41.88, 8.68, 41.95, 8.78) is True         # Ajaccio (Corsica)
    # Neighbouring European & global cities route to Open-Meteo Copernicus DEM
    assert in_france(50.80, 4.30, 50.90, 4.44) is False        # Brussels
    assert in_france(46.17, 6.10, 46.24, 6.20) is False        # Geneva
    assert in_france(47.34, 8.48, 47.42, 8.60) is False        # Zurich
    assert in_france(45.42, 9.12, 45.52, 9.25) is False        # Milan
    assert in_france(49.58, 6.08, 49.65, 6.18) is False        # Luxembourg
    assert in_france(43.23, -2.97, 43.29, -2.89) is False      # Bilbao
    assert in_france(37.70, -122.52, 37.82, -122.35) is False  # San Francisco
