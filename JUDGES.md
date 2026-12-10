# Judges Guide — `repeats` (Relate by Neo4j Hackathon)

Three fast verification paths — zero API keys required for browser, local, or MCP verification.

---

## Path 1: 1-Minute Zero-Install Verification (Browser Relate WebAssembly + OPFS)

Everything below runs **100% inside your browser tab** via Relate WebAssembly (`web/worker.js`) with durable OPFS runner memory (`opfs://repeats-memory`), no server, and no API key:

1. **1-click Paris Hill Repeats (live Relate WASM query):**
   [Open Buttes-Chaumont hill repeats](https://statickzz.github.io/repeats/?app=1&q=Hill+repeats+at+Parc+des+Buttes-Chaumont)
   - Verify the badge reads `Browser · 19,997 nodes · OPFS`, inspect the matched climb (`289 m`, `+32.3 m`, `11.2%`), and expand **`Graph query & Cypher proof`** to see live hops and millisecond timings.
2. **1-click Graph X-Ray (car-free islands & #1 traffic-light bottlenecks):**
   [Open Graph X-Ray in browser](https://statickzz.github.io/repeats/?app=1&xray=1)
   - Runs live Cypher over `(:Block)-[:LINK {signal: true}]->(:Block)` to highlight the largest car-free running blocks and pinpoint the exact single traffic-light intersections splitting them (click any numbered pin to inspect).
3. **1-click Live Relate Cypher Console (query both graphs yourself):**
   [Open Live Cypher Console in browser](https://statickzz.github.io/repeats/?app=1&cypher=1)
   - Switch between **`City Topology Graph`** and **`Runner Memory Graph`** (`opfs://repeats-memory`), click any preset query or write your own read-only Cypher, and press `Ctrl+Enter`.
4. **Verify persistent OPFS runner memory across reloads:**
   - Send `Remember I prefer soft park trails and never route me through Parc de la mairie`, confirm the `Memory:` pills appear, then hard-reload the tab — the Relate OPFS store retains both pills and excludes `Parc de la mairie` from future routes.

---

## Path 2: 5-Minute Full-City Local Verification (Paris 209k + Bordeaux 94k + MCP)

Requires Python 3.10+ and `uv`. No API key required (add `GEMINI_API_KEY` optionally to enable live Google ADK + Gemini 3.5 Flash-Lite multi-turn coaching):

```bash
uv venv && uv pip install -e ".[agent,ui,test]"
.venv/bin/repeats ui --port 8766
```

Open `http://127.0.0.1:8766` and test:
- **Paris 10 km Long Run (Classic GPS vs. Relate):** Click `10 km long run from Jardin du Luxembourg with zero traffic lights` -> verify **0 traffic lights vs. 32 traffic lights** on a classic shortest path.
- **Graph X-Ray on full Paris (`209,512` junctions) & Bordeaux (`94,173` junctions):** Click **`Graph X-Ray`** at the top-right of the map -> inspect the #1 signal bottleneck in Paris (`35.8 km + 4.1 km -> 39.9 km`) and switch to **Bordeaux** (`17.0 km + 3.5 km -> 20.5 km`).
- **Auto City Routing (no hardcoded landmark tables):** While on Paris, send `4x4 min at 3:00/km in Bordaeux` (intentional typo) or `4x4 min along Quai des Chartrons` -> Damerau-Levenshtein + cross-store Relate `FULLTEXT INDEX` automatically switches to Bordeaux, computes `1,333 m` deterministically, and plots the riverfront stretch.
- **Live Cypher Console:** Click **`Cypher`** in the chat header to query `data/paris.rl`, `data/bordeaux.rl`, or `data/runner_memory.rl` directly (write/DDL queries are cleanly blocked with HTTP 400).
- **MCP Server (11 vetted tools):** `.venv/bin/repeats --store data/paris.rl serve`.

---

## Path 3: 10-Minute Automated Test & Google ADK Benchmark Verification

```bash
# 1. Python unit, graph-invariant, MCP, memory, and API tests (50+ tests)
.venv/bin/python -m pytest -q

# 2. Headless Chromium E2E test of Relate WASM + OPFS + Graph X-Ray + Live Cypher Console
python3 scripts/browser_e2e.py

# 3. 30-scenario live Google ADK + Relate coach evaluation (requires GEMINI_API_KEY in .env)
.venv/bin/python scripts/eval_coach.py
```

### Relate Capabilities Disclosed
- **Storage modes:** Embedded read-only single-file `.rl` stores (`data/paris.rl`, `data/bordeaux.rl` compacted via `relate clone`), writable local `.rl` runner memory (`data/runner_memory.rl`), and browser-side Relate WebAssembly + durable OPFS storage (`opfs://repeats-memory`).
- **Query & indexing features:** Point spatial indexes (`point.distance`), full-text indexes (`standard-folding` + fuzzy `~`), `SHORTEST 1` typed-relationship traversals (`[:RUN]`, `[:RUN|CROSS]`), quantified path patterns (`>= 3%` grade every hop), `CALL` subqueries, and `MERGE` memory writes.
- **Key performance invariant:** Filtering traversals by explicit relationship types (`[:RUN|CROSS]`) reduced the same long-route search from a **30 s timeout** to **< 200 ms**.
- **Third-party & AI tools:** Google ADK (`LlmAgent` function tools + `HallucinationsV1Evaluator`), Gemini 3.5 Flash-Lite / Flash, MCP stdio protocol, OpenStreetMap (ODbL), IGN RGE ALTI & Open-Meteo Copernicus DEM, Leaflet, Starlette, Playwright.
- **AI coding assistants:** Claude Code (Anthropic) and Google Antigravity were used throughout the project (feasibility study, most of the code, tests, and documentation) under the author's direction and review. See [Prior Work & AI Use](README.md#prior-work--ai-use) for the full disclosure, including prior work (none) and where to enter a Gemini key.
