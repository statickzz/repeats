// Relate runs directly inside the browser tab (WebAssembly) when no local server is running.
import init, { RelateDb } from './relate/relate.js';
import { isWasmTrap } from './relate/trap.js';

const PLACE = `MATCH (p:Place)
SEARCH p IN (FULLTEXT INDEX place_name FOR $text LIMIT 20) SCORE AS score
OPTIONAL MATCH (p)-[n:NEAR]->(g:Place) WHERE g.kind IN ['park', 'wood']
WITH p, score, g, n ORDER BY n.m
RETURN p.name AS name, p.kind AS kind, p.id AS id, p.loc.latitude AS lat, p.loc.longitude AS lon, score,
       collect({id: g.id, name: g.name, m: n.m})[0] AS near
ORDER BY score DESC`;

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
  WHERE e.block = block AND point.distance(e.loc, s.loc) >= $min_crow * $L AND point.distance(e.loc, s.loc) <= 1.05 * $L
  RETURN e ORDER BY abs(point.distance(e.loc, s.loc) - 0.85 * $L) LIMIT 40
}
MATCH p = SHORTEST 1 (s)-[:RUN]-+(e)
WITH c, s, e, p, relationships(p) AS rs, nodes(p) AS ns
WITH c, s, e, rs, ns, reduce(m = 0.0, r IN rs | m + r.len) AS metres
WHERE metres >= $L AND metres <= 1.3 * $L
RETURN round(metres) AS metres,
       round(reduce(mx = -1000.0, n IN ns | CASE WHEN n.ele > mx THEN n.ele ELSE mx END)
           - reduce(mn = 10000.0, n IN ns | CASE WHEN n.ele < mn THEN n.ele ELSE mn END), 1) AS ele_range,
       round(reduce(m = 0.0, r IN rs | m + CASE r.lit WHEN 'yes' THEN r.len ELSE 0 END) / metres, 2) AS lit,
       round(reduce(m = 0.0, r IN rs | m + CASE r.tier WHEN 1 THEN r.len ELSE 0 END) / metres, 2) AS carfree,
       round(reduce(m = 0.0, r IN rs | m + CASE r.ground WHEN 'soft' THEN r.len ELSE 0 END) / metres, 2) AS soft,
       round(point.distance(s.loc, e.loc) / metres, 2) AS straight,
       round(point.distance(s.loc, c)) AS from_m,
       [n IN ns | n.id] AS ids,
       [n IN ns | [n.loc.latitude, n.loc.longitude]] AS line,
       [n IN ns | round(n.ele, 1)] AS eles,
       [r IN rs | round(r.len, 1)] AS seg_lens
ORDER BY (ele_range / metres
          + CASE WHEN $prefer_lit THEN 0.035 * (1.0 - lit) ELSE 0.0 END
          + CASE WHEN $prefer_soft THEN 0.03 * (1.0 - soft) ELSE 0.0 END), from_m
LIMIT 80`;

const NEAREST_JUNCTION = `WITH point({latitude: $lat, longitude: $lon}) AS c
MATCH (a:Junction) WHERE point.distance(a.loc, c) < 800
RETURN a.id AS id ORDER BY point.distance(a.loc, c) LIMIT 1`;

const APPROACH_WASM = `MATCH p = SHORTEST 1 (a:Junction {id: $from_id})-[:RUN|CROSS]-+(e:Junction {id: $to})
RETURN round(reduce(m = 0.0, r IN relationships(p) | m + r.len)) AS metres,
       size([n IN nodes(p) WHERE n.stop]) AS interruptions,
       [n IN nodes(p) | [n.loc.latitude, n.loc.longitude]] AS line`;

const LONG_ENTRY = `WITH point({latitude: $lat, longitude: $lon}) AS c
MATCH (j:Junction) WHERE point.distance(j.loc, c) < 800 AND j.block IS NOT NULL
WITH j.block AS blk, j, point.distance(j.loc, c) AS d ORDER BY d
WITH blk, count(j) AS sz, collect(j)[0] AS s
ORDER BY sz DESC LIMIT $limit
RETURN s.id AS id, s.loc.latitude AS lat, s.loc.longitude AS lon`;

const LONG_ROUTE = `MATCH (s:Junction {id: $s})
MATCH (e:Junction) WHERE e.block IS NOT NULL
  AND point.distance(e.loc, s.loc) >= $dmin AND point.distance(e.loc, s.loc) <= $dmax
WITH s, e ORDER BY e.id % 199 LIMIT 18
MATCH p = SHORTEST 1 (s)-[:RUN|CROSS]-+(e)
WITH p, relationships(p) AS rs, nodes(p) AS ns, reduce(m = 0.0, r IN relationships(p) | m + r.len) AS metres
WHERE metres >= $min_m AND metres <= $max_m
RETURN round(metres) AS metres,
       size([n IN ns WHERE n.stop]) AS interruptions,
       size([n IN ns WHERE n.signal]) AS traffic_lights,
       [n IN ns | n.id] AS ids,
       [n IN ns | [n.loc.latitude, n.loc.longitude]] AS line,
       [n IN ns | round(n.ele, 1)] AS eles,
       [r IN rs | round(r.len, 1)] AS seg_lens
ORDER BY abs(metres - $target) / $target + interruptions * 1000.0 / metres * 0.15 LIMIT 6`;

const AMENITIES = `UNWIND $ids AS id MATCH (j:Junction {id: id})
WITH collect(j) AS js
CALL (js) {
  UNWIND js AS j MATCH (w:Water) WHERE point.distance(w.loc, j.loc) < 400
  WITH w, min(point.distance(w.loc, j.loc)) AS d ORDER BY d LIMIT 1
  RETURN collect({m: round(d), lat: w.loc.latitude, lon: w.loc.longitude})[0] AS water
}
CALL (js) {
  UNWIND js AS j MATCH (w:Toilet) WHERE point.distance(w.loc, j.loc) < 400
  WITH w, min(point.distance(w.loc, j.loc)) AS d ORDER BY d LIMIT 1
  RETURN collect({m: round(d), lat: w.loc.latitude, lon: w.loc.longitude})[0] AS toilets
}
CALL (js) {
  UNWIND js AS j MATCH (t:TramStop) WHERE point.distance(t.loc, j.loc) < 800
  WITH t, min(point.distance(t.loc, j.loc)) AS d ORDER BY d LIMIT 1
  RETURN collect({name: t.name, m: round(d), lat: t.loc.latitude, lon: t.loc.longitude})[0] AS tram
}
RETURN water, toilets, tram`;

const NEARBY_SIGNALS = `UNWIND $ids AS id MATCH (j:Junction {id: id})
WITH collect(j) AS js
UNWIND js AS j
MATCH (s:Junction)
WHERE s.signal AND point.distance(s.loc, j.loc) < 250
RETURN DISTINCT s.id AS id, round(s.loc.latitude, 6) AS lat, round(s.loc.longitude, 6) AS lon
LIMIT 20`;

const TRACKS_AROUND = `WITH point({latitude: $lat, longitude: $lon}) AS c
MATCH (t:Track)
WHERE point.distance(t.loc, c) < $radius
RETURN t.id AS id, CASE WHEN t.name <> '' THEN t.name ELSE 'Athletics track' END AS name,
       t.len_m AS len_m, t.surface AS surface, t.lit AS lit, t.closed AS is_oval,
       round(point.distance(t.loc, c)) AS from_m,
       round(t.loc.latitude, 6) AS lat, round(t.loc.longitude, 6) AS lon
