# Judges guide: repeats (Relate by Neo4j Hackathon)

**Demo video (1 min 58 s):** [Watch on YouTube](https://youtu.be/AwQp-2YVRgc)

Three ways to check the project, in 1, 5, or 10 minutes. The browser demo, the local app, and the MCP server all run without an API key. The README section [Check against official traffic-light data](README.md#check-against-official-traffic-light-data) also compares the graphs with the traffic-light inventories that the City of Paris and Bordeaux Métropole publish.

## Path 1: one minute in the browser (Relate WebAssembly and OPFS)

Everything in this path runs inside the browser tab through Relate WebAssembly 1.6.0 (`web/worker.js`), with runner memory kept in an OPFS store (`opfs://repeats-memory`). There is no server and no key.

1. **Hill repeats in Paris, from a live Relate query:**
   [open Buttes-Chaumont hill repeats](https://statickzz.github.io/repeats/?app=1&q=Hill+repeats+at+Parc+des+Buttes-Chaumont).
   Check that the badge reads `Browser · 19,998 nodes · OPFS` and that the climb shows `289 m`, `+32.3 m`, and `11.2%`. Expand `Graph query & Cypher proof` to see the hops and timings.
2. **Graph X-Ray and transactional What-If simulation:**
   [open Graph X-Ray + What-If](https://statickzz.github.io/repeats/?app=1&xray=1&sim=1).
   Graph X-Ray queries `(:Block)-[:LINK {signal: true}]->(:Block)` to show the largest uninterrupted running areas and the single traffic lights that split them. The What-If simulation replaces the selected light with a nonstop crossing, such as a footbridge or an underpass. It runs inside Relate WebAssembly 1.6.0 between `db.begin()` and `db.rollback()`, adds temporary `[:RUN]` relationships across the crossing, and draws the nonstop `SHORTEST 1 [:RUN]` route this opens. Click `Verify rollback in Cypher` to confirm `remaining_simulated_edges = 0` live.
3. **Cypher console on both graphs:**
   [open the console](https://statickzz.github.io/repeats/?app=1&cypher=1).
   Switch between `City Topology Graph` and `Runner Memory Graph` (`opfs://repeats-memory`), run a preset or your own read-only query, and press `Ctrl+Enter`.
4. **Memory that survives a reload:**
   send `Remember I prefer soft park trails and never route me through Parc de la mairie` and check that the `Memory:` pills appear. After a hard reload, the OPFS store still holds both pills, and later routes leave out Parc de la mairie.

## Path 2: five minutes on the full city graphs (Paris, Bordeaux, MCP)

Needs Python 3.10+ and `uv`. A `GEMINI_API_KEY` is optional and turns on the multi-turn Google ADK coach (Gemini 3.5 Flash-Lite).

```bash
uv venv && uv pip install -e ".[agent,ui,test]"
.venv/bin/repeats ui --port 8766
```

Open `http://127.0.0.1:8766` and try:

- **10 km long run from Jardin du Luxembourg:** click `10 km long run from Jardin du Luxembourg with zero traffic lights`. The route has 0 traffic lights, and the classic shortest path shown for comparison crosses 8 in the graph. Against the City of Paris inventory, no official light stands within 25 m of the run's road crossings, and the 8 lights of the classic path sit at 3 intersections that the city lists as signalised ([official check](README.md#check-against-official-traffic-light-data)).
- **Graph X-Ray and What-If transactions on Paris (209,519 junctions) and Bordeaux (94,175 junctions):** click `Graph X-Ray` at the top right of the map. In Paris, the first bottleneck is the traffic light on Rue de Crimée, between the 35.8 km network around Parc de la Villette and 4.1 km along the Bassin de la Villette (39.9 km together). Keep `#1` (Rue de Crimée) checked (selected by default), also check `#2` (Allée du Zénith), and click `Simulate nonstop crossings (2)`. A rolled-back Relate transaction replaces both lights with nonstop crossings, merges 3 areas into 40.7 km, draws the nonstop `[:RUN]` routes in violet, and verifies that 0 simulated relationships remain. You can also ask in chat: `What if runners could cross at Rue de Crimee without stopping?`. The README section [For cities](README.md#for-cities) lists the top lights for both cities.
- **Automatic city switch:** while on Paris, send `4x4 min at 3:00/km in Bordaeux` (with the typo) or `4x4 min along Quai des Chartrons`. Fuzzy matching and Relate full-text indexes in both stores switch the app to Bordeaux, which computes the 1,333 m block and draws the riverfront stretch. No city or landmark list is hardcoded.
- **Cypher console:** click `Cypher` in the chat header to query `data/paris.rl`, `data/bordeaux.rl`, or `data/runner_memory.rl`. Write and schema queries are refused with HTTP 400.
- **MCP server (12 tools):** `.venv/bin/repeats --store data/paris.rl serve`.

## Path 3: ten minutes of automated checks

```bash
# 1. Python tests: units, graph checks, MCP, memory, What-If rollback, and HTTP API (55 tests)
.venv/bin/python -m pytest -q

# 2. Headless Chromium test of Relate WebAssembly, OPFS, Graph X-Ray, What-If TX rollback, and Cypher console
python3 scripts/browser_e2e.py

# 3. 30-scenario evaluation of the live Google ADK coach (needs GEMINI_API_KEY in .env)
.venv/bin/python scripts/eval_coach.py

# 4. Check of both graphs against the official traffic-light inventories of Paris and Bordeaux Métropole (downloads about 90 MB)
.venv/bin/python -I scripts/check_official_signals.py
```

## Relate capabilities, tools, and AI use

- **Relate version:** 1.6.0 (`relate-db` for Python, `@relate/relate-wasm` for the browser).
- **Storage modes:** read-only single-file `.rl` stores (`data/paris.rl` and `data/bordeaux.rl`, compacted with `relate clone`), a writable `.rl` runner memory (`data/runner_memory.rl`), and Relate WebAssembly with OPFS storage in the browser (`opfs://repeats-memory`).
- **Query and index features:** point indexes (`point.distance`), full-text indexes (`standard-folding` and fuzzy `~`), `SHORTEST 1` over typed relationships (`[:RUN]`, `[:RUN|CROSS]`), quantified path patterns (at least 3% grade on every hop), `CALL` subqueries, explicit rolled-back transactions (`autocommit = False` + `rollback()` locally; `db.begin()` + `db.rollback()` in WASM) for What-If simulations, and `MERGE` writes for memory.
- **Performance rule:** route searches follow precomputed relationship types (`[:RUN|CROSS]`). On Paris with Relate 1.6.0, the same filter written as a per-hop `WHERE` inside a quantified path pattern ran past a 40 s timeout, while the typed search answers in 4 to 20 ms. The slowdown is reported upstream with a minimal reproduction in [relatedb/relate#1741](https://github.com/relatedb/relate/issues/1741). The Relate team replied on the issue that it tracks the problem internally.
- **Third-party tools:** Google ADK (`LlmAgent` function tools and `HallucinationsV1Evaluator`), Gemini 3.5 Flash-Lite and Flash, the MCP stdio protocol, OpenStreetMap (ODbL), IGN RGE ALTI and Open-Meteo Copernicus DEM, Leaflet, Starlette, and Playwright.
- **AI coding assistants:** Claude Code (Anthropic) and Google Antigravity were used throughout the project (feasibility study, most of the code, tests, and documentation) under the author's direction and review. The README section [Prior work and AI use](README.md#prior-work-and-ai-use) gives the full statement, including prior work (none) and where to enter a Gemini key.
- **Logo:** designed with Google's Nano Banana 3 image model and redrawn as SVG with Claude Code.
