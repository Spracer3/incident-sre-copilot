"""Async httpx load generator targeting gateway POST /checkout at LOAD_RPS."""

from __future__ import annotations

import argparse
import asyncio
import math
import random
import time

import httpx

from common.config import get_settings

_SKUS = ("SKU-1", "SKU-2", "SKU-3", "SKU-4", "SKU-5")


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = max(0, min(len(sorted_vals) - 1, math.ceil((pct / 100.0) * len(sorted_vals)) - 1))
    return sorted_vals[idx]


def _build_payload() -> dict[str, object]:
    return {
        "user_id": f"u{random.randint(1, 200)}",
        "items": [{"sku": random.choice(_SKUS), "qty": random.randint(1, 2)}],
    }


async def _send_one(
    client: httpx.AsyncClient,
    latencies_ms: list[float],
    stats: dict[str, int],
) -> None:
    t0 = time.monotonic()
    try:
        resp = await client.post("/checkout", json=_build_payload())
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        latencies_ms.append(elapsed_ms)
        stats["total"] += 1
        if 200 <= resp.status_code < 300:
            stats["ok"] += 1
        else:
            stats["err"] += 1
    except httpx.HTTPError:
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        latencies_ms.append(elapsed_ms)
        stats["total"] += 1
        stats["err"] += 1


async def run_load(base_url: str, rps: float, duration_s: float) -> int:
    interval = 1.0 / rps
    latencies_ms: list[float] = []
    stats = {"total": 0, "ok": 0, "err": 0}
    tasks: set[asyncio.Task[None]] = set()

    start = time.monotonic()
    next_tick = start
    last_report = start

    async with httpx.AsyncClient(base_url=base_url, timeout=10.0) as client:
        while True:
            now = time.monotonic()
            if duration_s > 0 and (now - start) >= duration_s:
                break
            task = asyncio.create_task(_send_one(client, latencies_ms, stats))
            tasks.add(task)
            task.add_done_callback(tasks.discard)

            if now - last_report >= 15.0 and stats["total"] > 0:
                err_pct = 100.0 * stats["err"] / stats["total"]
                p95 = _percentile(sorted(latencies_ms), 95.0)
                print(
                    f"[+{now - start:5.1f}s] total={stats['total']} "
                    f"ok={stats['ok']} err={stats['err']} ({err_pct:.2f}%) p95={p95:.1f}ms",
                    flush=True,
                )
                last_report = now

            next_tick += interval
            sleep_for = next_tick - time.monotonic()
            if sleep_for > 0:
                await asyncio.sleep(sleep_for)

        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    ordered = sorted(latencies_ms)
    total = stats["total"]
    err_rate = (100.0 * stats["err"] / total) if total else 0.0
    print(
        f"\nSummary: total={total} ok={stats['ok']} err={stats['err']} "
        f"error_rate={err_rate:.2f}% "
        f"p50={_percentile(ordered, 50.0):.1f}ms "
        f"p95={_percentile(ordered, 95.0):.1f}ms "
        f"p99={_percentile(ordered, 99.0):.1f}ms"
    )
    return 0 if err_rate < 1.0 else 1


def main() -> None:
    settings = get_settings()
    parser = argparse.ArgumentParser(description="Synthetic steady load generator for M1 store.")
    parser.add_argument("--url", default=settings.gateway_url, help="Gateway base URL")
    parser.add_argument("--rps", type=float, default=settings.load_rps, help="Requests per second")
    parser.add_argument(
        "--duration",
        type=float,
        default=300.0,
        help="Run duration in seconds (0 = run until Ctrl+C)",
    )
    args = parser.parse_args()
    try:
        code = asyncio.run(run_load(args.url, args.rps, args.duration))
    except KeyboardInterrupt:
        code = 0
    raise SystemExit(code)


if __name__ == "__main__":
    main()
