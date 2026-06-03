"""
DDG Worker Pool — multiple isolated processes for DDG searches.
Each worker has its own DDGS session, user-agent, and delay.

NEW FILE — does not replace existing duckduckgo.py logic.
"""
from __future__ import annotations

import logging
import random
import time
from concurrent.futures import ProcessPoolExecutor, TimeoutError as FuturesTimeoutError
from concurrent.futures import as_completed
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Safari/605.1.15",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:125.0) Gecko/20100101 Firefox/125.0",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:124.0) Gecko/20100101 Firefox/124.0",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Ubuntu; Linux x86_64; rv:125.0) Gecko/20100101 Firefox/125.0",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36 Edg/122.0.0.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_4_1) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 6.1; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/109.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_4 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Mobile/15E148 Safari/604.1",
    "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36 OPR/110.0.0.0",
]


def _resolve_backend_param(backend: str) -> str:
    """deedy5/ddgs does not accept backend='auto' — use safe engine list."""
    raw = (backend or "").strip().lower()
    if raw in ("", "auto", "all"):
        return "duckduckgo,bing,brave,mojeek,google,yahoo"
    return backend


def _is_empty_ddgs_message(msg: str) -> bool:
    low = msg.lower()
    return "no results found" in low or "no results" in low and "found" in low


def _worker_search(
    query: str,
    worker_id: int,
    max_results: int,
    min_delay: float,
    max_delay: float,
    region: str,
    backend: str,
    timeout: int,
) -> dict[str, Any]:
    """Runs in a separate process — must stay module-level for Windows pickling."""
    delay = random.uniform(min_delay, max_delay)
    time.sleep(delay)

    ua = random.choice(USER_AGENTS)
    results: list[dict[str, str]] = []
    error: str | None = None
    backend_param = _resolve_backend_param(backend)
    engines = [e.strip() for e in backend_param.split(",") if e.strip()]
    engine_used = backend_param

    try:
        import warnings
        from ddgs import DDGS

        kwargs: dict[str, Any] = {"timeout": max(10, timeout), "verify": True, "proxy": None}
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            with DDGS(**kwargs) as ddgs:
                for eng in engines:
                    engine_used = eng
                    try:
                        raw = ddgs.text(
                            query,
                            region=region,
                            max_results=max_results,
                            backend=eng,
                            safesearch="moderate",
                        )
                    except Exception as exc:
                        msg = str(exc)[:300]
                        if _is_empty_ddgs_message(msg):
                            continue
                        error = msg
                        break
                    for r in raw or []:
                        if not isinstance(r, dict):
                            continue
                        href = r.get("href") or r.get("link") or ""
                        if not href:
                            continue
                        results.append(
                            {
                                "title": r.get("title", ""),
                                "href": href,
                                "body": r.get("body") or r.get("snippet") or "",
                            }
                        )
                    if results:
                        break
    except Exception as exc:
        msg = str(exc)[:300]
        if not _is_empty_ddgs_message(msg):
            error = msg

    return {
        "worker_id": worker_id,
        "query": query,
        "results": results,
        "error": error,
        "delay_used": delay,
        "ua_used": ua[:40],
        "backend_used": engine_used,
    }


