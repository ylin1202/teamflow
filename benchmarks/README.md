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

## Limits

- Everything, including k6, runs on one machine and shares its CPUs.
- `runserver` is a development server; the numbers do not predict production capacity.
- The improvement mostly reflects the chosen delay: sync throughput cannot exceed
  30 VUs / (delay + 0.05 s).
- Async does not make emails faster. Look at the backlog and drain time as well.
