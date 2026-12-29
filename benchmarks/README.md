# Invitation API benchmark

Compares `POST /api/invitations/` when the email is sent inside the request (sync) and
when a Celery worker sends it (async). Needs Docker, k6 and Python 3 on the host:

```bash
python3 benchmarks/run.py my-run
```

`run.py` starts its own Compose project, seeds a user with a random token, runs every
combination three times, and writes the raw k6 summaries, backlog samples and
environment to `results/<name>/`. It then removes its containers and data.

`stress_test.js` can also be run alone. It reads `TARGET_URL`, `ORG_ID` and `AUTH_TOKEN`
from the environment and never stores the token.

## Conditions

30 VUs, 20 s, 0.05 s pause and one fixed payload, as in the original script. All
requests renew the same invitation in the same workspace. The web server is
`manage.py runserver` and the Celery worker uses its default concurrency, as in
`docker-compose.yml`. The two modes differ only in `BENCH_MODE`: the email code, its
delay and all services are identical, so in async mode the worker waits just as long
per email as the request does in sync mode. Each run starts with fresh containers and
10 warm-up requests that are not part of the k6 numbers.

| Group | Email | Delay | Why |
|---|---|---|---|
| `simulated` | `sleep()`, **no SMTP** | 800 ms | Reproduces the `time.sleep(0.8)` that was left commented out in the invitation view, next to the original script. It is a simulated delay. |
| `smtp` | Real SMTP conversation with `smtp_server.py` on the local machine | 300 ms | See below. |

### Why 300 ms

This was fixed before the first run. An email over SMTP with STARTTLS and login takes
about 11 sequential round trips, so 300 ms corresponds to roughly 27 ms per round trip.
That is an assumption about a server close to its mail provider, not a measurement.

On 2026-12-29 the handshake with `smtp.gmail.com:587` was measured from the development
machine (8 connections, no login, nothing sent): median 1196 ms for connect, EHLO,
STARTTLS and EHLO, then 147 ms per command, which suggests about 2 s per email. That
value was **not** used, because a longer delay makes async look better. 300 ms is the
less favorable choice, also compared with the 800 ms group.

## Original code and the invitation row lock

`run_original.py` measures commit `1495a74`, before the permission, webhook and quota
changes, with the same k6 load and 5 runs per variant:

```bash
python3 benchmarks/run_original.py my-run
```

It checks out the commits in temporary worktrees. The sync variant is the unmodified code
plus one line, `time.sleep(0.8)`, before the email task is queued: a **simulated** delay,
not SMTP. The worker sends to the local SMTP server without added delay, unlike in
`run.py`, so the async numbers of the two scripts should not be compared directly.

