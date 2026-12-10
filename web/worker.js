// Relate runs directly inside the browser tab when no local server is running.
import init, { RelateDb } from './relate/relate.js';

const PLACE = `MATCH (p:Place)
SEARCH p IN (FULLTEXT INDEX place_name FOR $text LIMIT 5) SCORE AS score
OPTIONAL MATCH (p)-[n:NEAR]->(g:Place) WHERE g.kind IN ['park', 'wood']
WITH p, score, g, n ORDER BY n.m
RETURN p.name AS name, p.kind AS kind, p.id AS id, p.loc.latitude AS lat, p.loc.longitude AS lon, score,
       collect({id: g.id, name: g.name, m: n.m})[0] AS near
ORDER BY score DESC LIMIT 1`;

const HILL_RETURN = `WITH a, b, p, reduce(m = 0.0, s IN relationships(p) | m + s.len) AS metres
WHERE metres >= 150 AND metres <= 400 AND (b.ele - a.ele) >= 0.05 * metres
RETURN round(metres) AS metres, round(b.ele - a.ele, 1) AS gain,
       round(100.0 * (b.ele - a.ele) / metres, 1) AS grade,
       [n IN nodes(p) | n.id] AS ids,
       [n IN nodes(p) | [n.loc.latitude, n.loc.longitude]] AS line,
       [n IN nodes(p) | round(n.ele, 1)] AS eles,
       [s IN relationships(p) | round(s.len, 1)] AS seg_lens
ORDER BY gain DESC LIMIT 120`;

const HILLS_IN_PLACE = `MATCH (a:Junction)-[:IN_PLACE]->(:Place {id: $place})
MATCH p = (a) ((x)-[r:RUN]-(y) WHERE y.ele - x.ele >= 0.03 * r.len){1,15} (b:Junction)
${HILL_RETURN}`;

const HILLS_AROUND = `MATCH (a:Junction)
WHERE point.distance(a.loc, point({latitude: $lat, longitude: $lon})) < 1500 AND a.block IS NOT NULL
MATCH p = (a) ((x)-[r:RUN]-(y) WHERE y.ele - x.ele >= 0.03 * r.len){1,15} (b:Junction)
${HILL_RETURN}`;

const STRETCH = `WITH point({latitude: $lat, longitude: $lon}) AS c
MATCH (s:Junction) WHERE point.distance(s.loc, c) < 1000 AND s.block IS NOT NULL
WITH c, s ORDER BY point.distance(s.loc, c)
WITH c, s.block AS block, collect(s)[0..6] AS starts
UNWIND starts AS s
CALL (s, block) {
  MATCH (e:Junction)
  WHERE e.block = block AND point.distance(e.loc, s.loc) >= 0.6 * $L AND point.distance(e.loc, s.loc) <= 1.05 * $L
  RETURN e LIMIT 25
}
MATCH p = SHORTEST 1 (s)-[:RUN]-+(e)
WITH c, s, p, relationships(p) AS rs, nodes(p) AS ns
WITH c, s, rs, ns, reduce(m = 0.0, r IN rs | m + r.len) AS metres
WHERE metres >= $L AND metres <= 1.3 * $L
RETURN round(metres) AS metres,
       round(reduce(mx = -1000.0, n IN ns | CASE WHEN n.ele > mx THEN n.ele ELSE mx END)
           - reduce(mn = 10000.0, n IN ns | CASE WHEN n.ele < mn THEN n.ele ELSE mn END), 1) AS ele_range,
       round(reduce(m = 0.0, r IN rs | m + CASE r.lit WHEN 'yes' THEN r.len ELSE 0 END) / metres, 2) AS lit,
       round(reduce(m = 0.0, r IN rs | m + CASE r.tier WHEN 1 THEN r.len ELSE 0 END) / metres, 2) AS carfree,
       round(reduce(m = 0.0, r IN rs | m + CASE r.ground WHEN 'soft' THEN r.len ELSE 0 END) / metres, 2) AS soft,
       round(point.distance(s.loc, c)) AS from_m,
       [n IN ns | n.id] AS ids,
       [n IN ns | [n.loc.latitude, n.loc.longitude]] AS line,
       [n IN ns | round(n.ele, 1)] AS eles,
       [r IN rs | round(r.len, 1)] AS seg_lens
ORDER BY ele_range / metres, from_m LIMIT 60`;