ORDER BY (CASE WHEN t.closed AND t.len_m >= 350 AND t.len_m <= 450 THEN 0 ELSE 1 END), from_m
LIMIT 5`;

const GENERIC = new Set([
  'parc', 'park', 'jardin', 'jardins', 'garden', 'gardens', 'bois', 'woods', 'forest',
  'square', 'esplanade', 'promenade', 'rue', 'avenue', 'av', 'boulevard', 'bd', 'place',
  'quai', 'quais', 'chemin', 'allee', 'cours', 'pont', 'port', 'street', 'road',
  'du', 'de', 'des', 'la', 'le', 'les', 'd', 'l', 'a', 'au', 'aux', 'the', 'of', 'near',
]);

const UNRUNNABLE_INFRA = new Set(['tunnel', 'parking', 'acces', 'echangeur', 'bretelle', 'peripherique']);

const SLICES = {
  paris: './slice_paris.json',
  centre: './slice_centre.json',
  mirail: './slice.json',
};

let wasmReady = false;
let initPromise = null;
let memInitPromise = null;
let latestBootToken = 0;
let db = null;
let memDb = null;
let memoryBackend = 'memory';
let currentZone = 'paris';
let currentMeta = { center: [48.874, 2.376], radius: 1700 };

function runOn(targetDb, statement, params) {
  const t = performance.now();
  const env = JSON.parse(targetDb.execute(statement, params ? JSON.stringify(params) : null));
  if (env.error) throw new Error(env.error.message || JSON.stringify(env.error));
  return { rows: env.rows, ms: Math.round((performance.now() - t) * 10) / 10 };
}

function run(statement, params) {
  return runOn(db, statement, params);
}

function runMem(statement, params) {
  return runOn(memDb, statement, params);
}

function parseLatLon(text) {
  const m = String(text || '').trim().match(/^(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)$/);
  return m ? [Number(m[1]), Number(m[2])] : null;
}

function haversineM(lat1, lon1, lat2, lon2) {
  const r = Math.PI / 180;
  const dlat = (lat2 - lat1) * r;
  const dlon = (lon2 - lon1) * r;
  const a = Math.sin(dlat / 2) ** 2 + Math.cos(lat1 * r) * Math.cos(lat2 * r) * Math.sin(dlon / 2) ** 2;
  return 6371000 * 2 * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a));
}

function load(statement, rows) {
  for (let i = 0; i < rows.length; i += 5000) run(statement, { rows: rows.slice(i, i + 5000) });
}

function normTokens(text) {
  return (String(text || '').normalize('NFKD').replace(/[\u0300-\u036f]/g, '').toLowerCase().match(/[a-z0-9]+/g)) || [];
}

function fulltext(text) {
  const words = normTokens(text);
  const kept = words.filter((w) => !GENERIC.has(w));
  return (kept.length ? kept : words).slice(0, 6).map((w) => (w.length >= 5 ? `${w}~` : w)).join(' ');
}

function rankMatch(rawQuery, cand) {
  const qAll = normTokens(rawQuery);
  const qCore = qAll.filter((w) => !GENERIC.has(w));
  const core = qCore.length ? qCore : qAll;
  const cAll = normTokens(cand.name);
  const cSet = new Set(cAll);

  const exactPhrase = qAll.join(' ') === cAll.join(' ') ? 1 : 0;
  const allCoreExact = core.length && core.every((w) => cSet.has(w)) ? 1 : 0;
  const coreOverlap = core.filter((w) => cSet.has(w)).length / Math.max(1, core.length);
  const fullOverlap = qAll.filter((w) => cSet.has(w)).length / Math.max(1, qAll.length);
  const infraPenalty = cAll.some((w) => UNRUNNABLE_INFRA.has(w)) && !qAll.some((w) => UNRUNNABLE_INFRA.has(w)) ? 1 : 0;
  return [-infraPenalty, exactPhrase, allCoreExact, coreOverlap, fullOverlap, Number(cand.score || 0)];
}

function cmpTuple(a, b) {
  for (let i = 0; i < a.length; i++) {
    if (a[i] !== b[i]) return b[i] - a[i];
  }
  return 0;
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

function buildWorkoutSummary(kind, main, approach, reps) {
  const appM = approach ? Math.round(approach.metres || 0) : 0;
  const appLine = (approach && approach.line) || [];
  const mainM = Math.round(main.metres);
  const line = main.line || [];
  if (kind === 'long') {
    return {
      warmup_m: appM,
      outbound_m: mainM,
      return_m: mainM,
      cooldown_m: appM,
      total_m: 2 * appM + 2 * mainM,
      label: `${(2 * mainM / 1000).toFixed(1)} km out-and-back, 0 traffic lights`,
      full_line: line.length ? [...appLine, ...line, ...line.slice().reverse(), ...appLine.slice().reverse()] : [],
    };
  }
  const nReps = reps && reps >= 1 && reps <= 20 ? reps : (kind === 'hills' ? 6 : 4);
  if (kind === 'hills') {
    const body = [];
    if (line.length) {
      for (let i = 0; i < nReps; i++) {
        body.push(...line, ...line.slice().reverse());
      }
    }
    return {
      warmup_m: appM,
      reps: nReps,
      effort_block_m: mainM,
      cooldown_m: appM,
      total_gain_m: Math.round(nReps * Number(main.gain || 0) * 10) / 10,
      total_m: 2 * appM + nReps * 2 * mainM,
      label: `${nReps} x ${mainM} m hill repeats (+${Math.round(nReps * Number(main.gain || 0))} m gain)`,
      full_line: body.length ? [...appLine, ...body, ...appLine.slice().reverse()] : [],
    };
  }
  const body = [];
  if (line.length) {
    for (let i = 0; i < nReps; i++) {
      body.push(...(i % 2 === 0 ? line : line.slice().reverse()));
    }
    if (nReps % 2 === 1) body.push(...line.slice().reverse());
  }
  const returnJogM = nReps % 2 === 1 ? mainM : 0;
  return {
    warmup_m: appM,
    reps: nReps,
    effort_block_m: mainM,
    cooldown_m: appM + returnJogM,
    total_m: 2 * appM + nReps * mainM + returnJogM,
    label: `${nReps} x ${mainM} m flat intervals`,
    full_line: body.length ? [...appLine, ...body, ...appLine.slice().reverse()] : [],
  };
}

// Durable runner memory stored in a dedicated Relate OPFS graph (fallback: in-memory RelateDb).
async function ensureMemoryDb(snapshot) {
  if (memDb) return;
  if (!memInitPromise) {
    memInitPromise = (async () => {
      try {
        memDb = await RelateDb.open('opfs://repeats-memory');
        memoryBackend = 'opfs';
      } catch (_) {
        memDb = new RelateDb();
        memoryBackend = 'memory';
      }
      runMem("CREATE CONSTRAINT runner_id IF NOT EXISTS FOR (r:Runner) REQUIRE r.id IS UNIQUE");
      runMem("MERGE (:Runner {id: 'default'})");
      const existing = getRunnerProfile();
      const isEmpty = !existing.preference_details.length && !existing.avoided.length && !existing.recent_workouts.length;
      if (isEmpty && snapshot) hydrateMemory(snapshot);
    })();
  }
  await memInitPromise;
}

function canonicalKey(key) {
  const raw = String(key || '').trim().toLowerCase().replace(/[-\s]+/g, '_');
  return PREF_ALIASES[raw] || raw;
}

function hydrateMemory(snapshot) {
  runMem("MERGE (:Runner {id: 'default'})");
  if (!snapshot) return;
  for (const p of snapshot.preference_details || []) {
    runMem(
      "MATCH (r:Runner {id: 'default'}) MERGE (r)-[:PREFERS]->(p:Preference {key: $key}) SET p.value = $value, p.note = $note, p.updated_at = $ts",
      { key: canonicalKey(p.key), value: String(p.value), note: p.note || '', ts: p.updated_at || Math.floor(Date.now() / 1000) },
    );
  }
  for (const a of snapshot.avoided || []) {
    runMem(
      "MATCH (r:Runner {id: 'default'}) MERGE (r)-[:AVOIDS]->(a:AvoidedSpot {name: $name}) SET a.reason = $reason, a.updated_at = $ts",
      { name: a.name, reason: a.reason || '', ts: a.updated_at || Math.floor(Date.now() / 1000) },
    );
  }
  for (const w of snapshot.recent_workouts || []) {
    runMem(
      "MATCH (r:Runner {id: 'default'}) CREATE (r)-[:LOGGED]->(:WorkoutLog {id: $id, city: $city, place: $place, kind: $kind, length_m: $length_m, summary: $summary, created_at: $ts})",
      { id: w.id || String(Date.now()), city: w.city || currentZone, place: w.place || '', kind: w.kind || 'intervals', length_m: Number(w.length_m || 900), summary: w.summary || '', ts: w.created_at || Math.floor(Date.now() / 1000) },
    );
  }
}

function getRunnerProfile() {
  const prefs = runMem("MATCH (:Runner {id: 'default'})-[:PREFERS]->(p:Preference) RETURN p.key AS key, p.value AS value, p.note AS note, p.updated_at AS updated_at ORDER BY p.key").rows;
  const avoided = runMem("MATCH (:Runner {id: 'default'})-[:AVOIDS]->(a:AvoidedSpot) RETURN a.name AS name, a.reason AS reason, a.updated_at AS updated_at ORDER BY a.updated_at DESC").rows;
  const workouts = runMem("MATCH (:Runner {id: 'default'})-[:LOGGED]->(w:WorkoutLog) RETURN w.id AS id, w.city AS city, w.place AS place, w.kind AS kind, w.length_m AS length_m, w.summary AS summary, w.created_at AS created_at ORDER BY w.created_at DESC LIMIT 10").rows;
  const byKey = new Map();
  for (const p of prefs) {
    const ck = canonicalKey(p.key);
    const prev = byKey.get(ck);
    if (!prev) {
      byKey.set(ck, { ...p, key: ck, _rawKey: p.key });
    } else {
      const pTs = p.updated_at || 0;
      const prevTs = prev.updated_at || 0;
      if (pTs > prevTs || (pTs === prevTs && p.key === ck)) {
        byKey.set(ck, { ...p, key: ck, _rawKey: p.key });
      }
    }
  }
  const normPrefs = Array.from(byKey.values())
    .map(({ _rawKey, ...rest }) => rest)
    .sort((a, b) => a.key.localeCompare(b.key));
  const prefMap = {};
  normPrefs.forEach((p) => { prefMap[p.key] = p.value; });
  return { runner_id: 'default', backend: memoryBackend, preferences: prefMap, preference_details: normPrefs, avoided, recent_workouts: workouts };
}

const PREF_ALIASES = {
  night_lit_priority: 'lit_priority',
  night_priority: 'lit_priority',
  night_running: 'lit_priority',
  night: 'lit_priority',
  lit: 'lit_priority',
  lighting: 'lit_priority',
  lit_paths: 'lit_priority',
  preferred_surface: 'surface',
  ground: 'surface',
  terrain: 'surface',
  pace: 'target_pace',
  threshold_pace: 'target_pace',
  interval_pace: 'target_pace',
};

function setPreference(key, value, note = '') {
  const k = canonicalKey(key);
  const v = String(value).trim();
  const aliases = Object.entries(PREF_ALIASES).filter(([, target]) => target === k).map(([a]) => a);
  runMem("MERGE (:Runner {id: 'default'})");
  if (aliases.length) {
    runMem("MATCH (:Runner {id: 'default'})-[:PREFERS]->(p:Preference) WHERE p.key IN $aliases DETACH DELETE p", { aliases });
  }
  runMem(
    "MATCH (r:Runner {id: 'default'}) MERGE (r)-[:PREFERS]->(p:Preference {key: $key}) SET p.value = $value, p.note = $note, p.updated_at = $ts",
    { key: k, value: v, note: String(note || ''), ts: Math.floor(Date.now() / 1000) },
  );
  return { stored: true, key: k, value: v };
}

function avoidPlace(name, reason = '') {
  const n = String(name).trim();
  runMem("MERGE (:Runner {id: 'default'})");
  runMem(
    "MATCH (r:Runner {id: 'default'}) MERGE (r)-[:AVOIDS]->(a:AvoidedSpot {name: $name}) SET a.reason = $reason, a.updated_at = $ts",
    { name: n, reason: String(reason || ''), ts: Math.floor(Date.now() / 1000) },
  );
  return { avoided: true, name: n, reason: String(reason || '') };
}

function saveWorkout(place, kind, length_m, summary) {
  const id = Math.random().toString(36).slice(2, 10);
  runMem("MERGE (:Runner {id: 'default'})");
  runMem(
    "MATCH (r:Runner {id: 'default'}) CREATE (r)-[:LOGGED]->(:WorkoutLog {id: $id, city: $city, place: $place, kind: $kind, length_m: $length_m, summary: $summary, created_at: $ts})",
    { id, city: currentZone, place: String(place), kind: String(kind), length_m: Number(length_m), summary: String(summary), ts: Math.floor(Date.now() / 1000) },
  );
  return { logged: true, id };
}

function clearMemory() {
  runMem("MATCH (:Runner {id: 'default'})-[:PREFERS|AVOIDS|LOGGED]->(n) DETACH DELETE n");
  return getRunnerProfile();
}

async function boot(zone = 'paris', memorySnapshot = null) {
  const token = ++latestBootToken;
  const t0 = performance.now();
  if (!wasmReady) {
    if (!initPromise) {
      initPromise = init({ module_or_path: new URL('./relate/relate_bg.wasm', import.meta.url) });
    }
    await initPromise;
    wasmReady = true;
  }
  await ensureMemoryDb(memorySnapshot);
  const targetZone = SLICES[zone] ? zone : 'paris';
  const data = await (await fetch(SLICES[targetZone])).json();
  if (token !== latestBootToken) return;

  // Populate an isolated RelateDb instance before swapping so overlapping zone loads can never race.
  const nextDb = new RelateDb();
  const runNext = (stmt, params) => runOn(nextDb, stmt, params);
  const loadNext = (stmt, rows) => {
    for (let i = 0; i < rows.length; i += 5000) runNext(stmt, { rows: rows.slice(i, i + 5000) });
  };
  try {
    runNext('CREATE CONSTRAINT junction_id IF NOT EXISTS FOR (j:Junction) REQUIRE j.id IS UNIQUE');
    runNext('CREATE CONSTRAINT place_id IF NOT EXISTS FOR (p:Place) REQUIRE p.id IS UNIQUE');
    loadNext(`UNWIND $rows AS r CREATE (:Junction {id: r.id, loc: point({latitude: r.lat, longitude: r.lon}),
      ele: r.ele, stop: r.stop, signal: r.signal, block: r.block})`, data.junctions);
    loadNext(`UNWIND $rows AS r MATCH (a:Junction {id: r.a}), (b:Junction {id: r.b})
      CREATE (a)-[:RUN {len: r.len, tier: r.tier, lit: r.lit, ground: r.ground}]->(b)`, data.run);
    if (data.cross && data.cross.length) {
      loadNext(`UNWIND $rows AS r MATCH (a:Junction {id: r.a}), (b:Junction {id: r.b})
        CREATE (a)-[:CROSS {len: r.len}]->(b)`, data.cross);
    }
    loadNext(`UNWIND $rows AS r CREATE (:Place {id: r.id, name: r.name, kind: r.kind,
      loc: point({latitude: r.lat, longitude: r.lon})})`, data.places);
    if (data.water && data.water.length) {
      loadNext(`UNWIND $rows AS r CREATE (:Water {loc: point({latitude: r.lat, longitude: r.lon})})`, data.water);
    }
    if (data.toilets && data.toilets.length) {
      loadNext(`UNWIND $rows AS r CREATE (:Toilet {loc: point({latitude: r.lat, longitude: r.lon})})`, data.toilets);
    }
    if (data.trams && data.trams.length) {
      loadNext(`UNWIND $rows AS r CREATE (:TramStop {name: r.name, loc: point({latitude: r.lat, longitude: r.lon})})`, data.trams);
    }
    if (data.tracks && data.tracks.length) {
      loadNext(`UNWIND $rows AS r CREATE (:Track {id: r.id, name: r.name, len_m: r.len_m, surface: r.surface, lit: r.lit, closed: r.closed, loc: point({latitude: r.lat, longitude: r.lon})})`, data.tracks);
    }
    loadNext('UNWIND $rows AS r MATCH (j:Junction {id: r.j}), (p:Place {id: r.p}) CREATE (j)-[:IN_PLACE]->(p)', data.in_place);
    loadNext('UNWIND $rows AS r MATCH (a:Place {id: r.a}), (b:Place {id: r.b}) CREATE (a)-[:NEAR {m: r.m}]->(b)', data.near);

    // Materialize (:Block) islands and signal-split (:Block)-[:LINK {signal: true}]->(:Block) edges for X-Ray & live Cypher.
    const jMap = new Map();
    for (const j of data.junctions) jMap.set(j.id, j);
    const blockAgg = new Map();
    for (const r of data.run) {
      const ja = jMap.get(r.a);
      if (!ja || ja.block == null) continue;
      let agg = blockAgg.get(ja.block);
      if (!agg) {
        agg = { id: ja.block, m: 0, carfree_m: 0, lit_m: 0, latSum: 0, lonSum: 0, cnt: 0 };
        blockAgg.set(ja.block, agg);
      }
      agg.m += r.len;
      if (r.tier === 1) agg.carfree_m += r.len;
      if (r.lit === 'yes') agg.lit_m += r.len;
      agg.latSum += ja.lat;
      agg.lonSum += ja.lon;
      agg.cnt += 1;
    }
    const blockRows = [];
    for (const agg of blockAgg.values()) {
      blockRows.push({
        id: agg.id,
        m: Math.round(agg.m),
        carfree_m: Math.round(agg.carfree_m),
        lit_m: Math.round(agg.lit_m),
        lat: agg.latSum / Math.max(1, agg.cnt),
        lon: agg.lonSum / Math.max(1, agg.cnt),
      });
    }
    if (blockRows.length) {
      runNext('CREATE CONSTRAINT block_id IF NOT EXISTS FOR (b:Block) REQUIRE b.id IS UNIQUE');
      loadNext(
        'UNWIND $rows AS r CREATE (:Block {id: r.id, m: r.m, carfree_m: r.carfree_m, lit_m: r.lit_m, loc: point({latitude: r.lat, longitude: r.lon})})',
        blockRows,
      );
    }
    const sigJuncs = data.junctions.filter((j) => j.signal);
    const majorBlockJuncs = data.junctions.filter((j) => j.block != null && blockAgg.has(j.block) && blockAgg.get(j.block).m >= 250);
    const linkPairs = new Map();
    for (const s of sigJuncs) {
      const closestByBlock = new Map();
      for (const j of majorBlockJuncs) {
        if (Math.abs(j.lat - s.lat) < 0.00055 && Math.abs(j.lon - s.lon) < 0.00075) {
          const d = haversineM(s.lat, s.lon, j.lat, j.lon);
          if (d <= 45) {
            const prev = closestByBlock.get(j.block);
            if (!prev || d < prev.d) closestByBlock.set(j.block, { j, d });
          }
        }
      }
      if (closestByBlock.size >= 2) {
        const sorted = [...closestByBlock.keys()].sort((x, y) => blockAgg.get(y).m - blockAgg.get(x).m).slice(0, 2);
        const aId = Math.min(sorted[0], sorted[1]);
        const bId = Math.max(sorted[0], sorted[1]);
        const ja = closestByBlock.get(aId).j;
        const jb = closestByBlock.get(bId).j;
        const key = `${aId}:${bId}`;
        if (!linkPairs.has(key)) {
          linkPairs.set(key, {
            a: aId,
            b: bId,
            lat: s.lat,
            lon: s.lon,
            mid_id: s.id,
            ja_id: ja.id,
            jb_id: jb.id,
            len1: Math.max(5, Math.round(closestByBlock.get(aId).d)),
            len2: Math.max(5, Math.round(closestByBlock.get(bId).d)),
            ways: 1,
          });
        } else {
          linkPairs.get(key).ways += 1;
        }
      }
    }
    if (linkPairs.size) {
      loadNext(
        'UNWIND $rows AS r MATCH (a:Block {id: r.a}), (b:Block {id: r.b}) ' +
        'CREATE (a)-[:LINK {signal: true, ways: r.ways, lat: r.lat, lon: r.lon, ' +
        'mid_id: r.mid_id, ja_id: r.ja_id, jb_id: r.jb_id, len1: r.len1, len2: r.len2}]->(b)',
        [...linkPairs.values()],
      );
    }

    runNext('CREATE POINT INDEX junction_loc IF NOT EXISTS FOR (j:Junction) ON (j.loc)');
    runNext('CREATE INDEX junction_block IF NOT EXISTS FOR (j:Junction) ON (j.block)');
    runNext("CREATE FULLTEXT INDEX place_name IF NOT EXISTS FOR (p:Place) ON EACH [p.name] OPTIONS {indexConfig: {`fulltext.analyzer`: 'standard-folding'}}");
  } catch (err) {
    try { nextDb.free(); } catch (_) {}
    throw err;
  }
  if (token !== latestBootToken) {
    try { nextDb.free(); } catch (_) {}
    return;
  }
  if (db) {
    try { db.free(); } catch (_) {}
  }
  db = nextDb;
  currentZone = targetZone;
  currentMeta = { center: data.center, radius: data.radius };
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
    memoryBackend,
    memory: getRunnerProfile(),
  });
}

function findPlaces(where) {
  const query = fulltext(where);
  if (!query) return { query, rows: [], ms: 0 };
  const res = run(PLACE, { text: query });
  const ranked = res.rows.slice().sort((a, b) => cmpTuple(rankMatch(where, a), rankMatch(where, b)));
  return { query, rows: ranked.slice(0, 6), ms: res.ms };
}

function normStr(s) {
  return String(s || '').normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase().replace(/[^a-z0-9]+/g, ' ').trim();
}

function matchesAvoided(text, avoidedNames) {
  if (!avoidedNames || !avoidedNames.length) return false;
  const hay = normStr(text);
  if (!hay) return false;
  return avoidedNames.some((spot) => {
    const needle = normStr(spot);
    return needle && hay.includes(needle);
  });
}

function resolveAvoidedCoords(avoidedNames) {
  if (!avoidedNames || !avoidedNames.length) return [];
  const coords = [];
  for (const spot of avoidedNames) {
    const f = findPlaces(spot);
    if (!f.rows.length) continue;
    const top = f.rows[0];
    const qCore = normTokens(spot).filter((w) => !GENERIC.has(w));
    const core = qCore.length ? qCore : normTokens(spot);
    const cSet = new Set(normTokens(top.name));
    if (core.length && core.every((w) => cSet.has(w))) {
      coords.push([Number(top.lat), Number(top.lon)]);
    }
  }
  return coords;
}

function rowMatchesAvoided(r, avoidedNames, avoidedCoords) {
  const sample = (r.ids || []).filter((_, i) => i % Math.max(1, Math.floor((r.ids || []).length / 60)) === 0);
  if (sample.length) {
    const pl = run('UNWIND $ids AS id MATCH (j:Junction {id: id})-[:IN_PLACE]->(p:Place) RETURN collect(DISTINCT p.name) AS names', { ids: sample }).rows;
    const names = (pl[0] && pl[0].names) || [];
    if (matchesAvoided(names.join(' '), avoidedNames)) return true;
  }
  if (avoidedCoords && avoidedCoords.length && r.line && r.line.length) {
    const step = Math.max(1, Math.floor(r.line.length / 60));
    for (let i = 0; i < r.line.length; i += step) {
      const [la, lo] = r.line[i];
      if (avoidedCoords.some(([ala, alo]) => haversineM(la, lo, ala, alo) < 160)) return true;
    }
  }
  return false;
}

function filterAvoidedRows(rows, avoidedNames, avoidedCoords) {
  if ((!avoidedNames || !avoidedNames.length) || !rows.length) return { rows, unmet: false };
  const kept = rows.filter((r) => !rowMatchesAvoided(r, avoidedNames, avoidedCoords));
  return kept.length ? { rows: kept, unmet: false } : { rows, unmet: true };
}

const ZONE_DEFAULT_WHERE = {
  paris: 'parc des buttes-chaumont',
  centre: 'quinconces',
  mirail: 'parc du mirail',
};

function damerauDist(a, b) {
  const la = a.length, lb = b.length;
  const d = Array.from({ length: la + 1 }, () => new Array(lb + 1).fill(0));
  for (let i = 0; i <= la; i++) d[i][0] = i;
  for (let j = 0; j <= lb; j++) d[0][j] = j;
  for (let i = 1; i <= la; i++) {
    for (let j = 1; j <= lb; j++) {
      const cost = a[i - 1] === b[j - 1] ? 0 : 1;
      d[i][j] = Math.min(d[i - 1][j] + 1, d[i][j - 1] + 1, d[i - 1][j - 1] + cost);
      if (i > 1 && j > 1 && a[i - 1] === b[j - 2] && a[i - 2] === b[j - 1]) {
        d[i][j] = Math.min(d[i][j], d[i - 2][j - 2] + 1);
      }
    }
  }
  return d[la][lb];
}

function isFuzzyBordeaux(w) {
  return w.length >= 5 && w.startsWith('bo') && damerauDist(w, 'bordeaux') <= 2;
}

function normalizeBareCityWhere(where) {
  const norm = String(where || '').normalize('NFKD').replace(/[\u0300-\u036f]/g, '').toLowerCase().replace(/[^a-z0-9]+/g, ' ').trim();
  const words = norm.split(/\s+/).filter((w) => w && !['centre', 'center', 'ville', 'france'].includes(w));
  if (!words.length || (words.length === 1 && (words[0] === 'paris' || words[0] === 'parsi' || isFuzzyBordeaux(words[0])))) {
    return ZONE_DEFAULT_WHERE[currentZone] || 'parc des buttes-chaumont';
  }
  return where;
}

function answer({ kind, where, lat, lon, length, lit_priority, surface, reps, wants_tracks }) {
  const evidence = [], hops = [], trace = [];
  const prof = getRunnerProfile();
  const avoidedNames = (prof.avoided || []).map((a) => a.name).filter(Boolean);
  const avoidedCoords = resolveAvoidedCoords(avoidedNames);
  let place = null;
  let spotName = null;

  if (where && (lat == null || lon == null)) {
    const ll = parseLatLon(where);
    if (ll) {
      lat = ll[0];
      lon = ll[1];
    } else {
      const normalizedWhere = normalizeBareCityWhere(where);
      const found = findPlaces(normalizedWhere);
      trace.push({ title: `Full-text search for "${found.query}"`, cypher: PLACE, ms: found.ms });
      if (!found.rows.length) {
        return { error: `No place matches "${where}" in this browser zone. Try another zone or click inside the highlighted area.`, trace };
      }
      const p = found.rows[0];
      lat = p.lat; lon = p.lon;
      spotName = p.name;
      evidence.push(`"${where}" matched ${p.name} (${p.kind})`);
      hops.push({ node: p.name, label: p.kind });
      if (p.kind === 'park' || p.kind === 'wood') place = { id: p.id, name: p.name };
      else if (p.near && p.near.name) {
        place = p.near;
        spotName = p.near.name;
        evidence.push(`${p.name} is ${Math.round(p.near.m)} m from ${p.near.name} (NEAR)`);
        hops.push({ rel: `NEAR (${Math.round(p.near.m)} m)`, node: p.near.name, label: 'park' });
      }
    }
  }
  if (lat != null && lon != null && haversineM(lat, lon, currentMeta.center[0], currentMeta.center[1]) > currentMeta.radius * 1.15) {
    return {
      error: 'Those coordinates are outside the loaded browser zone. Click inside the highlighted area or switch zone.',
      trace,
    };
  }

  let rows = [];
  let avoidedUnmet = false;
  if (kind === 'hills') {
    if (place && !matchesAvoided(place.name, avoidedNames)) {
      const res = run(HILLS_IN_PLACE, { place: place.id });
      trace.push({ title: `Climbs inside ${place.name}`, cypher: HILLS_IN_PLACE, ms: res.ms });
      const flt = filterAvoidedRows(distinct(res.rows, avoidedNames.length ? 8 : 3), avoidedNames, avoidedCoords);
      rows = flt.rows.slice(0, 3);
      avoidedUnmet = flt.unmet;
      if (rows.length) {
        evidence.push(`${rows.length} climb(s) inside ${place.name} (IN_PLACE), every hop >= 3% (RUN)`);
        hops.push({ rel: 'IN_PLACE + RUN (>=3%)', node: `${rows[0].metres} m (+${rows[0].gain} m)`, label: 'climb' });
      }
    }
    if (!rows.length) {
      const res = run(HILLS_AROUND, { lat, lon });
      trace.push({ title: 'Climbs within 1.5 km', cypher: HILLS_AROUND, ms: res.ms });
      const flt = filterAvoidedRows(distinct(res.rows, avoidedNames.length ? 8 : 3), avoidedNames, avoidedCoords);
      rows = flt.rows.slice(0, 3);
      avoidedUnmet = flt.unmet;
      if (rows.length) {
        evidence.push(`${rows.length} climb(s) within 1.5 km with no crossings (RUN)`);
        hops.push({ rel: 'RUN (>=3%)', node: `${rows[0].metres} m (+${rows[0].gain} m)`, label: 'climb' });
      }
    }
  } else if (kind === 'long') {
    const maxOneWay = Math.max(1800, Math.round(currentMeta.radius * 1.35));
    const requested = length >= 1000 ? length : 2500;
    const target = Math.min(requested, maxOneWay);
    const entries = run(LONG_ENTRY, { lat, lon, limit: 6 });
    trace.push({ title: 'Largest nearby uninterrupted blocks', cypher: LONG_ENTRY, ms: entries.ms });
    let orderedEntries = entries.rows;
    if (orderedEntries.length && avoidedCoords.length) {
      const safe = orderedEntries.filter((e) => !avoidedCoords.some(([ala, alo]) => haversineM(e.lat, e.lon, ala, alo) < 160));
      if (safe.length) orderedEntries = [...safe, ...orderedEntries.filter((e) => !safe.includes(e))];
    }
    let fallbackLong = null;
    for (let idx = 0; idx < orderedEntries.length; idx++) {
      const startEntry = orderedEntries[idx];
      let res = run(LONG_ROUTE, { s: startEntry.id, target, dmin: 0.45 * target, dmax: 0.85 * target, min_m: 0.65 * target, max_m: 1.4 * target });
      if (!res.rows.length) {
        res = run(LONG_ROUTE, { s: startEntry.id, target, dmin: 0.25 * target, dmax: 0.9 * target, min_m: 0.4 * target, max_m: 1.6 * target });
      }
      if (idx === 0) trace.push({ title: 'Traffic-light-free route via SHORTEST 1 [:RUN|CROSS]', cypher: LONG_ROUTE, ms: res.ms });
      if (!res.rows.length) continue;
      const flt = filterAvoidedRows(res.rows, avoidedNames, avoidedCoords);
      if (!flt.unmet) {
        rows = flt.rows.slice(0, 1).map((r) => ({ ...r, round_trip_m: 2 * r.metres }));
        avoidedUnmet = false;
        break;
      }
      if (!fallbackLong) fallbackLong = flt.rows.slice(0, 1).map((r) => ({ ...r, round_trip_m: 2 * r.metres }));
    }
    if (!rows.length && fallbackLong) {
      rows = fallbackLong;
      avoidedUnmet = true;
    }
    if (rows.length) {
      evidence.push(`${rows[0].metres} m outbound route via RUN|CROSS: ${rows[0].interruptions} crossings, ${rows[0].traffic_lights} traffic lights`);
      if (requested > maxOneWay) {
        evidence.push(`browser demo slice covers a ${(currentMeta.radius / 1000).toFixed(1)} km radius (capped at ${(maxOneWay / 1000).toFixed(1)} km outbound; run repeats ui locally for full-city long runs)`);
      }
      hops.push({ rel: 'RUN|CROSS (0 signals)', node: `${rows[0].metres} m`, label: 'route' });
    }
  } else {
    const L = length || 900;
    const sp = { lat, lon, L, prefer_lit: Boolean(lit_priority), prefer_soft: surface === 'soft' };
    let res = run(STRETCH, { ...sp, min_crow: 0.6 });
    trace.push({ title: `Uninterrupted ${L} m stretches via SHORTEST 1 [:RUN]`, cypher: STRETCH, ms: res.ms });
    let allRows = res.rows;
    if (allRows.length < 3 || surface === 'soft') {
      const curved = run(STRETCH, { ...sp, min_crow: 0.2 });
      trace.push({ title: `Curved park ${L} m stretches via SHORTEST 1 [:RUN]`, cypher: STRETCH, ms: curved.ms });
      allRows = allRows.concat(curved.rows);
    }
    const score = (r) => {
      let s = 100 * r.ele_range / r.metres + 2.5 * (1 - r.carfree) + r.from_m / 1000 + 0.7 * (1 - (r.straight || 0.7));
      if (lit_priority) s += 3.5 * (1 - (r.lit || 0));
      if (surface === 'soft') s += 3.0 * (1 - (r.soft || 0));
      else if (surface === 'paved') s += 2.5 * (r.soft || 0);
      return s;
    };
    allRows.sort((a, b) => score(a) - score(b));
    const flt = filterAvoidedRows(distinct(allRows, avoidedNames.length ? 8 : 3), avoidedNames, avoidedCoords);
    rows = flt.rows.slice(0, 3);
    avoidedUnmet = flt.unmet;
    if (rows.length) {
      evidence.push(`${rows[0].metres} m uninterrupted stretch with zero crossings or traffic lights (SHORTEST 1 RUN)`);
      hops.push({ rel: 'SHORTEST 1 RUN', node: `${rows[0].metres} m flat`, label: 'stretch' });
    }
  }
  if (avoidedUnmet && rows.length) {
    evidence.push('no alternative outside avoided spot(s) was available within this slice radius');
  }

  const options = rows.map(({ ids, eles, seg_lens, ...r }) => ({
    ...r,
    profile: buildProfile(eles, seg_lens),
    _ids: ids,
  }));

  let approach = null;
  let amenities = {};
  let comparison = null;
  let workout = null;
  if (options.length) {
    const startRow = run(NEAREST_JUNCTION, { lat, lon }).rows[0];
    const fromId = startRow ? startRow.id : null;
    for (let idx = 0; idx < options.length; idx++) {
      const opt = options[idx];
      let optApp = null;
      if (fromId != null && opt._ids && opt._ids.length) {
        if (fromId === opt._ids[0]) {
          optApp = { metres: 0, interruptions: 0, line: [] };
        } else {
          const ap = run(APPROACH_WASM, { from_id: fromId, to: opt._ids[0] });
          if (idx === 0) trace.push({ title: 'Approach route via SHORTEST 1 [:RUN|CROSS]', cypher: APPROACH_WASM, ms: ap.ms });
          if (ap.rows.length) optApp = ap.rows[0];
        }
      }
      opt.approach = optApp;

      const sample = opt._ids.filter((_, i) => i % Math.max(1, Math.floor(opt._ids.length / 20)) === 0);
      const am = run(AMENITIES, { ids: sample });
      if (idx === 0) trace.push({ title: 'Nearest drinking water, toilets & tram stop', cypher: AMENITIES, ms: am.ms });
      let optAm = {};
      if (am.rows.length) {
        const a = am.rows[0];
        optAm = {
          water_m: a.water ? a.water.m : null,
          water: a.water,
          toilets_m: a.toilets ? a.toilets.m : null,
          toilets: a.toilets,
          tram: a.tram,
        };
      }
      opt.amenities = optAm;

      const sigSample = opt._ids.filter((_, i) => i % Math.max(1, Math.floor(opt._ids.length / 12)) === 0);
      const sigs = run(NEARBY_SIGNALS, { ids: sigSample });
      if (idx === 0) trace.push({ title: 'Traffic lights within 250 m avoided by [:RUN]', cypher: NEARBY_SIGNALS, ms: sigs.ms });
      opt.comparison = {
        type: 'avoided_signals',
        traffic_lights: sigs.rows.length,
        signal_points: sigs.rows.map((s) => [s.lat, s.lon]),
      };
    }
    approach = options[0].approach;
    amenities = options[0].amenities;
    comparison = options[0].comparison;
    if (approach && approach.metres > 0) {
      evidence.push(`${Math.round(approach.metres)} m approach (${approach.interruptions} crossings)`);
    }
    if (amenities.water) {
      evidence.push(`drinking water ${amenities.water.m} m away`);
      hops.push({ rel: `AT (${amenities.water.m} m)`, node: 'Water', label: 'amenity' });
    }
    if (amenities.toilets) evidence.push(`public toilets ${amenities.toilets.m} m away`);
    if (amenities.tram) {
      evidence.push(`tram stop ${amenities.tram.name} ${amenities.tram.m} m away`);
      hops.push({ rel: `AT (${amenities.tram.m} m)`, node: `Tram ${amenities.tram.name}`, label: 'amenity' });
    }
    workout = buildWorkoutSummary(kind, options[0], approach, reps);
  }

  let tracks = [];
  if (wants_tracks && lat != null && lon != null) {
    const tr = run(TRACKS_AROUND, { lat, lon, radius: 2500 });
    trace.push({ title: 'Nearby athletics tracks via (:Track)', cypher: TRACKS_AROUND, ms: tr.ms });
    tracks = tr.rows;
  }

  const cleanOptions = options.map(({ _ids, ...o }) => o);
  return {
    kind,
    spot: spotName,
    from: { lat, lon },
    main: cleanOptions[0] || null,
    options: cleanOptions,
    approach,
    amenities,
    comparison,
    workout,
    tracks,
    evidence,
    graph_hops: hops,
    trace,
  };
}

function parsePaceSeconds(paceStr) {
  if (!paceStr) return null;
  const low = String(paceStr).toLowerCase().trim();
  const m = low.match(/(\d{1,2})\s*[:'m]\s*(\d{2})\b/);
  if (m) {
    const s = Number(m[1]) * 60 + Number(m[2]);
    return s >= 90 && s <= 600 ? s : null;
  }
  const m2 = low.match(/\b(\d{1,2})\b/);
  if (m2) {
    const s = Number(m2[1]) * 60;
    return s >= 90 && s <= 600 ? s : null;
  }
  return null;
}

function handleToolCall(name, args = {}) {
  if (name === 'get_runner_profile') return { result: getRunnerProfile(), memory: getRunnerProfile() };
  if (name === 'remember_preference') {
    const r = setPreference(args.key, args.value, args.note || '');
    return { result: r, memory: getRunnerProfile() };
  }
  if (name === 'avoid_place') {
    const r = avoidPlace(args.name, args.reason || '');
    return { result: r, memory: getRunnerProfile() };
  }
  if (name === 'save_workout') {
    const r = saveWorkout(args.where, args.kind, args.length_m, args.summary);
    return { result: r, memory: getRunnerProfile() };
  }
  if (name === 'find_place') {
    const f = findPlaces(normalizeBareCityWhere(args.query || ''));
    return { result: f.rows };
  }
  if (name === 'find_tracks') {
    const ll = parseLatLon(args.where);
    let lat = currentMeta.center[0], lon = currentMeta.center[1];
    if (ll) {
      lat = ll[0]; lon = ll[1];
    } else if (args.where) {
      const f = findPlaces(normalizeBareCityWhere(args.where));
      if (!f.rows.length) {
        return {
          result: {
            error: `No place matches "${args.where}" in this browser zone.`,
            hint: 'Call find_place first to resolve a valid place in the active zone.',
          },
        };
      }
      lat = f.rows[0].lat; lon = f.rows[0].lon;
    }
    const tr = run(TRACKS_AROUND, { lat, lon, radius: Number(args.radius_m || 2500) });
    return { result: { tracks: tr.rows }, tracks: tr.rows };
  }
  if (name === 'plan_session') {
    const prefs = (getRunnerProfile().preferences) || {};
    const lit = args.lit_priority !== undefined && args.lit_priority !== null
      ? Boolean(args.lit_priority)
      : String(prefs.lit_priority || '').toLowerCase() === 'true';
    const surf = args.surface && ['any', 'paved', 'soft'].includes(args.surface)
      ? args.surface
      : (['paved', 'soft'].includes(prefs.surface) ? prefs.surface : 'any');
    const kind = args.kind || 'intervals';
    let lengthM = Number(args.length_m || (kind === 'long' ? 2500 : 900));
    if (kind === 'intervals' && Number(args.duration_min) > 0 && args.pace_per_km) {
      const paceS = parsePaceSeconds(args.pace_per_km);
      if (paceS) lengthM = Math.max(200, Math.min(3000, Math.round((Number(args.duration_min) * 60 * 1000) / paceS)));
    }
    const plan = answer({
      where: args.where,
      kind,
      length: lengthM,
      lit_priority: lit,
      surface: surf,
      reps: Number(args.reps || 0) || null,
    });
    const compact = {
      kind: plan.kind,
      evidence: plan.evidence,
      main: plan.main ? { metres: plan.main.metres, ele_range: plan.main.ele_range, gain: plan.main.gain, grade: plan.main.grade, carfree: plan.main.carfree, traffic_lights: plan.main.traffic_lights, interruptions: plan.main.interruptions } : null,
      amenities: plan.amenities,
      avoided_traffic_lights: plan.comparison ? plan.comparison.traffic_lights : 0,
      workout: plan.workout ? { label: plan.workout.label, total_m: plan.workout.total_m } : null,
      error: plan.error,
    };
    return { result: compact, plan: plan.error ? null : plan };
  }
  if (name === 'simulate_nonstop_crossing') {
    const sim = simulateNonstopCrossing(null, Number(args.top_n || 1));
    const compact = {
      summary: sim.summary,
      merged_components: sim.merged_components,
      signals_removed: sim.signals_removed.map(({ unlocked_line, ...rest }) => rest),
      transaction: { ...sim.transaction, cypher: undefined },
    };
    return { result: compact, simulation: sim };
  }
  throw new Error(`Unknown tool: ${name}`);
}

const WRITE_CYPHER_RE = /\b(?:CREATE|MERGE|DELETE|DETACH|SET|REMOVE|DROP|ALTER|LOAD|COPY|FOREACH|GRANT|REVOKE|DENY|INSTALL|UNINSTALL)\b/i;

function validateReadonlyCypher(query) {
  const text = String(query || '').trim();
  if (!text) throw new Error('Cypher query cannot be empty.');
  if (text.length > 4000) throw new Error('Cypher query exceeds maximum length (4000 characters).');
  const scrubbed = text
    .replace(/\/\/[^\n]*/g, ' ')
    .replace(/\/\*[\s\S]*?\*\//g, ' ')
    .replace(/'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*"/g, "''");
  if (scrubbed.replace(/;\s*$/, '').includes(';')) {
    throw new Error('Only a single read-only Cypher statement is allowed.');
  }
  const m = scrubbed.match(WRITE_CYPHER_RE);
  if (m) throw new Error(`Write/DDL keyword '${m[0].toUpperCase()}' is not allowed in the read-only Cypher console.`);
  return text.replace(/[;\s]+$/, '');
}

function runReadonlyCypher(query, target = 'city', maxRows = 50) {
  const cleaned = validateReadonlyCypher(query);
  const res = target === 'memory' ? runMem(cleaned) : run(cleaned);
  const truncated = res.rows.length > maxRows;
  const rows = res.rows.slice(0, maxRows);
  const columns = rows.length ? Object.keys(rows[0]) : [];
  return {
    columns,
    rows,
    row_count: rows.length,
    total_returned: res.rows.length,
    truncated,
    ms: res.ms,
    target,
    store: target === 'memory' ? `browser:${memoryBackend}` : `browser:${currentZone}`,
  };
}

function graphXray(nBlocks = 6, nBottlenecks = 6) {
  const t0 = performance.now();
  const stats = run('MATCH (b:Block) RETURN count(b) AS total_blocks, round(sum(b.m) / 1000.0, 1) AS total_km').rows[0] || { total_blocks: 0, total_km: 0 };
  const sigLinks = run('MATCH (:Block)-[l:LINK {signal: true}]->(:Block) RETURN count(l) AS n').rows[0] || { n: 0 };
  const bottleneckCypher = `MATCH (a:Block)-[l:LINK {signal: true}]->(b:Block)
