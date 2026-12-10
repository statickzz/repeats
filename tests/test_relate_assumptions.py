"""The Relate behaviours this project depends on, checked by running Relate itself.

Each test states one claim taken from the Relate 1.2.0 documentation and verifies it against
the installed engine, so a future release that changes the behaviour fails here first.
Tests that need the `relate` command-line binary are skipped unless RELATE_BIN points to it.
"""
import inspect
import json
import os
import select
import shutil
import subprocess
import threading

import pytest
import relate

RELATE_BIN = os.environ.get("RELATE_BIN") or shutil.which("relate")
needs_cli = pytest.mark.skipif(not RELATE_BIN, reason="set RELATE_BIN to the relate binary")
ENV = dict(os.environ, DO_NOT_TRACK="1", RELATE_TELEMETRY="0")


def rows(conn, statement, params=None):
    return [dict(r) for r in conn.execute(statement, params or {})]


@pytest.fixture
def conn():
    c = relate.connect(":memory:")
    yield c
    c.close()


@pytest.fixture
def triangle(conn):
    """A to B directly in one long hop (1000 m), or through C in two short hops (10 m each)."""
    conn.execute("""CREATE (a:N {name: 'a'}), (b:N {name: 'b'}), (c:N {name: 'c'}),
(a)-[:R {len: 1000.0}]->(b), (a)-[:R {len: 10.0}]->(c), (c)-[:R {len: 10.0}]->(b),
(a)-[:FAST {len: 10.0}]->(c), (c)-[:FAST {len: 10.0}]->(b)""")
    return conn


# ---------------------------------------------------------------- Python client
def test_python_client_has_no_statement_timeout():
    params = set(inspect.signature(relate.connect).parameters)
    assert {"database", "namespace", "read_only"}.issubset(params)
    assert "timeout" not in params
    assert "timeout" not in inspect.signature(relate.Connection.execute).parameters


def test_a_connection_belongs_to_the_thread_that_opened_it(conn):
    seen = {}

    def other():
        try:
            conn.execute("RETURN 1")
            seen["error"] = None
        except Exception as e:
            seen["error"] = e

    t = threading.Thread(target=other)
    t.start()
    t.join()
    assert isinstance(seen["error"], relate.ProgrammingError)
    assert rows(conn, "RETURN 1 AS ok") == [{"ok": 1}], "the connection stays usable on its own thread"


def test_single_file_store_cannot_be_read_while_a_writer_holds_it(tmp_path):
    path = str(tmp_path / "s.rl")
    writer = relate.connect(path)
    writer.execute("CREATE (:N)")
    with pytest.raises(relate.OperationalError):
        relate.connect(path, read_only=True)
    writer.close()
    reader = relate.connect(path, read_only=True)
    assert rows(reader, "MATCH (n:N) RETURN count(n) AS n") == [{"n": 1}]
    with pytest.raises(relate.Error):
        reader.execute("CREATE (:N)")
    reader.close()


def test_a_map_parameter_is_not_a_point(conn):
    out = rows(conn, "RETURN point.distance(point({latitude: 44.8, longitude: -0.5}), $p) AS d",
               {"p": {"latitude": 44.9, "longitude": -0.5}})
    assert out == [{"d": None}], "a dict is a MAP: the distance is null, silently"
    out = rows(conn, "RETURN point.distance(point({latitude: 44.8, longitude: -0.5}), point($p)) AS d",
               {"p": {"latitude": 44.9, "longitude": -0.5}})
    assert 11000 < out[0]["d"] < 11200


def test_a_list_property_must_hold_one_type(conn):
    conn.execute("CREATE (:G {geom: [44.8, -0.5, 44.9, -0.6]})")
    with pytest.raises(relate.Error):
        conn.execute("CREATE (:G {geom: [44.8, 'x']})")


# ---------------------------------------------------------------- paths
def test_no_graph_algorithm_library(conn):
    for statement in ("CALL apoc.meta.schema()", "CALL gds.shortestPath.dijkstra.stream('g', {})"):
        with pytest.raises(relate.Error, match="ProcedureNotFound"):
            conn.execute(statement)


