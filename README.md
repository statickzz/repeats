<img src="web/logo.svg" width="64" height="64" alt="repeats logo">

# repeats

[![CI](https://github.com/statickzz/repeats/actions/workflows/ci.yml/badge.svg)](https://github.com/statickzz/repeats/actions/workflows/ci.yml)
[![Demo Video](https://img.shields.io/badge/Demo%20Video-1m58s%20YouTube-dc2626)](https://youtu.be/AwQp-2YVRgc)
[![Live Browser Demo](https://img.shields.io/badge/Live%20Demo-Relate%20in%20Browser-0f766e)](https://statickzz.github.io/repeats/)
[![Judges Guide](https://img.shields.io/badge/For%20Judges-1%20min%20Guide-1c1917)](JUDGES.md)

repeats tells a runner where to do today's session without stopping. It finds flat stretches for intervals, steady climbs for hill repeats, athletics tracks, and out-and-back long runs that avoid the traffic lights mapped in OpenStreetMap, using Relate graphs of Paris and Bordeaux (plus [any OpenStreetMap city](#build-another-city)) and a persistent runner memory. It works as a web app with watch-ready GPX export, an AI coach, and an MCP server for AI agents. The same graph also shows where a city's network of uninterrupted paths breaks, and which crossings would reconnect it (see [For cities](#for-cities)).

The graph is built from OpenStreetMap and holds, for every street and path, what matters to a runner:

- **Interruptions:** traffic lights, pedestrian crossings, road junctions, main roads, tram and rail crossings, and gates.
- **Elevation:** the altitude of every junction, from IGN RGE ALTI in France and Copernicus DEM elsewhere, which gives the slope of every segment.
- **Street type:** car-free path, quiet street, or road, with its surface (paved or soft) and its lighting, read from the `lit` tag or from the street lamps mapped along it.
- **Nearby:** drinking water, toilets, tram stops, and athletics tracks.

A [check against official data](#check-against-official-traffic-light-data) finds a traffic light in the Paris graph within 15 m of 1,748 of the 1,789 signalised intersections in the City of Paris inventory.

Built for the Relate by Neo4j Hackathon. [JUDGES.md](JUDGES.md) gives 1-, 5-, and 10-minute verification paths.

Try it in your browser with nothing to install. The browser demo runs Relate WebAssembly on three zones (Paris Buttes-Chaumont, Bordeaux Centre, and Bordeaux Mirail) with runner memory in OPFS, and the [local app](#1-web-app-and-gemini-coach-paris-and-bordeaux) covers both cities in full.

[Watch demo video (1m58s)](https://youtu.be/AwQp-2YVRgc) · [Launch the demo](https://statickzz.github.io/repeats/) · [Hill repeats in Paris](https://statickzz.github.io/repeats/?app=1&q=Hill+repeats+at+Parc+des+Buttes-Chaumont) · [Graph X-Ray](https://statickzz.github.io/repeats/?app=1&xray=1) · [What-If simulation](https://statickzz.github.io/repeats/?app=1&xray=1&sim=1) · [Cypher console](https://statickzz.github.io/repeats/?app=1&cypher=1)

![repeats web interface showing a flat, 100% car-free interval stretch near Champ de Mars and the Eiffel Tower in Paris with 20 avoided traffic lights and Relate runner memory](docs/screenshot.png)

## Why a graph

Route planners draw a route from A to B. A runner following a training plan asks where the session can be run without stopping, and the answer depends on how streets, crossings, traffic lights, slopes, and parks connect.

- **Intervals** need a flat, continuous stretch free of traffic lights and road crossings. For example, `4x4 min at 4:15/km` needs about 941 m, and on the Champ de Mars repeats finds a 953 m stretch with an elevation range of 1.3 m.
- **Hill repeats** need a steady climb of 150 to 400 m with nothing to stop for. A quantified path pattern keeps every hop at a grade of 3% or more, and in the Parc des Buttes-Chaumont it finds 289 m at 11.2%.
- **Long runs** should avoid traffic lights. From Jardin du Luxembourg, repeats finds a 5.2 km route, run out and back for 10.5 km, with no traffic light on it in OpenStreetMap, and the nearest light in the City of Paris inventory stands more than 25 m from each of its 28 road crossings. The shortest path to the same turnaround point crosses 8 mapped lights, at three intersections that the city also lists as signalised ([official check](#check-against-official-traffic-light-data)). In the local app, the warm-up from the runner's position to the start follows the shortest path and can cross lights.
- **Graph X-Ray and What-If simulation** show the connected areas of uninterrupted segments, grouped at build time into `(:Block)` nodes, and find the traffic lights between them with a live Cypher query over `(:Block)-[:LINK {signal: true}]-(:Block)`. Selecting 1 to 6 of these lights simulates a nonstop crossing at each one, such as a footbridge or an underpass. Inside an explicit Relate 1.6.0 transaction, the simulation clears the stop, links the two areas with temporary `[:RUN]` relationships, and measures the merged areas and the new nonstop `SHORTEST 1 [:RUN]` routes. It then rolls back and checks that 0 simulated relationships remain ([For cities](#for-cities)).
- **The Cypher console** runs read-only Cypher against the active city graph or the runner memory graph (`runner_memory.rl` locally, `opfs://repeats-memory` in the browser), with preset queries.
- **The proof panel** under each answer lists the graph hops behind it, the agent's tool calls, and every Cypher query with its time in milliseconds.
- **The coach** reads requests in English or French (fractionné, côtes, sortie longue) and tolerates typos in place names, and the local app switches between Paris and Bordeaux from the request alone. Without an API key, a rule-based parser handles these requests.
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
  A["(:Water / :Toilet / :Fitness / :TramStop / :Track)"] -->|"[:AT {m}]"| J2
```

## Quickstart

Prerequisites: Python 3.10+ and [uv](https://docs.astral.sh/uv/). Tested with Relate 1.6.0: the command below installs `relate-db` 1.6.0, and the browser demo ships the matching `@relate/relate-wasm` 1.6.0 build in `web/relate/`. The committed city graphs were built with Relate 1.6.0.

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

- The app opens on Paris (209,519 junctions, `data/paris.rl`) and switches to Bordeaux (94,175 junctions, `data/bordeaux.rl`) in one click. Areas outside the active city graph are greyed out.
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

The server exposes 12 tools: `find_place`, `find_interval_stretch`, `find_hills`, `plan_long_run`, `find_tracks`, `plan_session`, `export_gpx`, `get_runner_profile`, `remember_preference`, `avoid_place`, `save_workout`, `simulate_nonstop_crossing`.

Each tool wraps a fixed, bounded Cypher query and answers in a few kilobytes and under a second. Relate's built-in MCP server exposes generic `read_cypher` and `get_schema` tools. In our test, an open query through `read_cypher` returned 100,000 rows (1.6 MB of text) with no time limit, and Relate's `--safe` mode refuses such reads unless they carry a `LIMIT`.

The Google ADK coach (Gemini 3.5 Flash-Lite) also runs from the command line:

```bash
.venv/bin/repeats --store data/paris.rl coach "4x4 min at 4:15/km tonight near Champ de Mars, flat and lit" --gpx paris.gpx
```

### 4. Command line and tests

```bash
.venv/bin/repeats --store data/paris.rl session "parc des buttes-chaumont" --kind hills
.venv/bin/repeats --store data/bordeaux.rl session "parc du mirail" --kind hills
.venv/bin/repeats --store data/paris.rl long "jardin du luxembourg" --length 5000 --gpx long.gpx
.venv/bin/python -m pytest -q    # 55 tests; 3 CLI tests run when RELATE_BIN points to the relate binary
python3 scripts/browser_e2e.py   # headless Chromium test of Relate WebAssembly and OPFS (also runs in CI)
```

## How it uses Relate

- **Relate mode (single file):** single-file `.rl` stores compacted with `relate clone` let us commit full 303,000-junction city graphs straight into Git so judges run millisecond queries with no server or build step, while keeping read-only city files separate from writable runner memory:
  - Read-only city graphs committed to the repo: Paris ([data/paris.rl](data/paris.rl), 35 MB, 209,519 junctions, 3,775 km of uninterrupted segments) and Bordeaux ([data/bordeaux.rl](data/bordeaux.rl), 18 MB, 94,175 junctions).
  - A writable runner memory graph (`data/runner_memory.rl` locally, `opfs://repeats-memory` in the browser) holding `(:Runner)-[:PREFERS]->(:Preference)`, `[:AVOIDS]`, and `[:LOGGED]`.
- **Relate features used:** point indexes and `point.distance`, full-text indexes with accent folding and fuzzy matching, `SHORTEST 1` path search, quantified path patterns, `CALL` subqueries, explicit rolled-back transactions for What-If simulations (`autocommit = False` and `rollback()` in an isolated in-memory Relate store locally so the committed `.rl` stores stay read-only and bit-for-bit untouched; `db.begin()` and `db.rollback()` directly in Relate WebAssembly 1.6.0), `MERGE` writes for memory, the Python embedded client, `relate clone` compaction (150 MB down to 35 MB for Paris), and the WebAssembly build with OPFS storage.
- **Performance rule:** `SHORTEST 1` route searches follow precomputed relationship types (`[:RUN]`, `[:RUN|CROSS]`) and carry no per-hop condition. On the Paris graph with Relate 1.6.0, the route filter written as a per-hop `WHERE` on the junctions inside a quantified path pattern ran past a 40 s timeout for each of the three start and end pairs tested, while `SHORTEST 1` over `[:RUN|CROSS]` answered them in 4 to 20 ms. The slowdown is reported upstream with a minimal reproduction in [relatedb/relate#1741](https://github.com/relatedb/relate/issues/1741). The Relate team replied on the issue that it tracks the problem internally. The hill search keeps its per-hop grade condition because its pattern stops at 15 hops from nearby starts.

| Element | Meaning |
|---|---|
| `(:Junction {loc, ele, stop, signal})` | Street junction with altitude and stop/traffic-light flags |
| `[:SEG]` | Street segment with length, lighting, surface, and geometry |
| `[:RUN]` | Uninterrupted runnable segment (no mapped crossing, traffic light, road junction, main road, rail crossing, or gate) |
| `[:CROSS]` | Segment touching an interruption other than a traffic light (a crossing, road junction, or gate), open to long runs |
| `(:Block)`, `[:IN_BLOCK]`, `[:LINK]` | Connected uninterrupted `RUN` zones and links between adjacent zones |
| `(:Place)`, `[:IN_PLACE]`, `[:NEAR]` | Parks, woods, sports grounds, and quarters, plus proximity links |
| `(:Street {name})`, `[:ON_STREET]` | Street names with a full-text index, for requests such as `4x4 min along Quai des Chartrons` |
| `(:Water)`, `(:Toilet)`, `(:Fitness)`, `(:TramStop)`, `(:Track)` | Drinking water, toilets, fitness stations, tram stops, and athletics tracks, attached via `[:AT]` |
| `(:Runner)`, `(:Preference)`, `(:AvoidedSpot)`, `(:WorkoutLog)` | Persistent runner memory graph updated by the AI coach |

## For cities

Graph X-Ray also shows a city which traffic lights split its longest uninterrupted areas for walking and running. Each row below is one light and the two areas it separates. A footbridge, an underpass, or a car-free street at that crossing would join them into the length in the last column.

| City | Traffic light | Larger area | Smaller area | Joined |
|---|---|---|---|---|
| Paris | Rue de Crimée, at the end of the Bassin de la Villette | 35.8 km around Parc de la Villette and the Canal de l'Ourcq | 4.1 km along the Bassin de la Villette | 39.9 km |
| Paris | Rue de l'Amiral de Coligny, by the Louvre | 28.1 km along the Seine, from Parc de Bercy to the Tuileries | 2.8 km in the Louvre courtyards | 30.9 km |
| Paris | Quai de l'Archevêché, behind Notre-Dame | 28.1 km along the Seine | 2.2 km around Notre-Dame | 30.3 km |
| Bordeaux | Quai des Queyries, at Allée Serr | 17.0 km on both banks of the Garonne, linked by Pont de Pierre and Pont Jacques Chaban-Delmas | 3.5 km in Parc aux Angéliques | 20.5 km |
| Bordeaux | Quai Deschamps, at Rue de la Garonne | 13.9 km on the right bank, from Parc des Berges to Pont Simone-Veil | 1.5 km | 15.4 km |

These figures come from the OpenStreetMap data in the graph, and the official inventories of the City of Paris and Bordeaux Métropole list a traffic light within 25 m of each of these crossings ([official check](#check-against-official-traffic-light-data)). They show where one crossing matters most for people on foot, as a starting point for a city or a local association.

Graph X-Ray tests such a change live. Removing a traffic light alone would leave a plain crossing, which the graph still counts as a stop, so the What-If simulation models a crossing that runners pass without stopping. Select 1 to 6 lights in Graph X-Ray, or ask the coach or the `simulate_nonstop_crossing` MCP tool, and the simulation runs inside a Relate 1.6.0 transaction that it then rolls back. In Paris, nonstop crossings at Rue de Crimée and Allée du Zénith would merge three areas into a single 40.7 km uninterrupted network (+4.9 km) and open nonstop routes of 1,111 m and 1,044 m across them. Today's light-free detours between the same points are 223 m and 786 m longer, measured on the paths with the fewest segments that `SHORTEST 1` returns. The transaction takes 10 to 15 ms and leaves 0 simulated relationships in the graph.

## Build another city

`repeats.build` takes altitudes from IGN RGE ALTI inside France and from Open-Meteo (Copernicus DEM) elsewhere. Both are free and need no API key, so any city with OpenStreetMap coverage compiles into a portable `.rl` file:

```bash
uv pip install -e ".[build]"
curl -L -o Paris.osm.pbf https://download.bbbike.org/osm/bbbike/Paris/Paris.osm.pbf
RELATE_BIN=/path/to/relate .venv/bin/python -m repeats.build Paris.osm.pbf data/paris.rl cache/paris 48.815 2.245 48.902 2.418
.venv/bin/python -m repeats.slice data/paris.rl web/slice_paris.json 48.874 2.376 1700
```

To open a new city in the app, start it with `.venv/bin/repeats --store data/<city>.rl ui`. The app reads the map bounds, the centre, and starter requests from the graph itself.

## Audit (215 Bordeaux quarters and Paris spot checks)

| Question | Result |
|---|---|
| Bordeaux: 900 m uninterrupted stretch within 1 km | Found for 92% of quarters; flat and at least 80% car-free for 68%; median 21 ms |
| Bordeaux: 400 m uninterrupted stretch within 1 km | Found for 99.5% of quarters; flat and at least 80% car-free for 75% |
| Bordeaux: uninterrupted climb within 1.5 km | Found for 44% of quarters; 135 distinct climbs listed in 0.6 s |
| Paris: Champ de Mars, 4x4 min at 4:15/km | 953 m, flat (1.3 m range), 100% car-free, lit, at least 20 traffic lights within 250 m avoided |
| Paris: Parc des Buttes-Chaumont hill repeats | 289 m climb, +32.3 m, 11.2% grade, 0 crossings, water 14 m away |
| Paris: Jardin du Luxembourg 10 km long run | 0 traffic lights in OpenStreetMap and none in the City of Paris inventory within 25 m of its 28 road crossings, against 8 mapped lights at 3 officially signalised intersections on the classic shortest path |

The first version of the graph had a 45% false-positive rate when checked against OpenStreetMap, because footpaths met roads without a mapped crossing or passed through gates. A stricter `[:RUN]` definition removed those cases. In the feasibility study, the IGN altitudes of 90,537 Bordeaux junctions differed from Copernicus 30 m data by a median of 0.9 m, once a constant offset of 0.8 m was removed.

## Check against official traffic-light data

repeats takes its traffic lights from OpenStreetMap, and the app counts the lights on a route with the same data it uses to avoid them. [`scripts/check_official_signals.py`](scripts/check_official_signals.py) checks the graphs against two inventories kept by the cities themselves: the traffic-light inventory of the City of Paris (ODbL) and the signalised intersections of Bordeaux Métropole (Licence Ouverte). It plans the showcased routes, then an interval stretch and a long run from each point of a regular grid of about 90 starts per city, and looks for official signal equipment where each route crosses a road.

| Check | Paris | Bordeaux |
|---|---|---|
| Official signalised intersections with a traffic light in the graph | 1,748 of 1,789 (97.7%) within 15 m | 658 of 793 (83.0%) within 40 m of the intersection centre |
| Interval stretches that cross a road | 0 of 83 | 0 of 79 |
| Graph X-Ray bottlenecks with an official traffic light within 25 m | 6 of 6 | 6 of 6 |
| Long runs with official signal equipment within 10 m of a road crossing | 68 of 93 | 19 of 82 |
| Official traffic lights at long-run road crossings | 0.38 per km | 0.06 per km |
| Official traffic lights at the road crossings of the shortest paths to the same end points | 1.79 per km | 0.21 per km |

Both rates count the official lights within 10 m of the points where a route crosses a mapped road, so the long runs and the shortest paths are measured the same way. The shortest paths come from `SHORTEST 1` over every runnable segment (`[:SEG]`), which Relate measures in hops.

The first run of this check found two gaps in the graph build, and the committed graphs include the fix:

- `build.py` ignored lights written as `crossing=traffic_signals` without `highway=crossing`, or as multiple values. That affected 229 junctions inside Paris.
- OpenStreetMap often puts the light on the stop line and leaves the pedestrian crossing a few metres away without a signal tag. The first Luxembourg run crossed Rue de Vaugirard this way, 7 m from the city's pedestrian lights at Rue de Condé. The build now counts a crossing as signalised when a tagged light stands within 15 m on the same road. The City of Paris inventory has signal equipment within 15 m of 94% of the 1,202 Paris crossings this rule flags, close to the 97% measured for lights tagged directly.

After the fix, no official light stands within 25 m of the Luxembourg run's 28 road crossings, and Paris long runs meet 0.38 official lights per km instead of 0.52. Long runs still meet some lights, because the planner can only avoid the lights the map knows. In Paris, the remaining cases are crossings where OpenStreetMap has no light within 15 m or tags it on another road. In Bordeaux, 135 official intersections have no light in the graph within 40 m, 113 of them outside the city of Bordeaux itself, and most are absent from OpenStreetMap. The traffic-light counts shown in the app are lights mapped in OpenStreetMap.

To reproduce it (downloads about 90 MB of official data into `cache/official/` and takes a few minutes):

```bash
.venv/bin/python -I scripts/check_official_signals.py
```

## Coach evaluation (30 scenarios, Google ADK and Relate)

`eval/runner_benchmark.json` and `scripts/eval_coach.py` run the live coach through 30 single- and multi-turn runner scenarios in 7 categories: intervals and pace math, hill repeats, long runs without traffic lights, city routing with typos, memory and avoided places, multi-turn adjustments, and honest answers about tracks and areas outside coverage. Each scenario gets its own temporary Relate memory store and is checked twice, with deterministic graph checks and with Google ADK's `HallucinationsV1Evaluator` (`gemini-3.5-flash` as judge).

| Check | Result |
|---|---|
| Deterministic domain and graph checks | 30 of 30 scenarios pass, in all 7 categories |
| Google ADK `hallucinations_v1` groundedness | 1.00 on each of the 27 scored scenarios |

These results come from the last full run, on December 11. The coach and the judge are both language models, so single runs vary. The previous full run on the same graphs averaged 0.94, and the judge scored three answers below its 0.80 pass mark: an athletics track near Champ de Mars, intervals in Parc Bordelais asked while the app showed Paris, and a long run in Lyon, which is outside coverage. In two reruns of these three scenarios, the track and Parc Bordelais answers passed both times and the Lyon answer passed once.

To reproduce it (needs `GEMINI_API_KEY` or `GOOGLE_API_KEY` in `.env`):

```bash
.venv/bin/python scripts/eval_coach.py
```

## Prior work and AI use

- **Prior work:** none. The project started on November 23, 2026, inside the Contest Period, with a feasibility study on Bordeaux OpenStreetMap data. All project code, tests, and documentation were written after that date. The public Git history begins on December 10, 2026, because the code was developed in a local folder until its first commit and push on that day.
- **Third-party components:** `relate-db` (Relate by Neo4j), the `@relate/relate-wasm` 1.6.0 build vendored in `web/relate/` (Apache-2.0), `google-adk`, Starlette, Uvicorn, `osmium`, Leaflet 1.9.4, `pytest`, `httpx`, and Playwright (browser end-to-end test).
- **AI coding assistants (significant use):** Claude Code (Anthropic) and Google Antigravity were used throughout the project, for the feasibility study, most of the code, the tests, and the documentation, under the author's direction and review.
- **Logo:** designed with Google's Nano Banana 3 image model (`gemini-nano-banana-3`) from a description of the project, then redrawn as SVG (`web/logo.svg`) with Claude Code.
- **AI at runtime:** the coach runs on Google Gemini (`gemini-3.5-flash-lite`) through Google ADK, and the evaluation uses `gemini-3.5-flash` as judge. Judges enter their own key through the `GEMINI_API_KEY` environment variable (local app, command line, evaluation) or the key drawer of the browser demo. Keys are created at [aistudio.google.com/apikey](https://aistudio.google.com/apikey). Route search, Graph X-Ray, the Cypher console, and runner memory all work without a key.

## Data sources and license

- Code: [MIT License](LICENSE).
- Map data (`data/paris.rl`, `data/bordeaux.rl`, `web/slice*.json`): © OpenStreetMap contributors (ODbL).
- Altitudes: RGE ALTI®, © IGN (Licence Ouverte / Open Licence 2.0) in France; Copernicus DEM via Open-Meteo elsewhere.
- Official traffic-light inventories used by the [official check](#check-against-official-traffic-light-data), downloaded at run time: Ville de Paris (ODbL) and Bordeaux Métropole (Licence Ouverte).
- Full data attribution: [NOTICE](NOTICE).
