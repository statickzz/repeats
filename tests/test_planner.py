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
    gpx = to_gpx([[44.84, -0.57], [44.85, -0.58]], "test")
    assert gpx.count("<trkpt") == 2 and gpx.startswith("<?xml")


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
            "find_tracks", "plan_session", "export_gpx", "get_runner_profile", "remember_preference",
        }
        res = rpc(3, "tools/call", {"name": "plan_session", "arguments": {"where": "parc du mirail", "kind": "hills"}})
        text = res["result"]["content"][0]["text"]
        assert len(text) < 8000, "an answer must stay small enough for an agent's context"
        plan = json.loads(text)
        assert plan["main"]["gain"] >= 20 and "ids" not in plan["main"]
        gpx_res = rpc(4, "tools/call", {"name": "export_gpx", "arguments": {"where": "quinconces", "kind": "intervals", "length_m": 900}})
        gpx_payload = json.loads(gpx_res["result"]["content"][0]["text"])
        assert gpx_payload["points"] >= 5 and gpx_payload["gpx"].startswith("<?xml")
        mem_set = rpc(5, "tools/call", {"name": "remember_preference", "arguments": {"key": "surface", "value": "soft"}})
        assert json.loads(mem_set["result"]["content"][0]["text"])["stored"] is True
        mem_get = rpc(6, "tools/call", {"name": "get_runner_profile", "arguments": {}})
        assert json.loads(mem_get["result"]["content"][0]["text"])["preferences"]["surface"] == "soft"
        tr_res = rpc(7, "tools/call", {"name": "find_tracks", "arguments": {"where": "quinconces", "radius_m": 3000}})
        assert "tracks" in json.loads(tr_res["result"]["content"][0]["text"])
        bad = rpc(8, "tools/call", {"name": "find_hills", "arguments": {"where": "zzzzqqqq"}})
        assert bad["result"]["isError"] and "LookupError" in bad["result"]["content"][0]["text"]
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


def test_elevation_region_detection():
    from repeats.elevation import in_france

    assert in_france(48.815, 2.245, 48.902, 2.418) is True
    assert in_france(37.70, -122.52, 37.82, -122.35) is False