WHERE a.m >= 250 AND b.m >= 250
WITH a, b, l, a.m + b.m AS merged_m, CASE WHEN a.m < b.m THEN a.m ELSE b.m END AS smaller_m
ORDER BY smaller_m * 2 + merged_m DESC LIMIT 20
RETURN a.id AS a_id, round(a.m) AS a_m, b.id AS b_id, round(b.m) AS b_m,
       round(merged_m) AS merged_m, l.ways AS ways, l.lat AS lat, l.lon AS lon`;
  const rawBn = run(bottleneckCypher).rows;
  const bottlenecks = [];
  for (const r of rawBn) {
    if (r.lat == null || r.lon == null) continue;
    if (bottlenecks.some((prev) => haversineM(r.lat, r.lon, prev.lat, prev.lon) < 120)) continue;
    const near = run(
      'WITH point({latitude: $lat, longitude: $lon}) AS c MATCH (p:Place) WHERE point.distance(p.loc, c) < 1000 RETURN p.name AS name, round(point.distance(p.loc, c)) AS m ORDER BY m LIMIT 1',
      { lat: r.lat, lon: r.lon },
    ).rows;
    bottlenecks.push({
      rank: bottlenecks.length + 1,
      a_id: Number(r.a_id),
      a_m: Number(r.a_m),
      b_id: Number(r.b_id),
      b_m: Number(r.b_m),
      merged_m: Number(r.merged_m),
      ways: Number(r.ways || 1),
      lat: Number(r.lat),
      lon: Number(r.lon),
      near_place: near[0] ? near[0].name : null,
      label: near[0] ? near[0].name : `Blocks #${r.a_id} + #${r.b_id}`,
    });
    if (bottlenecks.length >= nBottlenecks) break;
  }

  const rawBlocks = run(
    'MATCH (b:Block) WHERE b.m >= 300 RETURN b.id AS id, round(b.m) AS m, round(b.carfree_m) AS carfree_m, round(b.lit_m) AS lit_m, b.loc.latitude AS lat, b.loc.longitude AS lon ORDER BY b.m DESC LIMIT $n',
    { n: nBlocks },
  ).rows;
  const blocks = rawBlocks.map((b) => {
    const segs = run(
      'MATCH (x:Junction {block: $bid})-[:RUN]->(y:Junction {block: $bid}) RETURN [[x.loc.latitude, x.loc.longitude], [y.loc.latitude, y.loc.longitude]] AS seg LIMIT 450',
      { bid: b.id },
    ).rows.map((s) => s.seg);
    let near = run(
      'MATCH (j:Junction {block: $bid})-[:IN_PLACE]->(p:Place) RETURN p.name AS name, count(j) AS n ORDER BY n DESC LIMIT 1',
      { bid: b.id },
    ).rows;
    if (!near.length) {
      near = run(
        'WITH point({latitude: $lat, longitude: $lon}) AS c MATCH (p:Place) WHERE point.distance(p.loc, c) < 1500 RETURN p.name AS name, round(point.distance(p.loc, c)) AS m ORDER BY m LIMIT 1',
        { lat: b.lat, lon: b.lon },
      ).rows;
    }
    return {
      id: Number(b.id),
      m: Number(b.m),
      carfree_pct: Math.round(100 * Number(b.carfree_m) / Math.max(1, Number(b.m))),
      lit_pct: Math.round(100 * Number(b.lit_m) / Math.max(1, Number(b.m))),
      lat: Number(b.lat),
      lon: Number(b.lon),
      place: near[0] ? near[0].name : `Block #${b.id}`,
      segments: segs,
    };
  });

  return {
    blocks,
    bottlenecks,
    summary: {
      total_blocks: Number(stats.total_blocks || 0),
      total_uninterrupted_km: Number(stats.total_km || 0),
      signal_links: Number(sigLinks.n || 0),
      top_merged_km: bottlenecks.length ? Math.round(bottlenecks[0].merged_m / 100) / 10 : 0,
    },
    cypher: bottleneckCypher,
    ms: Math.round((performance.now() - t0) * 10) / 10,
  };
}