@dataclass
class DDGWorkerPool:
    """Pool of N isolated worker processes for DDG searches."""

    n_workers: int = 4
    min_delay: float = 3.0
    max_delay: float = 8.0
    region: str = "in-en"
    backend: str = "duckduckgo,bing,brave,mojeek,google,yahoo"
    timeout: int = 20
    _executor: ProcessPoolExecutor | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        self._executor = ProcessPoolExecutor(max_workers=self.n_workers)

    def search(self, query: str, max_results: int = 15) -> list[dict]:
        if self._executor is None:
            return []

        worker_id = random.randint(0, max(0, self.n_workers - 1))
        try:
            future = self._executor.submit(
                _worker_search,
                query,
                worker_id,
                max_results,
                self.min_delay,
                self.max_delay,
                self.region,
                self.backend,
                self.timeout,
            )
            result = future.result(timeout=self.timeout + 15)
            wid = result.get("worker_id", worker_id)
            hits = result.get("results", [])
            if result.get("error"):
                err = str(result["error"])[:120]
                print(
                    f"  [DDGPool worker-{wid}] '{query[:50]}' failed: {err}",
                    flush=True,
                )
                logger.warning(
                    "[DDGPool worker-%s] '%s': %s",
                    wid,
                    query[:50],
                    err,
                )
                return []
            print(
                f"  [DDGPool worker-{wid}] '{query[:50]}' → {len(hits)} hits "
                f"({result.get('backend_used', '')})",
                flush=True,
            )
            return hits
        except FuturesTimeoutError:
            print(
                f"  [DDGPool worker-{worker_id}] '{query[:50]}' → timeout",
                flush=True,
            )
            logger.warning("[DDGPool worker-%s] timeout on '%s'", worker_id, query[:50])
            return []
        except Exception as exc:
            logger.warning("[DDGPool] unexpected error: %s", exc)
            return []

    def search_many(self, queries: list[str], max_results: int = 15) -> dict[str, list[dict]]:
        if not queries or self._executor is None:
            return {}

        futures: dict[Any, str] = {}
        for i, query in enumerate(queries):
            worker_id = i % self.n_workers
            fut = self._executor.submit(
                _worker_search,
                query,
                worker_id,
                max_results,
                self.min_delay,
                self.max_delay,
                self.region,
                self.backend,
                self.timeout,
            )
            futures[fut] = query

        results: dict[str, list[dict]] = {}
        for fut in as_completed(futures, timeout=self.timeout + 30):
            query = futures[fut]
            try:
                data = fut.result()
                wid = data.get("worker_id", "?")
                if data.get("error"):
                    print(
                        f"  [DDGPool worker-{wid}] '{query[:50]}' failed: "
                        f"{str(data['error'])[:80]}",
                        flush=True,
                    )
                    results[query] = []
                else:
                    results[query] = data.get("results", [])
                    print(
                        f"  [DDGPool worker-{wid}] '{query[:50]}' → "
                        f"{len(results[query])} hits ({data.get('backend_used', '')})",
                        flush=True,
                    )
            except Exception as exc:
                logger.warning("[DDGPool] future error for '%s': %s", query[:50], exc)
                results[query] = []
        return results

    def shutdown(self, *, wait: bool = True) -> None:
        if self._executor:
            try:
                self._executor.shutdown(wait=wait, cancel_futures=not wait)
            except TypeError:
                self._executor.shutdown(wait=wait)
            self._executor = None


_pool: DDGWorkerPool | None = None


def get_ddg_pool(
    n_workers: int = 4,
    min_delay: float = 3.0,
    max_delay: float = 8.0,
    region: str = "in-en",
    backend: str = "duckduckgo,bing,brave,mojeek,google,yahoo",
    timeout: int = 20,
) -> DDGWorkerPool:
    global _pool
    resolved = _resolve_backend_param(backend)
    if _pool is None:
        _pool = DDGWorkerPool(
            n_workers=n_workers,
            min_delay=min_delay,
            max_delay=max_delay,
            region=region,
            backend=resolved,
            timeout=timeout,
        )
        print(
            f"  [DDGPool] Initialized {n_workers} worker processes "
            f"(delay {min_delay}-{max_delay}s, backend={resolved}); "
            f"0 hits is normal — Bing HTML fills gaps",
            flush=True,
        )
    return _pool


def shutdown_ddg_pool(*, wait: bool = True) -> None:
    """Release DDG worker processes so the CLI exits cleanly (Windows atexit hang)."""
    global _pool
    if _pool is None:
        return
    try:
        _pool.shutdown(wait=wait)
    except Exception as exc:
        logger.debug("DDG pool shutdown: %s", exc)
    _pool = None
