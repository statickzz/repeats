"""Thread-safe warm connection pool for Relate stores.

A relate.Connection handle is bound strictly to the OS thread that opened it.
StoreWorker owns a dedicated thread + work queue per .rl store, opening the
file once and closing it cleanly on the exact same thread before process exit.
"""
from __future__ import annotations

import asyncio
import atexit
import queue
import threading
from concurrent.futures import Future
from pathlib import Path
from typing import Callable, TypeVar

from .planner import Planner

T = TypeVar("T")
_STOP = object()


class StoreWorker:
    def __init__(self, store_path: str):
        self.store_path = str(Path(store_path).resolve())
        self._q: queue.Queue = queue.Queue()
        self._closed = False
        ready: Future[None] = Future()
        self._thread = threading.Thread(target=self._loop, args=(ready,), name="relate-store", daemon=True)
        self._thread.start()
        ready.result()

    def _loop(self, ready: Future[None]) -> None:
        planner: Planner | None = None
        try:
            planner = Planner(self.store_path)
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
                        fut.set_result(fn(planner))
                    except Exception as exc:
                        fut.set_exception(exc)
        finally:
            if planner is not None:
                planner.close()

    def run(self, fn: Callable[[Planner], T]) -> T:
        if self._closed:
            raise RuntimeError(f"StoreWorker for {self.store_path} is closed")
        fut: Future[T] = Future()
        self._q.put((fn, fut))
        return fut.result()

    async def arun(self, fn: Callable[[Planner], T]) -> T:
        if self._closed:
            raise RuntimeError(f"StoreWorker for {self.store_path} is closed")
        fut: Future[T] = Future()
        self._q.put((fn, fut))
        return await asyncio.wrap_future(fut)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._q.put(_STOP)
        self._thread.join(timeout=5)


_POOL_LOCK = threading.Lock()
_POOL: dict[str, StoreWorker] = {}


def get_store_worker(store_path: str) -> StoreWorker:
    resolved = str(Path(store_path).resolve())
    with _POOL_LOCK:
        worker = _POOL.get(resolved)
        if worker is None or worker._closed:
            worker = StoreWorker(resolved)
            _POOL[resolved] = worker
        return worker


def close_all_workers() -> None:
    with _POOL_LOCK:
        workers = list(_POOL.values())
        _POOL.clear()
    for w in workers:
        w.close()


atexit.register(close_all_workers)