function simulateNonstopCrossing(rawPairs = null, topN = 1) {
  const tStart = performance.now();
  let pairs = [];
  if (Array.isArray(rawPairs) && rawPairs.length) {
    const seen = new Set();
    for (const p of rawPairs.slice(0, 6)) {
      if (!Array.isArray(p) || p.length !== 2) continue;
      const a = Math.min(Number(p[0]), Number(p[1]));
      const b = Math.max(Number(p[0]), Number(p[1]));
      if (!Number.isFinite(a) || !Number.isFinite(b) || a === b) continue;
      const key = `${a}:${b}`;
      if (!seen.has(key)) {
        seen.add(key);
        pairs.push([a, b]);
      }
    }
  } else {
    const count = Math.max(1, Math.min(6, Number(topN || 1)));
    const xr = graphXray(0, count);
    pairs = xr.bottlenecks.map((b) => [b.a_id, b.b_id]);
  }
  if (!pairs.length) throw new Error('No matching signal-split block pairs found to simulate.');

  const items = [];
  for (const [aId, bId] of pairs) {
    const lr = run(
      'MATCH (a:Block {id: $a})-[l:LINK {signal: true}]-(b:Block {id: $b}) ' +
      'RETURN a.id AS a_id, round(a.m) AS a_m, b.id AS b_id, round(b.m) AS b_m, ' +
      'l.lat AS lat, l.lon AS lon, l.mid_id AS mid_id, l.ja_id AS ja_id, l.jb_id AS jb_id, l.len1 AS len1, l.len2 AS len2 LIMIT 1',
      { a: aId, b: bId },
    ).rows[0];
    if (!lr || lr.mid_id == null || lr.ja_id == null || lr.jb_id == null) continue;
    const near = run(
      'WITH point({latitude: $lat, longitude: $lon}) AS c ' +
      'MATCH (p:Place) WHERE point.distance(p.loc, c) < 1000 ' +
      'RETURN p.name AS name, round(point.distance(p.loc, c)) AS m ORDER BY m LIMIT 1',
      { lat: lr.lat, lon: lr.lon },
    ).rows;
    const nearPlace = near[0] ? near[0].name : null;
    items.push({
      a_id: Number(lr.a_id),
      a_m: Number(lr.a_m),
      b_id: Number(lr.b_id),
      b_m: Number(lr.b_m),
      lat: Number(lr.lat),
      lon: Number(lr.lon),
      mid_id: Number(lr.mid_id),
      ja_id: Number(lr.ja_id),
      jb_id: Number(lr.jb_id),
      len1: Number(lr.len1 || 15),
      len2: Number(lr.len2 || 15),
      near_place: nearPlace,
      label: nearPlace || `Blocks #${lr.a_id} + #${lr.b_id}`,
    });
  }
  if (!items.length) throw new Error('None of the selected block pairs have an active traffic-light link.');

  const blockIds = [...new Set(items.flatMap((it) => [it.a_id, it.b_id]))].sort((x, y) => x - y);
  const blockPlaces = new Map();
  for (const bid of blockIds) {
    let pl = run('MATCH (j:Junction {block: $bid})-[:IN_PLACE]->(p:Place) RETURN p.name AS name, count(j) AS n ORDER BY n DESC LIMIT 1', { bid }).rows;
    if (!pl.length) {
      const bl = run('MATCH (b:Block {id: $bid}) RETURN b.loc.latitude AS lat, b.loc.longitude AS lon', { bid }).rows[0];
      if (bl) {
        pl = run(
          'WITH point({latitude: $lat, longitude: $lon}) AS c MATCH (p:Place) WHERE point.distance(p.loc, c) < 1500 RETURN p.name AS name, round(point.distance(p.loc, c)) AS m ORDER BY m LIMIT 1',
          { lat: bl.lat, lon: bl.lon },
        ).rows;
      }
    }
    blockPlaces.set(bid, pl[0] ? pl[0].name : `Block #${bid}`);
  }

  let linkEdgesUpdated = 0;
  let junctionsCleared = 0;
  let runEdgesAdded = 0;
  let mergedComponents = [];
  const simEntries = [];
  const tTx = performance.now();

  // Execute the What-If directly on the active Relate WASM 1.6.0 graph via ADR-0028 explicit begin()/rollback().
  db.begin();
  try {
    for (const it of items) {
      const lres = run(
        'MATCH (a:Block {id: $a})-[l:LINK {signal: true}]-(b:Block {id: $b}) ' +
        'SET l.signal = false, l.simulated = true ' +
        'CREATE (a)-[:SIM_MERGED]->(b) RETURN count(l) AS flipped',
        { a: it.a_id, b: it.b_id },
      ).rows[0];
      linkEdgesUpdated += Number((lres && lres.flipped) || 0);

      // A plain crossing still counts as a stop, so a nonstop crossing (footbridge, underpass) clears the stop too.
      const bres = run(
        'MATCH (ja:Junction {id: $ja}), (mid:Junction {id: $mid}), (jb:Junction {id: $jb}) ' +
        'SET mid.signal = false, mid.stop = false ' +
        'CREATE (ja)-[:RUN {len: $len1, tier: 1, lit: "yes", ground: "paved", simulated: true}]->(mid) ' +
        'CREATE (mid)-[:RUN {len: $len2, tier: 1, lit: "yes", ground: "paved", simulated: true}]->(jb) ' +
        'RETURN 1 AS mids, 2 AS added',
        { ja: it.ja_id, mid: it.mid_id, jb: it.jb_id, len1: it.len1, len2: it.len2 },
      ).rows[0];
      if (bres) {
        junctionsCleared += Number(bres.mids || 0);
        runEdgesAdded += Number(bres.added || 0);
      }
    }

    const compRows = run(
      'UNWIND $ids AS bid MATCH (start:Block {id: bid}) ' +
      'OPTIONAL MATCH (start)-[:SIM_MERGED*0..20]-(reach:Block) ' +
      'WITH start, collect(DISTINCT reach) AS bs ' +
      'RETURN [b IN bs | {id: b.id, m: round(b.m)}] AS members',
      { ids: blockIds },
    ).rows;
    const seenComps = new Set();
    for (const cr of compRows) {
      const members = (cr.members || []).slice().sort((x, y) => Number(x.id) - Number(y.id));
      const key = members.map((m) => Number(m.id)).join(',');
      if (!key || seenComps.has(key)) continue;
      seenComps.add(key);
      const afterM = members.reduce((s, m) => s + Number(m.m), 0);
      const beforeMaxM = members.reduce((mx, m) => Math.max(mx, Number(m.m)), 0);
      const largest = members.reduce((best, m) => (Number(m.m) > Number(best.m) ? m : best), members[0]);
      mergedComponents.push({
        block_ids: members.map((m) => Number(m.id)),
        block_count: members.length,
        before_max_m: beforeMaxM,
        after_merged_m: afterM,
        gained_m: afterM - beforeMaxM,
        label: blockPlaces.get(Number(largest.id)) || `Block #${largest.id}`,
      });
    }
    mergedComponents.sort((x, y) => y.after_merged_m - x.after_merged_m);

    for (const it of items) {
      const candA = run(
        'MATCH (ja:Junction {id: $ja}), (fa:Junction {block: $a}) ' +
        'WHERE point.distance(fa.loc, ja.loc) >= 80 AND point.distance(fa.loc, ja.loc) <= 850 ' +
        'RETURN fa.id AS id ORDER BY abs(point.distance(fa.loc, ja.loc) - 420) ASC LIMIT 5',
        { ja: it.ja_id, a: it.a_id },
      ).rows.map((r) => r.id);
      if (!candA.length) candA.push(it.ja_id);
      const candB = run(
        'MATCH (jb:Junction {id: $jb}), (fb:Junction {block: $b}) ' +
        'WHERE point.distance(fb.loc, jb.loc) >= 80 AND point.distance(fb.loc, jb.loc) <= 850 ' +
        'RETURN fb.id AS id ORDER BY abs(point.distance(fb.loc, jb.loc) - 420) ASC LIMIT 5',
        { jb: it.jb_id, b: it.b_id },
      ).rows.map((r) => r.id);
      if (!candB.length) candB.push(it.jb_id);

      let unlocked = null;
      for (const faId of candA) {
        for (const fbId of candB) {
          const row = run(
            'MATCH (fa:Junction {id: $fa}), (fb:Junction {id: $fb}) ' +
            'OPTIONAL MATCH p = SHORTEST 1 (fa)-[:RUN]-+(fb) ' +
            'RETURN CASE WHEN p IS NULL THEN null ELSE length(p) END AS hops, ' +
            'CASE WHEN p IS NULL THEN null ELSE round(reduce(s = 0.0, r IN relationships(p) | s + r.len)) END AS metres, ' +
            'CASE WHEN p IS NULL THEN null ELSE size([n IN nodes(p) WHERE n.signal]) END AS signals, ' +
            'CASE WHEN p IS NULL THEN [] ELSE [n IN nodes(p) | [n.loc.latitude, n.loc.longitude]] END AS line',
            { fa: faId, fb: fbId },
          ).rows[0];
          if (row && row.hops != null) {
            unlocked = {
              fa_id: faId,
              fb_id: fbId,
              hops: Number(row.hops),
              metres: Number(row.metres),
              signals: Number(row.signals),
              line: row.line || [],
            };
            break;
          }
        }
        if (unlocked) break;
      }
      simEntries.push({ it, unlocked });
    }
  } finally {
    db.rollback();
  }
  const txMs = Math.round((performance.now() - tTx) * 10) / 10;

  const remRun = Number((run('MATCH ()-[r:RUN {simulated: true}]-() RETURN count(r) AS c').rows[0] || {}).c || 0);
  const remMerge = Number((run('MATCH ()-[r:SIM_MERGED]-() RETURN count(r) AS c').rows[0] || {}).c || 0);

  const signalsRemoved = simEntries.map(({ it, unlocked }) => {
    let beforeNonstopM = null;
    let beforeDetourM = null;
    let detourSavedM = 0;
    if (unlocked) {
      const bRun = run(
        'MATCH (fa:Junction {id: $fa}), (fb:Junction {id: $fb}) ' +
        'OPTIONAL MATCH p = SHORTEST 1 (fa)-[:RUN]-+(fb) ' +
        'RETURN CASE WHEN p IS NULL THEN null ELSE round(reduce(s = 0.0, r IN relationships(p) | s + r.len)) END AS m',
        { fa: unlocked.fa_id, fb: unlocked.fb_id },
      ).rows[0];
      if (bRun && bRun.m != null) beforeNonstopM = Number(bRun.m);
      const bRc = run(
        'MATCH (fa:Junction {id: $fa}), (fb:Junction {id: $fb}) ' +
        'OPTIONAL MATCH p = SHORTEST 1 (fa)-[:RUN|CROSS]-+(fb) ' +
        'RETURN CASE WHEN p IS NULL THEN null ELSE round(reduce(s = 0.0, r IN relationships(p) | s + r.len)) END AS m',
        { fa: unlocked.fa_id, fb: unlocked.fb_id },
      ).rows[0];
      if (bRc && bRc.m != null) {
        beforeDetourM = Number(bRc.m);
        detourSavedM = Math.max(0, beforeDetourM - unlocked.metres);
      }
    }
    return {
      a_id: it.a_id,
      a_m: it.a_m,
      b_id: it.b_id,
      b_m: it.b_m,
      lat: it.lat,
      lon: it.lon,
      street: null,
      near_place: it.near_place,
      label: it.label,
      before_nonstop_m: beforeNonstopM,
      after_nonstop_m: unlocked ? unlocked.metres : null,
      after_hops: unlocked ? unlocked.hops : null,
      after_signals: unlocked ? unlocked.signals : null,
      before_detour_m: beforeDetourM,
      detour_saved_m: detourSavedM,
      before_shortest_m: null,
      before_shortest_signals: null,
      unlocked_line: unlocked ? unlocked.line : [],
    };
  });

  const largestBeforeM = mergedComponents.reduce((mx, c) => Math.max(mx, c.before_max_m), 0);
  const largestAfterM = mergedComponents.reduce((mx, c) => Math.max(mx, c.after_merged_m), 0);
  const totalGainedM = mergedComponents.reduce((s, c) => s + c.gained_m, 0);
  const blocksMerged = mergedComponents.reduce((s, c) => s + c.block_count, 0);
  const f = items[0];
  const txCypher =
    `// Executed in-tab inside Relate WASM 1.6.0 db.begin() ... db.rollback()\n` +
    `MATCH (a:Block {id: ${f.a_id}})-[l:LINK {signal: true}]-(b:Block {id: ${f.b_id}})\n` +
    `SET l.signal = false, l.simulated = true\n` +
    `CREATE (a)-[:SIM_MERGED]->(b);\n` +
    `MATCH (ja:Junction {id: ${f.ja_id}}), (mid:Junction {id: ${f.mid_id}}), (jb:Junction {id: ${f.jb_id}})\n` +
    `SET mid.signal = false, mid.stop = false\n` +
    `CREATE (ja)-[:RUN {len: ${f.len1}, simulated: true}]->(mid)-[:RUN {len: ${f.len2}, simulated: true}]->(jb);\n` +
    `MATCH p = SHORTEST 1 (fa:Junction)-[:RUN]-+(fb:Junction)\n` +
    `RETURN length(p) AS hops, round(reduce(s = 0.0, r IN relationships(p) | s + r.len)) AS metres;\n` +
    `// db.rollback() -> verified 0 simulated edges remain`;

  return {
    signals_removed: signalsRemoved,
    merged_components: mergedComponents,
    summary: {
      signals_simulated: signalsRemoved.length,
      blocks_merged: blocksMerged,
      largest_before_m: largestBeforeM,
      largest_after_m: largestAfterM,
      total_gained_m: totalGainedM,
      routes_unlocked: signalsRemoved.filter((s) => s.after_nonstop_m != null).length,
    },
    transaction: {
      engine: 'Relate WASM 1.6.0 explicit transaction (db.begin -> db.rollback)',
      junctions_cleared: junctionsCleared,
      run_edges_added: runEdgesAdded,
      link_edges_updated: linkEdgesUpdated,
      rolled_back: true,
      remaining_simulated_edges: remRun + remMerge,
      tx_ms: txMs,
      total_ms: Math.round((performance.now() - tStart) * 10) / 10,
      cypher: txCypher,
    },
  };
}