def test_shortest_counts_hops_not_metres(triangle):
    out = rows(triangle, """MATCH p = SHORTEST 1 (:N {name: 'a'})-[:R]-+(:N {name: 'b'})
RETURN length(p) AS hops, reduce(m = 0.0, r IN relationships(p) | m + r.len) AS metres""")
    assert out == [{"hops": 1, "metres": 1000.0}], "the 20 m route through c is ignored: it has more hops"


def test_a_where_after_shortest_filters_after_the_selection(triangle):
    out = rows(triangle, """MATCH p = SHORTEST 1 (:N {name: 'a'})-[:R]-+(:N {name: 'b'})
WHERE length(p) >= 2 RETURN length(p) AS hops""")
    assert out == [], "the one-hop path is selected, then dropped; no longer path replaces it"


def test_a_condition_inside_the_pattern_applies_during_the_search(triangle):
    out = rows(triangle, """MATCH p = SHORTEST 1 (:N {name: 'a'}) ((x)-[r:R]-(y) WHERE r.len < 100)+ (:N {name: 'b'})
RETURN length(p) AS hops""")
    assert out == [{"hops": 2}]


def test_a_relationship_type_is_the_cheap_filter(triangle):
    out = rows(triangle, """MATCH p = SHORTEST 1 (:N {name: 'a'})-[:FAST]-+(:N {name: 'b'})
RETURN length(p) AS hops, reduce(m = 0.0, r IN relationships(p) | m + r.len) AS metres""")
    assert out == [{"hops": 2, "metres": 20.0}]


def test_an_explicit_hop_bound_over_500_is_refused(triangle):
    assert rows(triangle, "MATCH p = (:N {name: 'a'})-[:R]-{1,500}(:N {name: 'b'}) RETURN count(p) AS n")[0]["n"] >= 1
    with pytest.raises(relate.Error):
        triangle.execute("MATCH p = (:N {name: 'a'})-[:R]-{1,501}(:N {name: 'b'}) RETURN count(p) AS n")


def test_nested_subqueries_handle_large_batches_or_enforce_budget(conn):
    ok = rows(conn, "UNWIND range(1, 90000) AS i RETURN sum(COUNT { MATCH (n:Nope) }) AS n")
    assert ok == [{"n": 0}]
    # Relate 1.2 enforces a 100k NestedEvaluationBudget; newer releases may raise or lift it.
    try:
        out = rows(conn, "UNWIND range(1, 100001) AS i RETURN sum(COUNT { MATCH (n:Nope) }) AS n")
        assert out == [{"n": 0}]
    except relate.Error as err:
        assert "NestedEvaluationBudget" in str(err)


# ---------------------------------------------------------------- search
def test_point_index_radius_search_returns_the_right_nodes(conn):
    conn.execute("""UNWIND range(0, 2499) AS i
CREATE (:P {i: i, loc: point({latitude: 44.0 + (i % 50) * 0.001, longitude: -0.5 + (i / 50) * 0.001})})""")
    before = rows(conn, """MATCH (p:P) WHERE point.distance(p.loc, point({latitude: 44.025, longitude: -0.475})) < 300
RETURN count(p) AS n""")
    conn.execute("CREATE POINT INDEX p_loc FOR (p:P) ON (p.loc)")
    after = rows(conn, """MATCH (p:P) WHERE point.distance(p.loc, point({latitude: 44.025, longitude: -0.475})) < 300
RETURN count(p) AS n""")
    assert before == after and 0 < after[0]["n"] < 2500


def test_full_text_folds_accents_tolerates_a_typo_and_has_no_stemming(conn):
    conn.execute("CREATE (:Place {name: 'Parc du Château Bétailhe'}), (:Place {name: 'Le Mirail'}), (:Place {name: 'Parc de la mairie'})")
    conn.execute("CREATE FULLTEXT INDEX place_name FOR (p:Place) ON EACH [p.name] "
                 "OPTIONS {indexConfig: {`fulltext.analyzer`: 'standard-folding'}}")

    def search(text):
        return [r["name"] for r in rows(conn, """MATCH (p:Place)
SEARCH p IN (FULLTEXT INDEX place_name FOR $t LIMIT 5) SCORE AS score RETURN p.name AS name ORDER BY score DESC""", {"t": text})]

    assert search("betailhe") == ["Parc du Château Bétailhe"], "accents are folded"
    assert search("mirial~") == ["Le Mirail"], "one typo is tolerated with ~"
    assert search("mirails") == [], "no stemming"
    assert set(search("mirail mairie")) == {"Le Mirail", "Parc de la mairie"}, "several words are alternatives"
    with pytest.raises(relate.Error):
        search("wal^x")  # a stray operator in user text is a syntax error, hence the sanitizer in planner.py