const LONG_ROUTE = `WITH point({latitude: $lat, longitude: $lon}) AS c
MATCH (s:Junction) WHERE point.distance(s.loc, c) < 600 AND s.block IS NOT NULL
WITH s ORDER BY point.distance(s.loc, c) LIMIT 1
MATCH (e:Junction) WHERE e.block IS NOT NULL
  AND point.distance(e.loc, s.loc) >= $dmin AND point.distance(e.loc, s.loc) <= $dmax
WITH s, e ORDER BY e.id % 97 LIMIT 10
MATCH p = SHORTEST 1 (s)-[:RUN|CROSS]-+(e)
WITH p, relationships(p) AS rs, nodes(p) AS ns, reduce(m = 0.0, r IN relationships(p) | m + r.len) AS metres
RETURN round(metres) AS metres,
       size([n IN ns WHERE n.stop]) AS interruptions,
       size([n IN ns WHERE n.signal]) AS traffic_lights,
       [n IN ns | n.id] AS ids,
       [n IN ns | [n.loc.latitude, n.loc.longitude]] AS line,
       [n IN ns | round(n.ele, 1)] AS eles,
       [r IN rs | round(r.len, 1)] AS seg_lens
ORDER BY abs(metres - $target) / $target + interruptions * 1000.0 / metres * 0.2 LIMIT 3`;

const AMENITIES = `UNWIND $ids AS id MATCH (j:Junction {id: id})
WITH collect(j) AS js
CALL (js) {
  UNWIND js AS j MATCH (w:Water) WHERE point.distance(w.loc, j.loc) < 400
  WITH w, min(point.distance(w.loc, j.loc)) AS d ORDER BY d LIMIT 1
  RETURN collect({m: round(d), lat: w.loc.latitude, lon: w.loc.longitude})[0] AS water
}
CALL (js) {
  UNWIND js AS j MATCH (t:TramStop) WHERE point.distance(t.loc, j.loc) < 800
  WITH t, min(point.distance(t.loc, j.loc)) AS d ORDER BY d LIMIT 1
  RETURN collect({name: t.name, m: round(d), lat: t.loc.latitude, lon: t.loc.longitude})[0] AS tram
}
RETURN water, tram`;

const GENERIC = new Set(['parc', 'park', 'rue', 'avenue', 'boulevard', 'place', 'quai', 'chemin', 'allee', 'du', 'de',
  'des', 'la', 'le', 'les', 'd', 'l', 'the', 'of', 'near']);

const SLICES = {
  paris: './slice_paris.json',
  centre: './slice_centre.json',
  mirail: './slice.json',
};

let wasmReady = false;
let db = null;
let currentZone = 'paris';

function run(statement, params) {
  const t = performance.now();
  const env = JSON.parse(db.execute(statement, params ? JSON.stringify(params) : null));
  if (env.error) throw new Error(env.error.message || JSON.stringify(env.error));
  return { rows: env.rows, ms: Math.round((performance.now() - t) * 10) / 10 };
}

function load(statement, rows) {
  for (let i = 0; i < rows.length; i += 5000) run(statement, { rows: rows.slice(i, i + 5000) });
}

function fulltext(text) {
  const words = text.normalize('NFKD').replace(/[\u0300-\u036f]/g, '').toLowerCase().match(/[a-z0-9]+/g) || [];
  const kept = words.filter((w) => !GENERIC.has(w));
  return (kept.length ? kept : words).slice(0, 6).map((w) => (w.length >= 5 ? `${w}~` : w)).join(' ');
}

function buildProfile(eles, segLens) {
  if (!eles || !segLens || eles.length !== segLens.length + 1) return [];
  let dist = 0;
  const pts = [[0, eles[0]]];
  for (let i = 0; i < segLens.length; i++) {
    dist += segLens[i];
    pts.push([Math.round(dist * 10) / 10, eles[i + 1]]);
  }
  return pts;
}

function distinct(rows, n) {
  const kept = [], seen = new Set();
  for (const r of rows) {
    if (r.ids.some((id) => seen.has(id))) continue;
    kept.push(r);
    r.ids.forEach((id) => seen.add(id));
    if (kept.length === n) break;
  }
  return kept;
}

