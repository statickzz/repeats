"""Persistent runner memory stored in a writable local Relate graph.

Models runner preferences, avoided places, and saved workout logs as graph
relationships so both the Gemini ADK Coach and MCP agents carry context across
sessions without any external database server.
"""
from __future__ import annotations

import asyncio
import atexit
import queue
import threading
import time
import uuid
from concurrent.futures import Future
from pathlib import Path
from typing import Callable, TypeVar

import relate

T = TypeVar("T")
_STOP = object()
DEFAULT_MEMORY_STORE = "data/runner_memory.rl"

PREFERENCE_ALIASES = {
    "night_lit_priority": "lit_priority",
    "night_priority": "lit_priority",
    "night_running": "lit_priority",
    "night": "lit_priority",
    "lit": "lit_priority",
    "lighting": "lit_priority",
    "lit_paths": "lit_priority",
    "preferred_surface": "surface",
    "ground": "surface",
    "terrain": "surface",
    "pace": "target_pace",
    "threshold_pace": "target_pace",
    "interval_pace": "target_pace",
}


def default_memory_store_for(store_path: str | None) -> str:
    """Anchor runner_memory.rl alongside the city .rl store so CWD changes (e.g. MCP hosts) stay consistent."""
    if not store_path:
        return str(Path(DEFAULT_MEMORY_STORE).resolve())
    return str(Path(store_path).resolve().parent / "runner_memory.rl")


def canonical_preference_key(key: str) -> str:
    raw = key.strip().lower().replace("-", "_").replace(" ", "_")
    return PREFERENCE_ALIASES.get(raw, raw)


