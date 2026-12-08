"""Load test for GET /v1/conditions: latency per number of concurrent clients.

For each level of concurrent clients (default 1, 5, 10, 20) and each point pattern it sends --requests
requests and reports p50/p95/max latency (client side, HTTP included), requests per second and the
status codes (errors by code):

    repeated  the showcase city centres, over and over (what a demo does)
    spread    random points in mainland Argentina (seeded), so most requests hit another grid point

Run it on the server during a prepare run (docs/operations.md, "Load test"), against the API inside
the compose network or through Caddy:

    uv run python scripts/load_test.py --url https://<domain> --key-file <file with one API key>

The key is read from a file and never printed. Use a key with a high rate limit for the test
(`gotime-api keys create --partner load-test --rate-per-minute 100000`) and revoke it afterwards;
otherwise 429 rate-limited answers are what gets measured (they are counted and reported).
"""

import argparse
import asyncio
import random
import statistics
import sys
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

LEVELS = (1, 5, 10, 20)
ARGENTINA = (-55.1, -21.7, -73.6, -53.6)  # as gotime_data.point.ARGENTINA_BOX


def showcase_points() -> list[tuple[float, float]]:
    from gotime_data import showcase

    return [(c["lat"], c["lon"]) for c in showcase.cities().values()]


def spread_points(n: int, seed: int = 1) -> list[tuple[float, float]]:
    rnd = random.Random(seed)
    lat_min, lat_max, lon_min, lon_max = ARGENTINA
    return [
        (round(rnd.uniform(lat_min, lat_max), 4), round(rnd.uniform(lon_min, lon_max), 4)) for _ in range(n)
    ]


def conditions_requests(pattern: str, n: int, hours: int) -> list[tuple[str, str, dict]]:
    points = showcase_points() if pattern == "repeated" else spread_points(n)
    return [
        ("GET", "/v1/conditions", {"params": {"lat": lat, "lon": lon, "hours": hours}})
        for lat, lon in (points[k % len(points)] for k in range(n))
    ]


async def _worker(client: httpx.AsyncClient, queue: asyncio.Queue, latencies: list, codes: dict) -> None:
    while True:
        try:
            method, path, kw = queue.get_nowait()
        except asyncio.QueueEmpty:
            return
        t0 = time.perf_counter()
        try:
            r = await client.request(method, path, **kw)
            code = str(r.status_code)
        except httpx.HTTPError as e:
            code = type(e).__name__  # timeout, connection refused, ...
        latencies.append((time.perf_counter() - t0) * 1000)
        codes[code] = codes.get(code, 0) + 1


async def run_level(client: httpx.AsyncClient, requests: list, clients: int) -> dict:
    """Send the requests from `clients` concurrent workers; latency and status codes."""
    queue: asyncio.Queue = asyncio.Queue()
    for item in requests:
        queue.put_nowait(item)
    latencies: list[float] = []
    codes: dict[str, int] = {}
    t0 = time.perf_counter()
    await asyncio.gather(*(_worker(client, queue, latencies, codes) for _ in range(clients)))
    wall = time.perf_counter() - t0
    q = statistics.quantiles(latencies, n=100) if len(latencies) > 1 else latencies * 99
    return {
        "clients": clients,
        "requests": len(latencies),
        "p50_ms": round(q[49], 1),
        "p95_ms": round(q[94], 1),
        "max_ms": round(max(latencies), 1),
        "per_s": round(len(latencies) / wall, 1),
        "codes": dict(sorted(codes.items())),
        "errors": sum(v for k, v in codes.items() if not k.startswith("2")),
    }


async def run(
    url: str,
    key: str,
    levels=LEVELS,
    n: int = 200,
    patterns=("repeated", "spread"),
    hours: int = 72,
    transport=None,
) -> list[dict]:
    """All levels for each pattern, one after another. Returns one result per (pattern, level)."""
    headers = {"Authorization": f"Bearer {key}"}
    limits = httpx.Limits(max_connections=max(levels))
    out = []
    async with httpx.AsyncClient(
        base_url=url, headers=headers, limits=limits, timeout=30, transport=transport
    ) as client:
        await run_level(client, conditions_requests("repeated", 11, hours), 1)  # warm-up, not reported
        for pattern in patterns:
            for clients in levels:
                result = await run_level(client, conditions_requests(pattern, n, hours), clients)
                out.append({"pattern": pattern, **result})
    return out


def report(results: list[dict]) -> str:
    head = ("pattern", "clients", "requests", "p50 ms", "p95 ms", "max ms", "req/s")
    lines = ["{:<9} {:>7} {:>8} {:>8} {:>8} {:>8} {:>7}  codes".format(*head)]
    for r in results:
        lines.append(
            f"{r['pattern']:<9} {r['clients']:>7} {r['requests']:>8} {r['p50_ms']:>8} {r['p95_ms']:>8}"
            f" {r['max_ms']:>8} {r['per_s']:>7}  {r['codes']}"
        )
    if any("429" in r["codes"] for r in results):
        lines.append("note: 429 answers: the key's rate limit was reached (use a load-test key, see above)")
    return "\n".join(lines)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--url", default="http://127.0.0.1:8000")
    p.add_argument("--key-file", type=Path, required=True)
    p.add_argument("--levels", default=",".join(map(str, LEVELS)), help="concurrent clients, e.g. 1,5,10,20")
    p.add_argument("--requests", type=int, default=200, help="requests per level and pattern")
    p.add_argument("--patterns", default="repeated,spread")
    p.add_argument("--hours", type=int, default=72)
    a = p.parse_args()
    results = asyncio.run(
        run(
            a.url,
            a.key_file.read_text().strip(),
            [int(x) for x in a.levels.split(",")],
            a.requests,
            a.patterns.split(","),
            a.hours,
        )
    )
    print(report(results))
    sys.exit(1 if any(r["errors"] for r in results) else 0)
