# repeats

[![CI](https://github.com/statickzz/repeats/actions/workflows/ci.yml/badge.svg)](https://github.com/statickzz/repeats/actions/workflows/ci.yml)
[![Live Browser Demo](https://img.shields.io/badge/Live%20Demo-Relate%20in%20Browser-ea580c)](https://statickzz.github.io/repeats/)

Where to run today's workout: a local graph of the city that finds the right place for intervals, hill repeats, and traffic-light-free long runs — for runners and AI agents.

> Built for the **Relate by Neo4j Hackathon** (*Theme: "Context, Connected"*).
> **Try it now with zero install:** [statickzz.github.io/repeats](https://statickzz.github.io/repeats/) (runs Relate directly inside your browser tab).

![repeats web interface showing a 974 m car-free flat interval stretch along the Quai des Chartrons in Bordeaux](docs/screenshot.png)

## Why a Graph? ("Context, Connected")

Route planners (Strava, Garmin) draw a route from A to B without understanding the structure of your workout. A runner following a training plan asks a different question: ***where* can I run this session without stopping?**

- **Intervals** (e.g. `4×4 min @ 4:15/km` → `~940 m`) need a flat, continuous stretch with zero traffic lights and zero road crossings.
- **Hill repeats** need a steady climb of 150 to 400 m with nothing to stop for.
- **A long run** is better with zero traffic lights.

These are questions about how street segments connect, so the answer is a path in a graph. Runners also name places loosely (`"parc du mirail"` is actually `"Parc de la mairie"` next to the `"Le Mirail"` quarter), and the graph resolves that through `[:NEAR]` and `[:IN_PLACE]` relationships — with zero GPS traces and zero cloud servers.

```mermaid
graph LR
  P1["(:Place {name: 'Le Mirail'})"] -->|"[:NEAR {m: 576}]"| P2["(:Place {name: 'Parc de la mairie'})"]
  J1["(:Junction)"] -->|"[:IN_PLACE]"| P2
  J1 -->|"[:IN_BLOCK]"| B["(:Block {m: 3200})"]
  J1 -->|"[:RUN {len, lit, ground, tier}]"| J2["(:Junction)"]
  J2 -->|"[:CROSS]"| J3["(:Junction)"]
  W["(:Water / :TramStop / :Toilet)"] -->|"[:AT {m}]"| J2
```

```
$ repeats session "parc du mirail" --kind hills
"parc du mirail" matched Le Mirail (quarter)
Le Mirail is 576 m from Parc de la mairie (NEAR)
3 climb(s) inside Parc de la mairie (IN_PLACE), every hop rising at least 3% (RUN)
955 m approach, 3 crossings (SEG)
drinking water 110 m from the route
```

## Quickstart

Prerequisites: Python 3.10+ and [uv](https://docs.astral.sh/uv/).

```bash
uv venv && uv pip install -e ".[agent,ui,test]"
```

### 1. Interactive Web App + AI Coach (Full Bordeaux Graph)

```bash
# Optional: enable Gemini (Google ADK) for natural-language coaching
export GEMINI_API_KEY="your-key"

.venv/bin/repeats ui --port 8766
# Open http://127.0.0.1:8766
```

- Works out of the box **even without an API key** (automatic local workout parser fallback).
- Displays the workout block, dashed approach route, elevation profile, nearby water/tram markers, connected graph hops, live Cypher queries & timings, and 1-click **`.gpx` export** for Garmin/Coros/Strava.

### 2. Zero-Server Browser Demo (Relate in WebAssembly)

```bash
python3 -m http.server 8767 --bind 127.0.0.1 --directory web
# Open http://127.0.0.1:8767
```

When opened without the local Python server (or via GitHub Pages), the exact same web interface automatically runs **Relate directly inside the browser tab** with two pre-built Bordeaux zones (*Bordeaux Centre & Quais* and *Parc du Mirail / Lormont*).

### 3. AI Agent Integration (MCP Server + Google ADK)

```bash
.venv/bin/repeats serve          # MCP server on stdio
```

Example MCP config for **Claude Desktop / Cursor / Claude Code**:

```json
{
  "mcpServers": {
    "repeats": {
      "command": "/path/to/repo/.venv/bin/repeats",
      "args": ["--store", "/path/to/repo/data/bordeaux.rl", "serve"]
    }
  }
}
```

**6 vetted MCP tools:** `find_place`, `find_interval_stretch`, `find_hills`, `plan_long_run`, `plan_session`, `export_gpx`.

Why vetted tools instead of raw Cypher? In our benchmark against Relate's built-in `read_cypher` MCP tool, an open query returned **100,000 rows (1.6 MB of text)** uncapped with no time bound. Wrapping vetted Cypher keeps every tool response under a few kilobytes and under 100 ms.

You can also query the **Google ADK + Gemini** coach directly from the CLI:

```bash
.venv/bin/repeats coach "4x4 min at 4:15/km tonight near the Bordeaux riverfront, flat and lit" --gpx quais.gpx
```

### 4. Direct CLI & Tests

```bash
.venv/bin/repeats session "parc du mirail" --kind hills
.venv/bin/repeats stretch "quinconces" --length 900 --lit --gpx stretch.gpx
.venv/bin/repeats long "quinconces" --length 5000
.venv/bin/python -m pytest -q    # 30 tests (end-to-end + Relate engine assumptions)
```

## How It Uses Relate

- **Mode:** Portable single-file city graphs committed directly to the repo — **Paris** ([data/paris.rl](data/paris.rl), 35 MB, 209,512 junctions) and **Bordeaux** ([data/bordeaux.rl](data/bordeaux.rl), 18 MB, 94,173 junctions). No external database server required.
- **Any city on Earth:** `repeats.build` automatically uses **IGN RGE ALTI** inside France and **Open-Meteo (Copernicus DEM)** worldwide, so you can build a portable `.rl` graph for London, New York, San Francisco, or Tokyo in one command.
- **Relate features used:** point indexes & `point.distance`, full-text indexes with accent folding & fuzzy matching, `SHORTEST 1` path search, quantified path patterns, `CALL` subqueries, Python embedded client, `relate clone` compaction (91 MB → 18 MB), and the WebAssembly browser build.
- **Key performance invariant measured:** filter paths with **relationship types** (`[:RUN]`, `[:RUN|CROSS]`), never with a per-hop predicate. The same long-route search timed out after **30 s** with a per-hop condition and runs in **< 200 ms** over `[:RUN|CROSS]`.

| Element | Meaning |
|---|---|
| `(:Junction {loc, ele, stop, signal})` | Street junction with IGN altitude and stop/traffic-light flags |
| `[:SEG]` | Street segment with length, lighting, surface, and geometry |
| `[:RUN]` | Uninterrupted runnable segment (no mapped crossing, traffic light, road junction, main road, rail crossing, or gate) |
| `[:CROSS]` | Segment touching a crossing without traffic lights |
| `(:Block)`, `[:IN_BLOCK]`, `[:LINK]` | Connected uninterrupted `RUN` zones and links between them |
| `(:Place)`, `[:IN_PLACE]`, `[:NEAR]` | Parks, woods, and quarters, plus proximity links between quarters and parks |
| `(:Water)`, `(:Toilet)`, `(:TramStop)` | Runner amenities attached to nearest junctions via `[:AT]` |

## Empirical Audit & Measurements (215 Bordeaux Quarters)

| Question | Result |
|---|---|
| 900 m uninterrupted stretch within 1 km | Found for **92 %** of quarters; flat & ≥80 % car-free for **68 %**; median **21 ms** |
| 400 m uninterrupted stretch within 1 km | Found for **99.5 %** of quarters; flat & ≥80 % car-free for **75 %** |
| Uninterrupted climb within 1.5 km | Found for **44 %** of quarters; 135 distinct climbs catalogued in **0.6 s** |
| Traffic-light-free long route | Found for **27 / 30** quarters; 3.6 interruptions/km vs 4.5 for shortest path |
| Whole interval session (approach + water + tram) | **26 / 30**, median **28 ms** |

During auditing against OSM data, v1 had a 45 % false-positive rate where footpaths met roads without mapped crossings or passed gates. Tightening the `[:RUN]` definition eliminated those cases; altitudes were cross-checked against Copernicus 30 m (0.9 m median absolute difference).

## Build Any City on Earth

```bash
uv pip install -e ".[build]"
# Example: Paris (IGN elevation inside France; Open-Meteo Copernicus DEM automatically used worldwide)
curl -L -o Paris.osm.pbf https://download.bbbike.org/osm/bbbike/Paris/Paris.osm.pbf
RELATE_BIN=/path/to/relate .venv/bin/python -m repeats.build Paris.osm.pbf data/paris.rl cache/paris 48.815 2.245 48.902 2.418
.venv/bin/python -m repeats.slice data/paris.rl web/slice_paris.json 48.874 2.376 1700
```

## Data Sources & License

- Code: [MIT License](LICENSE).
- Map data (`data/bordeaux.rl`, `web/slice*.json`): © OpenStreetMap contributors (ODbL).
- Altitudes: RGE ALTI®, © IGN (Licence Ouverte / Open Licence 2.0).