| Code | Run | Requests | Requests/s | Average (ms) | P95 (ms) |
|---|---|---:|---:|---:|---:|
| `1495a74` + `sleep(0.8)` | 1 | 668 | 32.80 | 863.27 | 876.39 |
| `1495a74` + `sleep(0.8)` | 2 | 672 | 32.95 | 852.60 | 880.16 |
| `1495a74` + `sleep(0.8)` | 3 | 676 | 33.21 | 851.90 | 895.24 |
| `1495a74` + `sleep(0.8)` | 4 | 673 | 33.04 | 856.09 | 882.98 |
| `1495a74` + `sleep(0.8)` | 5 | 674 | 33.09 | 853.59 | 879.84 |
| | **median** | **673** | **33.04** | **853.59** | **880.16** |
| | range | 668–676 | 32.80–33.21 | 851.90–863.27 | 876.39–895.24 |
| `1495a74` | 1 | 4,872 | 242.62 | 73.01 | 105.58 |
| `1495a74` | 2 | 4,804 | 239.18 | 74.85 | 106.75 |
| `1495a74` | 3 | 4,709 | 234.32 | 77.46 | 111.09 |
| `1495a74` | 4 | 4,839 | 240.86 | 73.98 | 109.05 |
| `1495a74` | 5 | 4,803 | 238.95 | 74.86 | 107.24 |
| | **median** | **4,804** | **239.18** | **74.85** | **107.24** |
| | range | 4,709–4,872 | 234.32–242.62 | 73.01–77.46 | 105.58–111.09 |
| `b3b33a7` | 1 | 4,153 | 206.26 | 94.60 | 120.96 |
| `b3b33a7` | 2 | 4,187 | 208.02 | 93.40 | 117.54 |
| `b3b33a7` | 3 | 4,151 | 206.26 | 94.64 | 120.65 |
| `b3b33a7` | 4 | 4,231 | 210.00 | 92.05 | 119.40 |
| `b3b33a7` | 5 | 4,186 | 208.05 | 93.25 | 122.88 |
| | **median** | **4,186** | **208.02** | **93.40** | **120.65** |
| | range | 4,151–4,231 | 206.26–210.00 | 92.05–94.64 | 117.54–122.88 |
| `b3b33a7` without the row lock | 1 | 4,305 | 214.12 | 89.46 | 124.34 |
| `b3b33a7` without the row lock | 2 | 4,281 | 213.07 | 90.17 | 125.86 |
| `b3b33a7` without the row lock | 3 | 4,453 | 221.50 | 84.84 | 116.12 |
| `b3b33a7` without the row lock | 4 | 4,452 | 221.55 | 84.84 | 116.36 |
| `b3b33a7` without the row lock | 5 | 4,439 | 220.87 | 85.09 | 116.63 |
| | **median** | **4,439** | **220.87** | **85.09** | **116.63** |
| | range | 4,281–4,453 | 213.07–221.55 | 84.84–90.17 | 116.12–125.86 |

No request failed, and the SMTP server received every email. All runs used `runserver`.
Raw data: [`results/original-1495a74`](results/original-1495a74).

- **Original code**: async lowered P95 by 87.8% and raised throughput 7.24 times.
- **Row lock**: `b3b33a7` handles 5.8% fewer requests per second with the lock on the
  Organization row than without it, and the ranges do not overlap. The P95 ranges do
  overlap. All 30 VUs invite into one workspace here, which is the worst case; requests
  for different workspaces do not wait for each other.
- **Other changes** between `1495a74` and `b3b33a7` cost another 7.7%. In total
  `b3b33a7` is 13.0% slower than `1495a74`.

## Webhook with 50 threads on the original code

[`webhook_original_test.py`](webhook_original_test.py) calls `handle_event` directly on
unmodified `1495a74`. Raw output: [`results/webhook-1495a74.txt`](results/webhook-1495a74.txt).

| Case | Welcome emails for one event |
|---|---|
| Unmodified, 50 threads, 10 rounds | 1 in every round |
| Redis lock deliberately disabled, 50 threads, 10 rounds | 43 to 50 |
| Lock expires during a slow Stripe call, 2 deliveries | 2 |

So the original code did not send duplicates under normal concurrent retries. It relied on
the Redis lock alone, and it answered the other 49 deliveries as successful while the first
one was still running, so an event could be lost if that worker died. The current code
rejects them until the event is processed and also checks the locked database row.

```bash
git worktree add --detach ../teamflow-original 1495a74
docker compose -f docker-compose.test.yml run --rm \
  -v "$PWD/../teamflow-original/backend:/orig" \
  -v "$PWD/benchmarks/webhook_original_test.py:/extra/webhook_original_test.py:ro" \
  -e PYTHONPATH=/orig:/extra -w /orig \
  tests python manage.py test webhook_original_test
git worktree remove ../teamflow-original
```

## About the commit hashes

After the measurements, the author email of the commits was changed and the names of
unrelated containers were removed from `environment.json`. That changed the hashes, so
they were updated in the results and reports. The measured code and all numbers are the same.

## Limits

- Everything, including k6, runs on one machine and shares its CPUs.
- `runserver` is a development server; the numbers do not predict production capacity.
- The improvement mostly reflects the chosen delay: sync throughput cannot exceed
  30 VUs / (delay + 0.05 s).
- Async does not make emails faster. Look at the backlog and drain time as well.
