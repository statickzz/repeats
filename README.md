# repeats

[![CI](https://github.com/statickzz/repeats/actions/workflows/ci.yml/badge.svg)](https://github.com/statickzz/repeats/actions/workflows/ci.yml)
[![Live Browser Demo](https://img.shields.io/badge/Live%20Demo-Relate%20in%20Browser-0f766e)](https://statickzz.github.io/repeats/)
[![Judges Guide](https://img.shields.io/badge/For%20Judges-1%20min%20Guide-1c1917)](JUDGES.md)

repeats tells a runner where to do today's session without stopping. It finds flat stretches for intervals, steady climbs for hill repeats, athletics tracks, and long runs without traffic lights, using Relate graphs of Paris and Bordeaux and a persistent runner memory. It works as a web app, an AI coach, and an MCP server for AI agents. The same graph also shows where a city's network of uninterrupted paths breaks, and which crossings would reconnect it (see [For cities](#for-cities)).

Built for the Relate by Neo4j Hackathon. [JUDGES.md](JUDGES.md) gives 1-, 5-, and 10-minute verification paths.

Try it in your browser with nothing to install (Relate WebAssembly with OPFS storage):
[Launch the demo](https://statickzz.github.io/repeats/) · [Hill repeats in Paris](https://statickzz.github.io/repeats/?app=1&q=Hill+repeats+at+Parc+des+Buttes-Chaumont) · [Graph X-Ray](https://statickzz.github.io/repeats/?app=1&xray=1) · [Cypher console](https://statickzz.github.io/repeats/?app=1&cypher=1)

![repeats web interface showing a flat, 100% car-free interval stretch near Champ de Mars and the Eiffel Tower in Paris with 20 avoided traffic lights and Relate runner memory](docs/screenshot.png)

## Why a graph

Route planners draw a route from A to B. A runner following a training plan asks where the session can be run without stopping, and the answer depends on how streets, crossings, traffic lights, slopes, and parks connect.

- **Intervals** need a flat, continuous stretch with no traffic light and no road crossing. For example, `4x4 min at 4:15/km` needs about 941 m.
- **Hill repeats** need a steady climb of 150 to 400 m with nothing to stop for.
- **Long runs** should avoid traffic lights. From Jardin du Luxembourg, repeats finds a route with 0 traffic lights, where a classic shortest path crosses 32.
- **Graph X-Ray** groups uninterrupted segments into connected areas and finds the traffic lights between them, with one live Cypher query over `(:Block)-[:LINK {signal: true}]-(:Block)`. In Paris, the light on Rue de Crimée at the end of the Bassin de la Villette separates 4.1 km of canal paths from the 35.8 km network around Parc de la Villette ([For cities](#for-cities)).
- **The Cypher console** runs read-only Cypher against the active city graph or the runner memory graph (`runner_memory.rl` locally, `opfs://repeats-memory` in the browser), with preset queries.
- **The coach's memory** keeps preferences such as "I run at night on lit paths" or "I prefer soft park trails", excludes places the runner wants to avoid, and logs workouts across sessions in a writable Relate graph.

```mermaid
graph LR
  R["(:Runner)"] -->|"[:PREFERS]"| Pref["(:Preference {surface, lit})"]
  R -->|"[:AVOIDS]"| Av["(:AvoidedSpot)"]
  R -->|"[:LOGGED]"| WLog["(:WorkoutLog)"]
  P1["(:Place {name: 'Le Mirail'})"] -->|"[:NEAR {m: 576}]"| P2["(:Place {name: 'Parc de la mairie'})"]
  J1["(:Junction)"] -->|"[:IN_PLACE]"| P2
  J1 -->|"[:IN_BLOCK]"| B1["(:Block)"]
  B1 -->|"[:LINK {signal}]"| B2["(:Block)"]
  J1 -->|"[:RUN {len, lit, ground, tier}]"| J2["(:Junction)"]
  J2 -->|"[:CROSS]"| J3["(:Junction)"]
  A["(:Water / :Toilet / :TramStop / :Track)"] -->|"[:AT {m}]"| J2
```

## Quickstart

Prerequisites: Python 3.10+ and [uv](https://docs.astral.sh/uv/). Tested with Relate 1.6.0: the command below installs `relate-db` 1.6.0, and the browser demo ships the matching `@relate/relate-wasm` 1.6.0 build in `web/relate/`. The committed city graphs were built with an earlier release and open unchanged in 1.6.0.

```bash
uv venv && uv pip install -e ".[agent,ui,test]"
```

### 1. Web app and Gemini coach (Paris and Bordeaux)

```bash
# Optional: enables the Gemini 3.5 Flash-Lite coach (Google ADK)
export GEMINI_API_KEY="your-key"

.venv/bin/repeats ui --port 8766
# Open http://127.0.0.1:8766
```

- The app opens on Paris (209,512 junctions, `data/paris.rl`) and switches to Bordeaux (94,173 junctions, `data/bordeaux.rl`) in one click. Areas outside the active city graph are greyed out.
- A pool of warm Relate workers (`StoreWorker`) keeps each store open, so queries answer in milliseconds.
- Runner preferences, avoided places, and logged workouts persist in a writable Relate graph (`data/runner_memory.rl`).
- Without an API key, a local workout parser takes over. Sessions export as a full `.gpx` (warm-up, reps, cool-down) or as the segment alone, for Garmin, Coros, or Strava.

### 2. Browser demo without a server (Relate WebAssembly)

Open [statickzz.github.io/repeats](https://statickzz.github.io/repeats/), or serve it locally:

```bash
python3 -m http.server 8767 --bind 127.0.0.1 --directory web
```

Without the local server, the same interface runs Relate inside the browser tab on three zones (Paris Buttes-Chaumont, Bordeaux Centre, Bordeaux Mirail) and keeps runner memory in a Relate OPFS store (`opfs://repeats-memory`). With a Gemini API key pasted in the key drawer, Gemini calls the Relate WebAssembly tools directly from the page.

### 3. AI agents (MCP server and Google ADK)

```bash
.venv/bin/repeats --store data/paris.rl serve    # MCP server on stdio
```

Example MCP configuration for Claude Desktop, Cursor, or Claude Code:

```json
{
  "mcpServers": {
    "repeats": {
      "command": "/path/to/repo/.venv/bin/repeats",
      "args": ["--store", "/path/to/repo/data/paris.rl", "serve"]
    }
  }
}
```

The server exposes 11 tools: `find_place`, `find_interval_stretch`, `find_hills`, `plan_long_run`, `find_tracks`, `plan_session`, `export_gpx`, `get_runner_profile`, `remember_preference`, `avoid_place`, `save_workout`.

Each tool wraps a fixed, bounded Cypher query. In our test, an open query through Relate's built-in `read_cypher` MCP tool returned 100,000 rows (1.6 MB of text) with no time limit, while every repeats tool answers in a few kilobytes and under a second.

The Google ADK coach (Gemini 3.5 Flash-Lite) also runs from the command line:

```bash
.venv/bin/repeats --store data/paris.rl coach "4x4 min at 4:15/km tonight near Champ de Mars, flat and lit" --gpx paris.gpx
```

### 4. Command line and tests

```bash
.venv/bin/repeats --store data/paris.rl session "parc des buttes-chaumont" --kind hills
.venv/bin/repeats --store data/bordeaux.rl session "parc du mirail" --kind hills
.venv/bin/repeats --store data/paris.rl long "jardin du luxembourg" --length 5000 --gpx long.gpx
.venv/bin/python -m pytest -q    # 54 tests; 3 CLI tests run when RELATE_BIN points to the relate binary
python3 scripts/browser_e2e.py   # headless Chromium test of Relate WebAssembly and OPFS (also runs in CI)
```

## How it uses Relate

- **Two kinds of embedded stores:**
  - Read-only city graphs committed to the repo: Paris ([data/paris.rl](data/paris.rl), 35 MB, 209,512 junctions, 3,790 km of uninterrupted segments) and Bordeaux ([data/bordeaux.rl](data/bordeaux.rl), 18 MB, 94,173 junctions).
  - A writable runner memory graph (`data/runner_memory.rl` locally, `opfs://repeats-memory` in the browser) holding `(:Runner)-[:PREFERS]->(:Preference)`, `[:AVOIDS]`, and `[:LOGGED]`.
- **Relate features used:** point indexes and `point.distance`, full-text indexes with accent folding and fuzzy matching, `SHORTEST 1` path search, quantified path patterns, `CALL` subqueries, `MERGE` writes for memory, the Python embedded client, `relate clone` compaction (147 MB down to 35 MB for Paris), and the WebAssembly build with OPFS storage.
- **Performance rule:** route searches follow precomputed relationship types (`[:RUN]`, `[:RUN|CROSS]`) and keep per-hop conditions out of path patterns. On the Paris graph with Relate 1.6.0, the same filter written as a per-hop `WHERE` on the junctions inside a quantified path pattern ran past a 40 s timeout for each of the three start and end pairs tested, while `SHORTEST 1` over `[:RUN|CROSS]` answered them in 4 to 20 ms. The slowdown is reported upstream with a minimal reproduction in [relatedb/relate#1741](https://github.com/relatedb/relate/issues/1741).

| Element | Meaning |
|---|---|
| `(:Junction {loc, ele, stop, signal})` | Street junction with altitude and stop/traffic-light flags |
| `[:SEG]` | Street segment with length, lighting, surface, and geometry |
| `[:RUN]` | Uninterrupted runnable segment (no mapped crossing, traffic light, road junction, main road, rail crossing, or gate) |
| `[:CROSS]` | Segment touching a crossing without traffic lights |
| `(:Block)`, `[:IN_BLOCK]`, `[:LINK]` | Connected uninterrupted `RUN` zones and links between adjacent zones |
| `(:Place)`, `[:IN_PLACE]`, `[:NEAR]` | Parks, woods, sports grounds, and quarters, plus proximity links |
| `(:Water)`, `(:Toilet)`, `(:TramStop)`, `(:Track)` | Runner amenities and athletics tracks attached via `[:AT]` |
| `(:Runner)`, `(:Preference)`, `(:AvoidedSpot)`, `(:WorkoutLog)` | Persistent runner memory graph updated by the AI coach |

## For cities

Graph X-Ray also shows a city which traffic lights split its longest uninterrupted areas for walking and running. Each row below is one light and the two areas it separates. A footbridge, an underpass, or pedestrian priority at that crossing would join them into the length in the last column.

| City | Traffic light | Larger area | Smaller area | Joined |
|---|---|---|---|---|
| Paris | Rue de Crimée, at the end of the Bassin de la Villette | 35.8 km around Parc de la Villette and the Canal de l'Ourcq | 4.1 km along the Bassin de la Villette | 39.9 km |
| Paris | Rue de l'Amiral de Coligny, by the Louvre | 28.1 km along the Seine, from Parc de Bercy to the Tuileries | 2.8 km in the Louvre courtyards | 30.9 km |
| Paris | Quai de l'Archevêché, behind Notre-Dame | 28.1 km along the Seine | 2.2 km around Notre-Dame | 30.3 km |
| Bordeaux | Quai des Queyries, at Allée Serr | 17.0 km on both banks of the Garonne, linked by Pont de Pierre and Pont Jacques Chaban-Delmas | 3.5 km in Parc aux Angéliques | 20.5 km |
| Bordeaux | Quai Deschamps, at Rue de la Garonne | 13.9 km on the right bank, from Parc des Berges to Pont Simone-Veil | 1.5 km | 15.4 km |

These figures come from the OpenStreetMap data in the graph. They show where one crossing matters most for people on foot, as a starting point for a city or a local association.

## Build another city

`repeats.build` takes altitudes from IGN RGE ALTI inside France and from Open-Meteo (Copernicus DEM) elsewhere. Both are free and need no API key, so any city with OpenStreetMap coverage compiles into a portable `.rl` file:

```bash
uv pip install -e ".[build]"
curl -L -o Paris.osm.pbf https://download.bbbike.org/osm/bbbike/Paris/Paris.osm.pbf
RELATE_BIN=/path/to/relate .venv/bin/python -m repeats.build Paris.osm.pbf data/paris.rl cache/paris 48.815 2.245 48.902 2.418
.venv/bin/python -m repeats.slice data/paris.rl web/slice_paris.json 48.874 2.376 1700
```

## Audit (215 Bordeaux quarters and Paris spot checks)

| Question | Result |
|---|---|
| Bordeaux: 900 m uninterrupted stretch within 1 km | Found for 92% of quarters; flat and at least 80% car-free for 68%; median 21 ms |
| Bordeaux: 400 m uninterrupted stretch within 1 km | Found for 99.5% of quarters; flat and at least 80% car-free for 75% |
| Bordeaux: uninterrupted climb within 1.5 km | Found for 44% of quarters; 135 distinct climbs listed in 0.6 s |
| Paris: Champ de Mars, 4x4 min at 4:15/km | 953 m, flat (1.3 m range), 100% car-free, lit, 20 traffic lights avoided |
| Paris: Parc des Buttes-Chaumont hill repeats | 289 m climb, +32.3 m, 11.2% grade, 0 crossings, water 14 m away |
| Paris: Jardin du Luxembourg 10 km long run | 0 traffic lights, against 32 on a classic shortest path |

The first version of the graph had a 45% false-positive rate when checked against OpenStreetMap, because footpaths met roads without a mapped crossing or passed through gates. A stricter `[:RUN]` definition removed those cases. Altitudes were cross-checked against Copernicus 30 m data, with a median absolute difference of 0.9 m.

## Coach evaluation (30 scenarios, Google ADK and Relate)

`eval/runner_benchmark.json` and `scripts/eval_coach.py` run the live coach through 30 single- and multi-turn runner scenarios in 7 categories: intervals and pace math, hill repeats, long runs without traffic lights, city routing with typos, memory and avoided places, multi-turn adjustments, and honest answers about tracks and areas outside coverage. Each scenario gets its own temporary Relate memory store and is checked twice, with deterministic graph checks and with Google ADK's `HallucinationsV1Evaluator` (`gemini-3.5-flash` as judge).

| Check | Result |
|---|---|
| Deterministic domain and graph checks | 30 of 30 scenarios pass, in all 7 categories |
| Google ADK `hallucinations_v1` groundedness | 0.94 average; 25 of 27 scored scenarios at 1.00, with no invented distances or routes outside coverage |

To reproduce it (needs `GEMINI_API_KEY` or `GOOGLE_API_KEY` in `.env`):

```bash
.venv/bin/python scripts/eval_coach.py
```

## Prior work and AI use

- **Prior work:** none. The project started on November 23, 2026, inside the Contest Period, with a feasibility study on Bordeaux OpenStreetMap data. All project code, tests, and documentation were written after that date. The public Git history begins on December 10, 2026, because the code was developed in a local folder until its first commit and push on that day.
- **Third-party components:** `relate-db` (Relate by Neo4j), the `@relate/relate-wasm` 1.6.0 build vendored in `web/relate/` (Apache-2.0), `google-adk`, Starlette, Uvicorn, `osmium`, Leaflet 1.9.4, `pytest`, `httpx`, and Playwright (browser end-to-end test).
- **AI coding assistants (significant use):** Claude Code (Anthropic) and Google Antigravity were used throughout the project, for the feasibility study, most of the code, the tests, and the documentation, under the author's direction and review.
- **AI at runtime:** the coach runs on Google Gemini (`gemini-3.5-flash-lite`) through Google ADK, and the evaluation uses `gemini-3.5-flash` as judge. Judges enter their own key through the `GEMINI_API_KEY` environment variable (local app, command line, evaluation) or the key drawer of the browser demo. Keys are created at [aistudio.google.com/apikey](https://aistudio.google.com/apikey). Route search, Graph X-Ray, the Cypher console, and runner memory all work without a key.

## Data sources and license

- Code: [MIT License](LICENSE).
- Map data (`data/paris.rl`, `data/bordeaux.rl`, `web/slice*.json`): © OpenStreetMap contributors (ODbL).
- Altitudes: RGE ALTI®, © IGN (Licence Ouverte / Open Licence 2.0) in France; Copernicus DEM via Open-Meteo elsewhere.
- Full data attribution: [NOTICE](NOTICE).