onmessage = (e) => {
  const msg = e.data || {};
  if (msg.cmd === 'load_zone') {
    boot(msg.zone, msg.memory).catch((err) => postMessage({ type: 'fatal', error: String(err.message || err) }));
    return;
  }
  if (msg.cmd === 'clear_memory') {
    postMessage({ type: 'memory', memory: clearMemory() });
    return;
  }
  if (msg.cmd === 'xray') {
    try {
      postMessage({ type: 'xray_result', reqId: msg.reqId, data: graphXray() });
    } catch (err) {
      if (isWasmTrap(err)) {
        postMessage({ type: 'fatal', error: `Relate WASM trap: ${err.message || err}. Reload the page to reset.` });
        return;
      }
      postMessage({ type: 'xray_result', reqId: msg.reqId, error: String(err.message || err) });
    }
    return;
  }
  if (msg.cmd === 'simulate') {
    try {
      postMessage({ type: 'simulate_result', reqId: msg.reqId, data: simulateNonstopCrossing(msg.pairs || null, msg.top_n || 1) });
    } catch (err) {
      if (isWasmTrap(err)) {
        postMessage({ type: 'fatal', error: `Relate WASM trap: ${err.message || err}. Reload the page to reset.` });
        return;
      }
      postMessage({ type: 'simulate_result', reqId: msg.reqId, error: String(err.message || err) });
    }
    return;
  }
  if (msg.cmd === 'cypher') {
    try {
      postMessage({ type: 'cypher_result', reqId: msg.reqId, data: runReadonlyCypher(msg.query, msg.target || 'city') });
    } catch (err) {
      if (isWasmTrap(err)) {
        postMessage({ type: 'fatal', error: `Relate WASM trap: ${err.message || err}. Reload the page to reset.` });
        return;
      }
      postMessage({ type: 'cypher_result', reqId: msg.reqId, error: String(err.message || err) });
    }
    return;
  }
  if (msg.cmd === 'tool') {
    try {
      const out = handleToolCall(msg.name, msg.args);
      postMessage({ type: 'tool_result', reqId: msg.reqId, ...out });
    } catch (err) {
      if (isWasmTrap(err)) {
        postMessage({ type: 'fatal', error: `Relate WASM trap: ${err.message || err}. Reload the page to reset.` });
        return;
      }
      postMessage({ type: 'tool_result', reqId: msg.reqId, error: String(err.message || err) });
    }
    return;
  }
  try {
    postMessage({ type: 'answer', plan: answer(msg), memory: getRunnerProfile() });
  } catch (err) {
    if (isWasmTrap(err)) {
      postMessage({ type: 'fatal', error: `Relate WASM trap: ${err.message || err}. Reload the page to reset.` });
      return;
    }
    postMessage({ type: 'answer', error: String(err.message || err) });
  }
};