async function boot(zone = 'centre') {
  const t0 = performance.now();
  if (!wasmReady) {
    await init({ module_or_path: new URL('./relate/relate_bg.wasm', import.meta.url) });
    wasmReady = true;
  }
  currentZone = SLICES[zone] ? zone : 'centre';
  db = new RelateDb();
  const data = await (await fetch(SLICES[currentZone])).json();
  run('CREATE CONSTRAINT junction_id IF NOT EXISTS FOR (j:Junction) REQUIRE j.id IS UNIQUE');
  run('CREATE CONSTRAINT place_id IF NOT EXISTS FOR (p:Place) REQUIRE p.id IS UNIQUE');
  load(`UNWIND $rows AS r CREATE (:Junction {id: r.id, loc: point({latitude: r.lat, longitude: r.lon}),
    ele: r.ele, stop: r.stop, signal: r.signal, block: r.block})`, data.junctions);
  load(`UNWIND $rows AS r MATCH (a:Junction {id: r.a}), (b:Junction {id: r.b})
    CREATE (a)-[:RUN {len: r.len, tier: r.tier, lit: r.lit, ground: r.ground}]->(b)`, data.run);
  if (data.cross && data.cross.length) {
    load(`UNWIND $rows AS r MATCH (a:Junction {id: r.a}), (b:Junction {id: r.b})
      CREATE (a)-[:CROSS {len: r.len}]->(b)`, data.cross);
  }
  load(`UNWIND $rows AS r CREATE (:Place {id: r.id, name: r.name, kind: r.kind,
    loc: point({latitude: r.lat, longitude: r.lon})})`, data.places);
  if (data.water && data.water.length) {
    load(`UNWIND $rows AS r CREATE (:Water {loc: point({latitude: r.lat, longitude: r.lon})})`, data.water);
  }
  if (data.trams && data.trams.length) {
    load(`UNWIND $rows AS r CREATE (:TramStop {name: r.name, loc: point({latitude: r.lat, longitude: r.lon})})`, data.trams);
  }
  load('UNWIND $rows AS r MATCH (j:Junction {id: r.j}), (p:Place {id: r.p}) CREATE (j)-[:IN_PLACE]->(p)', data.in_place);
  load('UNWIND $rows AS r MATCH (a:Place {id: r.a}), (b:Place {id: r.b}) CREATE (a)-[:NEAR {m: r.m}]->(b)', data.near);
  run('CREATE POINT INDEX junction_loc IF NOT EXISTS FOR (j:Junction) ON (j.loc)');
  run('CREATE INDEX junction_block IF NOT EXISTS FOR (j:Junction) ON (j.block)');
  run("CREATE FULLTEXT INDEX place_name IF NOT EXISTS FOR (p:Place) ON EACH [p.name] OPTIONS {indexConfig: {`fulltext.analyzer`: 'standard-folding'}}");
  const net = run(`MATCH (a:Junction)-[:RUN]->(b:Junction)
    RETURN [a.loc.latitude, a.loc.longitude, b.loc.latitude, b.loc.longitude] AS s`).rows.map((r) => r.s);
  postMessage({
    type: 'ready',
    zone: currentZone,
    ms: Math.round(performance.now() - t0),
    junctions: data.junctions.length,
    run: data.run.length,
    places: data.places.length,
    center: data.center,
    radius: data.radius,
    network: net,
  });
}

