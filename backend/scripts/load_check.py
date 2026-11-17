"""A tiny load check for the hot read paths (S2-R47). Standard library only; synthetic demo data only.

Run against the dev compose backend (it needs the demo seed):

    cd backend && uv run python scripts/load_check.py --workers 8 --seconds 10

It logs in as the demo nurse, then has each worker call the endpoints below in turn and prints
latency per endpoint. It only reads, so it changes nothing except adding login audit entries.
"""

import argparse
import json
import statistics
import threading
import time
import urllib.request
from collections import defaultdict

PATIENT = "p-demo-001"
PATHS = {
    "queue": "/queue",
    "checkpoints": "/checkpoints",
    "timeline": f"/patients/{PATIENT}/timeline",
    "confirmations": f"/patients/{PATIENT}/confirmations",
    "graphs": f"/patients/{PATIENT}/graphs",
    "me": "/me",
}


def call(base: str, path: str, token: str | None = None, body: dict | None = None) -> tuple[int, bytes]:
    req = urllib.request.Request(base + path, data=json.dumps(body).encode() if body else None)
    req.add_header("content-type", "application/json")
    if token:
        req.add_header("authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.status, r.read()


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--base", default="http://localhost:8000")
    p.add_argument("--user", default="nurse-demo")
    p.add_argument("--password", default="medx-demo", help="the dev demo password (MEDX_DEMO_PASSWORD)")
    p.add_argument("--workers", type=int, default=8)
    p.add_argument("--seconds", type=float, default=10)
    args = p.parse_args()

    _, raw = call(args.base, "/auth/login", body={"username": args.user, "password": args.password})
    token = json.loads(raw)["access_token"]
    paths = dict(PATHS)
    graphs = json.loads(call(args.base, paths["graphs"], token)[1])
    if graphs:
        paths["graph_detail"] = f"/graphs/{graphs[-1]['graph_id']}"

    times: dict[str, list[float]] = defaultdict(list)
    errors: dict[str, int] = defaultdict(int)
    lock = threading.Lock()
    stop = time.monotonic() + args.seconds

    def worker() -> None:
        while time.monotonic() < stop:
            for name, path in paths.items():
                started = time.perf_counter()
                try:
                    call(args.base, path, token)
                    ms = (time.perf_counter() - started) * 1000
                    with lock:
                        times[name].append(ms)
                except Exception:  # noqa: BLE001 - count any failure
                    with lock:
                        errors[name] += 1

    threads = [threading.Thread(target=worker) for _ in range(args.workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    total = sum(len(v) for v in times.values())
    print(f"{args.workers} workers, {args.seconds:.0f} s, {total} requests, {total / args.seconds:.0f} req/s")
    print(f"{'endpoint':<14}{'n':>7}{'p50 ms':>9}{'p95 ms':>9}{'max ms':>9}{'errors':>8}")
    for name in paths:
        v = sorted(times[name]) or [0.0]
        p95 = v[min(len(v) - 1, int(len(v) * 0.95))]
        print(f"{name:<14}{len(times[name]):>7}{statistics.median(v):>9.1f}{p95:>9.1f}{v[-1]:>9.1f}{errors[name]:>8}")


if __name__ == "__main__":
    main()