class RunnerMemory:
    def __init__(self, store_path: str = DEFAULT_MEMORY_STORE):
        self.store_path = str(Path(store_path).resolve())
        Path(self.store_path).parent.mkdir(parents=True, exist_ok=True)
        self._q: queue.Queue = queue.Queue()
        self._closed = False
        ready: Future[None] = Future()
        self._thread = threading.Thread(target=self._loop, args=(ready,), name="relate-memory", daemon=True)
        self._thread.start()
        ready.result()

    def _loop(self, ready: Future[None]) -> None:
        conn = None
        try:
            conn = relate.connect(self.store_path)
            conn.execute("CREATE CONSTRAINT runner_id IF NOT EXISTS FOR (r:Runner) REQUIRE r.id IS UNIQUE")
            conn.execute("MERGE (:Runner {id: 'default'})")
            ready.set_result(None)
        except Exception as exc:
            ready.set_exception(exc)
            return
        try:
            while True:
                item = self._q.get()
                if item is _STOP:
                    break
                fn, fut = item
                if fut.set_running_or_notify_cancel():
                    try:
                        fut.set_result(fn(conn))
                    except Exception as exc:
                        fut.set_exception(exc)
        finally:
            if conn is not None:
                conn.close()

    def _run(self, fn: Callable[[object], T]) -> T:
        if self._closed:
            raise RuntimeError("RunnerMemory is closed")
        fut: Future[T] = Future()
        self._q.put((fn, fut))
        return fut.result()

    async def _arun(self, fn: Callable[[object], T]) -> T:
        if self._closed:
            raise RuntimeError("RunnerMemory is closed")
        fut: Future[T] = Future()
        self._q.put((fn, fut))
        return await asyncio.wrap_future(fut)

    def get_profile(self, runner_id: str = "default") -> dict:
        def _op(conn):
            prefs = [
                dict(r) for r in conn.execute(
                    "MATCH (:Runner {id: $rid})-[:PREFERS]->(p:Preference) "
                    "RETURN p.key AS key, p.value AS value, p.note AS note, p.updated_at AS updated_at "
                    "ORDER BY p.key",
                    {"rid": runner_id},
                )
            ]
            avoided = [
                dict(r) for r in conn.execute(
                    "MATCH (:Runner {id: $rid})-[:AVOIDS]->(a:AvoidedSpot) "
                    "RETURN a.name AS name, a.reason AS reason, a.updated_at AS updated_at "
                    "ORDER BY a.updated_at DESC",
                    {"rid": runner_id},
                )
            ]
            workouts = [
                dict(r) for r in conn.execute(
                    "MATCH (:Runner {id: $rid})-[:LOGGED]->(w:WorkoutLog) "
                    "RETURN w.id AS id, w.city AS city, w.place AS place, w.kind AS kind, "
                    "w.length_m AS length_m, w.summary AS summary, w.created_at AS created_at "
                    "ORDER BY w.created_at DESC LIMIT 10",
                    {"rid": runner_id},
                )
            ]
            pref_by_key: dict[str, dict] = {}
            for row in prefs:
                ck = canonical_preference_key(row["key"])
                prev = pref_by_key.get(ck)
                if prev is None:
                    pref_by_key[ck] = {**row, "key": ck, "_raw_key": row["key"]}
                else:
                    row_ts = row.get("updated_at") or 0
                    prev_ts = prev.get("updated_at") or 0
                    if row_ts > prev_ts or (row_ts == prev_ts and row["key"] == ck):
                        pref_by_key[ck] = {**row, "key": ck, "_raw_key": row["key"]}
            normalized_prefs = [
                {k: v for k, v in pref_by_key[key].items() if k != "_raw_key"}
                for key in sorted(pref_by_key)
            ]
            return {
                "runner_id": runner_id,
                "preferences": {p["key"]: p["value"] for p in normalized_prefs},
                "preference_details": normalized_prefs,
                "avoided": avoided,
                "recent_workouts": workouts,
            }

        return self._run(_op)

    def set_preference(self, key: str, value: str, note: str = "", runner_id: str = "default") -> dict:
        clean_key = canonical_preference_key(key)
        clean_val = str(value).strip()
        ts = int(time.time())
        legacy_aliases = [alias for alias, target in PREFERENCE_ALIASES.items() if target == clean_key]

        def _op(conn):
            conn.execute("MERGE (:Runner {id: $rid})", {"rid": runner_id})
            if legacy_aliases:
                conn.execute(
                    "MATCH (:Runner {id: $rid})-[:PREFERS]->(p:Preference) "
                    "WHERE p.key IN $aliases DETACH DELETE p",
                    {"rid": runner_id, "aliases": legacy_aliases},
                )
            conn.execute(
                "MATCH (r:Runner {id: $rid}) "
                "MERGE (r)-[:PREFERS]->(p:Preference {key: $key}) "
                "SET p.value = $value, p.note = $note, p.updated_at = $ts",
                {"rid": runner_id, "key": clean_key, "value": clean_val, "note": note.strip(), "ts": ts},
            )
            return {"stored": True, "key": clean_key, "value": clean_val, "note": note.strip()}

        return self._run(_op)

    def avoid_spot(self, name: str, reason: str = "", runner_id: str = "default") -> dict:
        clean_name = name.strip()
        ts = int(time.time())

        def _op(conn):
            conn.execute("MERGE (:Runner {id: $rid})", {"rid": runner_id})
            conn.execute(
                "MATCH (r:Runner {id: $rid}) "
                "MERGE (r)-[:AVOIDS]->(a:AvoidedSpot {name: $name}) "
                "SET a.reason = $reason, a.updated_at = $ts",
                {"rid": runner_id, "name": clean_name, "reason": reason.strip(), "ts": ts},
            )
            return {"avoided": True, "name": clean_name, "reason": reason.strip()}

        return self._run(_op)

    def log_workout(self, city: str, place: str, kind: str, length_m: int, summary: str,
                    runner_id: str = "default") -> dict:
        wid = uuid.uuid4().hex[:12]
        ts = int(time.time())

        def _op(conn):
            conn.execute("MERGE (:Runner {id: $rid})", {"rid": runner_id})
            conn.execute(
                "MATCH (r:Runner {id: $rid}) "
                "CREATE (r)-[:LOGGED]->(:WorkoutLog {id: $id, city: $city, place: $place, "
                "kind: $kind, length_m: $length_m, summary: $summary, created_at: $ts})",
                {
                    "rid": runner_id, "id": wid, "city": city, "place": place,
                    "kind": kind, "length_m": int(length_m), "summary": summary, "ts": ts,
                },
            )
            return {"logged": True, "id": wid, "city": city, "place": place, "kind": kind, "length_m": int(length_m)}

        return self._run(_op)

    def clear(self, runner_id: str = "default") -> dict:
        def _op(conn):
            conn.execute(
                "MATCH (:Runner {id: $rid})-[:PREFERS|AVOIDS|LOGGED]->(n) DETACH DELETE n",
                {"rid": runner_id},
            )
            return {"cleared": True}

        return self._run(_op)

    def run_readonly_cypher(self, query: str, max_rows: int = 50) -> dict:
        from .planner import _json_safe, validate_readonly_cypher

        cleaned = validate_readonly_cypher(query)

        def _op(conn):
            t0 = time.perf_counter()
            raw = [dict(r) for r in conn.execute(cleaned)]
            ms = round((time.perf_counter() - t0) * 1000, 1)
            truncated = len(raw) > max_rows
            rows = [_json_safe(r) for r in raw[:max_rows]]
            columns = list(rows[0].keys()) if rows else []
            return {
                "columns": columns,
                "rows": rows,
                "row_count": len(rows),
                "total_returned": len(raw),
                "truncated": truncated,
                "ms": ms,
            }

        return self._run(_op)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._q.put(_STOP)
        self._thread.join(timeout=5)


_MEM_LOCK = threading.Lock()
_MEM_POOL: dict[str, RunnerMemory] = {}


def get_runner_memory(store_path: str = DEFAULT_MEMORY_STORE) -> RunnerMemory:
    resolved = str(Path(store_path).resolve())
    with _MEM_LOCK:
        mem = _MEM_POOL.get(resolved)
        if mem is None or mem._closed:
            mem = RunnerMemory(resolved)
            _MEM_POOL[resolved] = mem
        return mem


def close_all_memories() -> None:
    with _MEM_LOCK:
        mems = list(_MEM_POOL.values())
        _MEM_POOL.clear()
    for m in mems:
        m.close()


atexit.register(close_all_memories)
