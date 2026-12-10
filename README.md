# repeats

[![CI](https://github.com/statickzz/repeats/actions/workflows/ci.yml/badge.svg)](https://github.com/statickzz/repeats/actions/workflows/ci.yml)
[![Live Browser Demo](https://img.shields.io/badge/Live%20Demo-Relate%20in%20Browser-0f766e)](https://statickzz.github.io/repeats/)
[![Judges Guide](https://img.shields.io/badge/For%20Judges-1%20min%20Guide-1c1917)](JUDGES.md)

Where to run today's workout: local Relate city graphs plus persistent runner memory for intervals, hill repeats, athletics tracks, traffic-light-free long runs, and urban bottleneck analysis — for runners and AI agents.

> Built for the **Relate by Neo4j Hackathon** (*Theme: "Context, Connected"*). See **[JUDGES.md](JUDGES.md)** for the 1-, 5-, and 10-minute verification paths.
> **Try it now with zero install (Relate WebAssembly + OPFS in your browser tab):**
> [Launch Demo](https://statickzz.github.io/repeats/) · [1-Click Paris Hills](https://statickzz.github.io/repeats/?app=1&q=Hill+repeats+at+Parc+des+Buttes-Chaumont) · [1-Click Graph X-Ray](https://statickzz.github.io/repeats/?app=1&xray=1) · [1-Click Live Cypher Console](https://statickzz.github.io/repeats/?app=1&cypher=1)

![repeats web interface showing a flat, 100% car-free interval stretch near Champ de Mars and the Eiffel Tower in Paris with 20 avoided traffic lights and Relate runner memory](docs/screenshot.png)

## Why a Graph? ("Context, Connected")

Route planners (Strava, Garmin) draw a route from A to B without understanding the structure of your workout. A runner following a training plan asks a different question: ***where* can I run this session without stopping?**

- **Intervals** (e.g. `4x4 min @ 4:15/km` -> `~941 m`) need a flat, continuous stretch with zero traffic lights and zero road crossings.
- **Hill repeats** need a steady climb of 150 to 400 m with nothing to stop for.
- **Long runs** should avoid traffic lights (e.g. from Jardin du Luxembourg: **0 traffic lights** vs **32 traffic lights** on a classic shortest path).
- **Graph X-Ray (Car-Free Islands & Signal Bottlenecks):** One-click map overlay running live Cypher over `(:Block)-[:LINK {signal: true}]-(:Block)` to surface the largest uninterrupted running islands and pinpoint the exact single traffic lights splitting mega-corridors (e.g., **1 signal splits 35.8 km + 4.1 km in Paris**, and **1 signal splits 17.0 km + 3.5 km in Bordeaux**).
- **Live Read-Only Cypher Console (`Cypher` button):** Inspect and run live Cypher directly against the active city topology graph or the persistent runner memory graph (`runner_memory.rl` locally; `opfs://repeats-memory` in browser WASM), with 1-click presets and strict read-only validation.
- **Persistent coach memory** remembers preferences (*"I run at night on lit paths"*, *"I prefer soft park trails"*), actively filters avoided spots, and logs workouts across sessions in a writable local Relate graph.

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

Prerequisites: Python 3.10+ and [uv](https://docs.astral.sh/uv/). Built and tested with **Relate 1.2.0** (`relate-db` 1.2.0, installed automatically by the command below; `pyproject.toml` accepts 1.2.0 or newer). The browser demo ships its own Relate WebAssembly build in `web/relate/`.

```bash
uv venv && uv pip install -e ".[agent,ui,test]"
```

### 1. Interactive Web App + Gemini ADK Coach (Paris & Bordeaux)

```bash
# Optional: enable Gemini 3.5 Flash-Lite (Google ADK) for multi-turn coaching
export GEMINI_API_KEY="your-key"

.venv/bin/repeats ui --port 8766
# Open http://127.0.0.1:8766
```

- Opens on **Paris** (`209,512` junctions, `data/paris.rl`) with instant 1-click switching to **Bordeaux** (`94,173` junctions, `data/bordeaux.rl`) and a greyed-out coverage boundary outside the active city graph.
- Uses a warm thread-bound Relate worker pool (`StoreWorker`) so queries run in milliseconds without cold-open overhead.
- Persists runner preferences, avoided places, and logged workouts in a writable Relate graph (`data/runner_memory.rl`).
- Works out of the box **even without an API key** (stateful local workout parser fallback) and exports both **Full session `.gpx`** (warm-up + reps + cool-down) and **Segment `.gpx`** for Garmin/Coros/Strava.

### 2. Zero-Server Browser Demo (Relate WebAssembly + In-Browser Gemini)

Open **[statickzz.github.io/repeats](https://statickzz.github.io/repeats/)** or serve locally:

```bash
python3 -m http.server 8767 --bind 127.0.0.1 --directory web
```

When opened without the local server, the exact same web interface boots **Relate directly inside the browser tab** across **3 ready-to-run zones** (*Paris Buttes-Chaumont*, *Bordeaux Centre*, *Bordeaux Mirail*) and persists runner memory in a dedicated **Relate OPFS store** (`opfs://repeats-memory`). Paste a Gemini API key in the key drawer to run **live Gemini function-calling directly against Relate WebAssembly** in your browser, with zero backend.

### 3. AI Agent Integration (MCP Server + Google ADK)

```bash
.venv/bin/repeats --store data/paris.rl serve    # MCP server on stdio
```

Example MCP config for **Claude Desktop / Cursor / Claude Code**:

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

**11 vetted MCP tools:** `find_place`, `find_interval_stretch`, `find_hills`, `plan_long_run`, `find_tracks`, `plan_session`, `export_gpx`, `get_runner_profile`, `remember_preference`, `avoid_place`, `save_workout`.

Why vetted tools instead of raw Cypher? In our benchmark against Relate's built-in `read_cypher` MCP tool, an open query returned **100,000 rows (1.6 MB of text)** uncapped with no time bound. Wrapping vetted Cypher keeps every tool response under a few kilobytes and well under a second.

You can also query the **Google ADK + Gemini 3.5 Flash-Lite** coach from the CLI:

```bash
.venv/bin/repeats --store data/paris.rl coach "4x4 min at 4:15/km tonight near Champ de Mars, flat and lit" --gpx paris.gpx
```

### 4. Direct CLI & Test Suite

```bash
.venv/bin/repeats --store data/paris.rl session "parc des buttes-chaumont" --kind hills
.venv/bin/repeats --store data/bordeaux.rl session "parc du mirail" --kind hills
.venv/bin/repeats --store data/paris.rl long "jardin du luxembourg" --length 5000 --gpx long.gpx
.venv/bin/python -m pytest -q    # 54 tests (51 run out of the box; 3 CLI tests activate when RELATE_BIN is set)
python3 scripts/browser_e2e.py   # Headless Chromium E2E test of Relate WASM + OPFS (also run in CI)
```

## How It Uses Relate

- **Dual embedded Relate stores:**
  - **Read-only city topology graphs** committed directly to the repo: **Paris** ([data/paris.rl](data/paris.rl), 35 MB, 209,512 junctions, 3,790 km uninterrupted) and **Bordeaux** ([data/bordeaux.rl](data/bordeaux.rl), 18 MB, 94,173 junctions).
  - **Writable runner memory graph** (`data/runner_memory.rl` locally; dedicated `opfs://repeats-memory` Relate store in browser mode) persisting `(:Runner)-[:PREFERS]->(:Preference)`, `[:AVOIDS]`, and `[:LOGGED]`.
- **Relate features used:** point indexes & `point.distance`, full-text indexes with accent folding & fuzzy matching + lexical reranking, `SHORTEST 1` path search, quantified path patterns, `CALL` subqueries, `MERGE` graph memory writes, Python embedded client, `relate clone` compaction (147 MB -> 35 MB for Paris), and the WebAssembly browser build with OPFS durable storage.
- **Key performance invariant measured:** filter paths with **relationship types** (`[:RUN]`, `[:RUN|CROSS]`), never with a per-hop predicate. The same long-route search timed out after **30 s** with a per-hop condition and runs in **< 200 ms** over `[:RUN|CROSS]`.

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

## Build Any City on Earth

`repeats.build` automatically uses **IGN RGE ALTI** inside France and **Open-Meteo (Copernicus DEM)** worldwide (free, no API key), so you can compile any city on Earth into a portable `.rl` file in one command:

```bash
uv pip install -e ".[build]"
curl -L -o Paris.osm.pbf https://download.bbbike.org/osm/bbbike/Paris/Paris.osm.pbf
RELATE_BIN=/path/to/relate .venv/bin/python -m repeats.build Paris.osm.pbf data/paris.rl cache/paris 48.815 2.245 48.902 2.418
.venv/bin/python -m repeats.slice data/paris.rl web/slice_paris.json 48.874 2.376 1700
```

## Empirical Audit (215 Bordeaux Quarters + Paris Spot Checks)

| Question | Result |
|---|---|
| Bordeaux: 900 m uninterrupted stretch within 1 km | Found for **92%** of quarters; flat & >=80% car-free for **68%**; median **21 ms** |
| Bordeaux: 400 m uninterrupted stretch within 1 km | Found for **99.5%** of quarters; flat & >=80% car-free for **75%** |
| Bordeaux: uninterrupted climb within 1.5 km | Found for **44%** of quarters; 135 distinct climbs catalogued in **0.6 s** |
| Paris: Champ de Mars 4x4 min @ 4:15/km | **953 m** flat (1.3 m range), **100% car-free**, lit, **20 traffic lights avoided** |
| Paris: Parc des Buttes-Chaumont hill repeats | **289 m** climb, **+32.3 m**, **11.2% grade**, 0 crossings, water **14 m** away (**42 ms**) |
| Paris: Jardin du Luxembourg 10 km long run | **0 traffic lights** vs **32 traffic lights** on classic shortest path |

During auditing against OSM data, v1 had a 45% false-positive rate where footpaths met roads without mapped crossings or passed gates. Tightening the `[:RUN]` definition eliminated those cases; altitudes were cross-checked against Copernicus 30 m (0.9 m median absolute difference).

## 30-Scenario Coach Evaluation Benchmark (Google ADK + Relate)

To verify end-to-end reliability beyond unit tests, `eval/runner_benchmark.json` and `scripts/eval_coach.py` evaluate the live Google ADK + Relate coach across **30 realistic single- and multi-turn runner scenarios** spanning 7 categories (intervals & pace math, hill repeats, traffic-light-free long runs, typo-tolerant city routing, persistent Relate memory & avoided spots, multi-turn adjustments, and tracks / out-of-coverage honesty). Each scenario runs against an isolated temporary Relate `.rl` memory store and is checked with deterministic graph invariants plus Google ADK's official `HallucinationsV1Evaluator` (`gemini-3.5-flash` judge):

| Dimension | Measured Result |
|---|---|
| Deterministic domain & graph invariants (`30/30` scenarios) | **30 / 30 (100%)** across all 7 categories |
| Google ADK `hallucinations_v1` groundedness (after grounding pass) | **0.94+ avg** (25 / 27 scored scenarios at **1.00**, zero invented distances or fake out-of-coverage routes) |

Reproduce locally (requires `GEMINI_API_KEY` or `GOOGLE_API_KEY` in `.env`):

```bash
.venv/bin/python scripts/eval_coach.py
```

## Prior Work & AI Use

- **Prior work:** none. The project started on November 23, 2026, inside the Contest Period, with a feasibility spike on Bordeaux OpenStreetMap data. All project code, tests, and documentation were written after that date.
- **Third-party components:** `relate-db` (Relate by Neo4j) and the Relate WebAssembly build vendored in `web/relate/`, `google-adk`, Starlette, Uvicorn, `osmium`, Leaflet 1.9.4, `pytest`, `httpx`, and Playwright (browser end-to-end test).
- **AI coding assistants (significant use):** **Claude Code** (Anthropic) and **Google Antigravity** were used throughout the project, for the feasibility study, most of the code, the tests, and the documentation, under the author's direction and review.
- **AI at runtime:** the coach runs on **Google Gemini** (`gemini-3.5-flash-lite`) through Google ADK, and the evaluation benchmark uses `gemini-3.5-flash` as judge. Judges enter their own key through the `GEMINI_API_KEY` environment variable (local app, CLI, benchmark) or the key drawer of the browser demo. Keys are created at [aistudio.google.com/apikey](https://aistudio.google.com/apikey). Route search, Graph X-Ray, the Cypher console, and runner memory all work without a key.

## Data Sources & License

- Code: [MIT License](LICENSE).
- Map data (`data/paris.rl`, `data/bordeaux.rl`, `web/slice*.json`): © OpenStreetMap contributors (ODbL).
- Altitudes: RGE ALTI®, © IGN (Licence Ouverte / Open Licence 2.0) in France; Copernicus DEM via Open-Meteo worldwide.
- Full data attribution: [NOTICE](NOTICE).