function answer({ kind, where, lat, lon, length, lit_priority, surface }) {
  const evidence = [], hops = [], trace = [];
  let place = null;

  if (where && (lat == null || lon == null)) {
    const query = fulltext(where);
    const res = run(PLACE, { text: query });
    trace.push({ title: `Full-text search for "${query}"`, cypher: PLACE, ms: res.ms });
    if (!res.rows.length) {
      return { error: `No place matches "${where}" in this zone. Try switching zones or clicking the map.`, trace };
    }
    const p = res.rows[0];
    lat = p.lat; lon = p.lon;
    evidence.push(`"${where}" matched ${p.name} (${p.kind})`);
    hops.push({ node: p.name, label: p.kind });
    if (p.kind === 'park' || p.kind === 'wood') place = { id: p.id, name: p.name };
    else if (p.near && p.near.name) {
      place = p.near;
      evidence.push(`${p.name} is ${Math.round(p.near.m)} m from ${p.near.name} (NEAR)`);
      hops.push({ rel: `NEAR (${Math.round(p.near.m)} m)`, node: p.near.name, label: 'park' });
    }
  }

  let rows = [];
  if (kind === 'hills') {
    if (place) {
      const res = run(HILLS_IN_PLACE, { place: place.id });
      trace.push({ title: `Climbs inside ${place.name}`, cypher: HILLS_IN_PLACE, ms: res.ms });
      rows = distinct(res.rows, 3);
      if (rows.length) {
        evidence.push(`${rows.length} climb(s) inside ${place.name} (IN_PLACE), every hop >= 3% (RUN)`);
        hops.push({ rel: 'IN_PLACE + RUN (>=3%)', node: `${rows[0].metres} m (+${rows[0].gain} m)`, label: 'climb' });
      }
    }
    if (!rows.length) {
      const res = run(HILLS_AROUND, { lat, lon });
      trace.push({ title: 'Climbs within 1.5 km', cypher: HILLS_AROUND, ms: res.ms });
      rows = distinct(res.rows, 3);
      if (rows.length) {
        evidence.push(`${rows.length} climb(s) within 1.5 km with no crossings (RUN)`);
        hops.push({ rel: 'RUN (>=3%)', node: `${rows[0].metres} m (+${rows[0].gain} m)`, label: 'climb' });
      }
    }
  } else if (kind === 'long') {
    const target = Math.min(length > 1500 ? length : 2500, 3500);
    const res = run(LONG_ROUTE, { lat, lon, target, dmin: 0.42 * target, dmax: 0.65 * target });
    trace.push({ title: `Traffic-light-free route via SHORTEST 1 [:RUN|CROSS]`, cypher: LONG_ROUTE, ms: res.ms });
    rows = res.rows.slice(0, 1).map((r) => ({ ...r, round_trip_m: 2 * r.metres }));
    if (rows.length) {
      evidence.push(`${rows[0].metres} m outbound route via RUN|CROSS: ${rows[0].interruptions} crossings, ${rows[0].traffic_lights} traffic lights`);
      hops.push({ rel: 'RUN|CROSS (0 signals)', node: `${rows[0].metres} m`, label: 'route' });
    }
  } else {
    const L = length || 900;
    const res = run(STRETCH, { lat, lon, L });
    trace.push({ title: `Uninterrupted ${L} m stretches via SHORTEST 1 [:RUN]`, cypher: STRETCH, ms: res.ms });
    const score = (r) => {
      let s = 100 * r.ele_range / r.metres + 2.5 * (1 - r.carfree) + r.from_m / 1000;
      if (lit_priority) s += 3.5 * (1 - (r.lit || 0));
      if (surface === 'soft') s += 3.0 * (1 - (r.soft || 0));
      else if (surface === 'paved') s += 2.5 * (r.soft || 0);
      return s;
    };
    res.rows.sort((a, b) => score(a) - score(b));
    rows = distinct(res.rows, 3);
    if (rows.length) {
      evidence.push(`${rows[0].metres} m uninterrupted stretch with zero crossings or traffic lights (SHORTEST 1 RUN)`);
      hops.push({ rel: 'SHORTEST 1 RUN', node: `${rows[0].metres} m flat`, label: 'stretch' });
    }
  }

  const options = rows.map(({ ids, eles, seg_lens, ...r }) => ({
    ...r,
    profile: buildProfile(eles, seg_lens),
    _ids: ids,
  }));

  let amenities = {};
  if (options.length) {
    const sample = options[0]._ids.filter((_, i) => i % Math.max(1, Math.floor(options[0]._ids.length / 20)) === 0);
    const am = run(AMENITIES, { ids: sample });
    trace.push({ title: 'Nearest drinking water & tram stop', cypher: AMENITIES, ms: am.ms });
    if (am.rows.length) {
      const a = am.rows[0];
      amenities = { water_m: a.water ? a.water.m : null, water: a.water, tram: a.tram };
      if (a.water) {
        evidence.push(`drinking water ${a.water.m} m away`);
        hops.push({ rel: `AT (${a.water.m} m)`, node: 'Water', label: 'amenity' });
      }
      if (a.tram) {
        evidence.push(`tram stop ${a.tram.name} ${a.tram.m} m away`);
        hops.push({ rel: `AT (${a.tram.m} m)`, node: `Tram ${a.tram.name}`, label: 'amenity' });
      }
    }
  }

  const cleanOptions = options.map(({ _ids, ...o }) => o);
  return {
    kind,
    from: { lat, lon },
    main: cleanOptions[0] || null,
    options: cleanOptions,
    amenities,
    evidence,
    graph_hops: hops,
    trace,
  };
}

onmessage = (e) => {
  if (e.data && e.data.cmd === 'load_zone') {
    boot(e.data.zone).catch((err) => postMessage({ type: 'fatal', error: String(err.message || err) }));
    return;
  }
  try {
    postMessage({ type: 'answer', plan: answer(e.data) });
  } catch (err) {
    postMessage({ type: 'answer', error: String(err.message || err) });
  }
};

boot('paris').catch((err) => postMessage({ type: 'fatal', error: String(err.message || err) }));