# ---------------------------------------------------------------- command-line binary and MCP server
@needs_cli
def test_clone_is_how_a_single_file_store_shrinks(tmp_path):
    src, dst = str(tmp_path / "big.rl"), str(tmp_path / "small.rl")
    c = relate.connect(src)
    for _ in range(5):
        c.execute("UNWIND range(1, 20000) AS i CREATE (:Tmp {i: i, text: 'xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx'})")
        c.execute("MATCH (t:Tmp) DELETE t")
    c.execute("UNWIND range(1, 100) AS i CREATE (:Keep {i: i})")
    c.close()
    subprocess.run([RELATE_BIN, "clone", src, dst], check=True, env=ENV, capture_output=True)
    assert os.path.getsize(dst) < os.path.getsize(src) / 2
    c = relate.connect(dst, read_only=True)
    assert rows(c, "MATCH (k:Keep) RETURN count(k) AS n") == [{"n": 100}]
    c.close()


@needs_cli
def test_the_cli_has_a_timeout_and_serve_does_not(tmp_path):
    slow = "UNWIND range(1, 20000) AS a UNWIND range(1, 20000) AS b RETURN count(*) AS pairs"
    run = subprocess.run([RELATE_BIN, "--mode", "envelope", "--timeout", "100ms", slow], env=ENV, capture_output=True)
    assert run.returncode == 7
    store = str(tmp_path / "s.rl")
    relate.connect(store).close()
    serve = subprocess.run([RELATE_BIN, "serve", "--mcp", "stdio", "--database", store, "--read-only", "--timeout", "1s"],
                           env=ENV, capture_output=True, stdin=subprocess.DEVNULL, timeout=20)
    assert serve.returncode == 2, "relate serve refuses --timeout: a served statement has no time bound"


def _mcp(store, *flags):
    proc = subprocess.Popen([RELATE_BIN, "serve", "--mcp", "stdio", "--database", store, "--read-only", *flags],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=ENV)

    def rpc(i, method, params=None, notify=False):
        msg = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if not notify:
            msg["id"] = i
        proc.stdin.write((json.dumps(msg) + "\n").encode())
        proc.stdin.flush()
        if notify:
            return None
        assert select.select([proc.stdout], [], [], 30)[0], "no answer from the MCP server"
        return json.loads(proc.stdout.readline())

    rpc(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}})
    rpc(0, "notifications/initialized", notify=True)
    return proc, rpc


@needs_cli
def test_builtin_mcp_server_has_no_row_cap_unless_safe_mode(tmp_path):
    store = str(tmp_path / "s.rl")
    c = relate.connect(store)
    c.execute("UNWIND range(1, 5000) AS i CREATE (:N {i: i})")
    c.close()

    proc, rpc = _mcp(store)
    tools = {t["name"] for t in rpc(2, "tools/list")["result"]["tools"]}
    assert tools == {"read_cypher", "get_schema"}, "read-only: no write_cypher, and nothing purpose-built"
    res = rpc(3, "tools/call", {"name": "read_cypher", "arguments": {"statement": "MATCH (n:N) RETURN n.i AS i"}})
    text = res["result"]["content"][0]["text"]
    assert len(json.loads(text)["rows"]) == 5000, "every row comes back: nothing protects the agent's context"
    proc.kill()

    proc, rpc = _mcp(store, "--safe")
    res = rpc(2, "tools/call", {"name": "read_cypher", "arguments": {"statement": "MATCH (n:N) RETURN n.i AS i"}})
    assert "SafeMode" in json.dumps(res), "safe mode refuses a read without LIMIT"
    res = rpc(3, "tools/call", {"name": "read_cypher", "arguments": {"statement": "MATCH (n:N) RETURN n.i AS i LIMIT 3"}})
    assert len(json.loads(res["result"]["content"][0]["text"])["rows"]) == 3
    proc.kill()
