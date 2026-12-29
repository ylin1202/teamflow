#!/usr/bin/env python3
"""Runs the k6 comparison and stores raw results. See README.md in this folder."""
import argparse
import json
import os
import platform
import secrets
import subprocess
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
URL = "http://localhost:18000/api/invitations/"
# Fixed before the first run; the reasons are in README.md.
DELAY_MS = {"simulated": 800, "smtp": 300}
WARM_UP = 10  # requests, sent one by one in both modes and not part of the k6 numbers
HAS_OUTBOX = (ROOT / "backend/core/management/commands/run_outbox_relay.py").exists()

env = dict(os.environ, AUTH_TOKEN=secrets.token_hex(20))


def sh(*args, **kwargs):
    return subprocess.run(args, env=env, check=True, text=True, capture_output=True, **kwargs).stdout.strip()


def compose(*args):
    return sh("docker", "compose", "-f", str(HERE / "docker-compose.benchmark.yml"), *args)


def tool(*args):
    return compose("run", "--rm", "-T", "-e", "AUTH_TOKEN", "tools", *args)


def smtp_count():
    code = "import smtplib; s = smtplib.SMTP('localhost', 1025); print(s.docmd('XCOUNT')[1].decode())"
    return int(compose("exec", "-T", "smtp", "python", "-c", code))


def wait_for_api():
    for _ in range(60):
        try:
            urllib.request.urlopen(URL, timeout=2)
        except urllib.error.HTTPError:
            return  # 401: Django is answering
        except OSError:
            time.sleep(1)
    raise RuntimeError("The API did not start")


def warm_up():
    """The first requests after a restart are slow and would only distort the short run."""
    body = json.dumps({"email": "bench_test@example.com", "role": "MEMBER"}).encode()
    for _ in range(WARM_UP):
        urllib.request.urlopen(urllib.request.Request(URL, data=body, headers={
            "Content-Type": "application/json",
            "X-Organization-ID": env["ORG_ID"],
            "Authorization": f"Token {env['AUTH_TOKEN']}",
        }), timeout=30).read()


def environment():
    info = json.loads(sh("docker", "info", "--format", "{{json .}}"))
    if platform.system() == "Darwin":
        cpu = sh("sysctl", "-n", "machdep.cpu.brand_string")
        memory = int(sh("sysctl", "-n", "hw.memsize"))
    else:
        cpu = platform.processor()
        memory = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    others = sh("docker", "stats", "--no-stream", "--format", "{{.Name}} cpu={{.CPUPerc}} mem={{.MemUsage}}")
    return {
        "commit": sh("git", "-C", str(ROOT), "rev-parse", "HEAD"),
        "uncommitted_changes": sh(
            "git", "-C", str(ROOT), "status", "--porcelain", "--", "backend", "benchmarks", ":!benchmarks/results"
        ).splitlines(),
        "outbox": HAS_OUTBOX,
        "host": {"cpu": cpu, "logical_cpus": os.cpu_count(), "ram_gb": round(memory / 2**30, 1), "os": platform.platform()},
        "docker": {"cpus": info["NCPU"], "ram_gb": round(info["MemTotal"] / 2**30, 1), "version": info["ServerVersion"],
                   "limits_per_container": "none"},
        "k6": sh("k6", "version"),
        "k6_location": "host",
        "web_server": "manage.py runserver: 1 process, 1 thread per connection, DEBUG=True",
        "celery_worker_containers": 1,
        # Without their names, which may belong to unrelated projects
        "other_containers_running": [
            line.split(" ", 1)[1] for line in others.splitlines() if not line.startswith("teamflow-bench")
        ],
    }


def measure(folder, duration, services):
    """One k6 run on fresh containers. The caller has set the BENCH_* variables."""
    folder.mkdir(parents=True)
    compose("up", "-d", "--force-recreate", "--no-deps", *services)
    env["ORG_ID"] = tool("python", "/benchmarks/seed.py").splitlines()[-1]
    wait_for_api()
    for _ in range(30):
        logs = compose("logs", "worker")
        if " ready." in logs:
            break
        time.sleep(1)
    warm_up()
    concurrency = int(logs.split("concurrency: ")[1].split()[0])

    inside = f"/benchmarks/{folder.relative_to(HERE)}"
    monitor = subprocess.Popen(
        ["docker", "compose", "-f", str(HERE / "docker-compose.benchmark.yml"), "run", "--rm", "-T", "tools",
         "python", "/benchmarks/monitor.py", inside], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    time.sleep(4)  # let the monitor start before the load

    started = datetime.now(timezone.utc).isoformat(timespec="seconds")
    subprocess.run(
        ["k6", "run", "--quiet", str(HERE / "stress_test.js")], check=True,
        env=dict(env, TARGET_URL=URL, SUMMARY_PATH=str(folder / "k6-summary.json"), DURATION=duration))
    (folder / ".k6_done").touch()
    _, errors = monitor.communicate()
    if monitor.returncode:
        raise RuntimeError(errors)
    (folder / ".k6_done").unlink()

    metrics = json.loads((folder / "k6-summary.json").read_text())["metrics"]
    backlog = json.loads((folder / "backlog.json").read_text())
    duration_ms = metrics["http_req_duration"]["values"]
    # Counted in the worker log, warm-up included; sync mode has no worker tasks.
    worker_done = compose("logs", "--no-log-prefix", "worker").count("succeeded in")
    return {
        "started": started,
        "vus": 30, "duration": duration, "sleep_s": 0.05,
        "payload": {"email": "bench_test@example.com", "role": "MEMBER"},
        "celery_concurrency": concurrency,
        "warm_up_requests": WARM_UP,
        "requests": metrics["http_reqs"]["values"]["count"],
        "requests_per_s": round(metrics["http_reqs"]["values"]["rate"], 2),
        "avg_ms": round(duration_ms["avg"], 2),
        "p95_ms": round(duration_ms["p(95)"], 2),
        "error_rate": metrics["http_req_failed"]["values"]["rate"],
        "max_backlog": backlog["max_backlog"],
        "max_outbox_backlog": backlog["max_outbox"],
        "drain_s": backlog["drain_seconds_after_k6"],
        "worker_tasks_done": worker_done,
        "smtp_messages": smtp_count(),
    }


def run_once(group, mode, number, folder, duration):
    env.update(BENCH_GROUP=group, BENCH_MODE=mode, BENCH_DELAY_MS=str(DELAY_MS[group]))
    result = {
        "group": group, "mode": mode, "run": number,
        "email": "simulated delay (sleep), no SMTP" if group == "simulated" else "local SMTP test server",
        "email_delay_ms": DELAY_MS[group],
        **measure(folder, duration, ["smtp", "web", "worker"] + (["relay"] if HAS_OUTBOX else [])),
    }
    if group == "simulated":
        result["smtp_messages"] = None
    (folder / "result.json").write_text(json.dumps(result, indent=2))
    keys = ("requests", "requests_per_s", "avg_ms", "p95_ms", "error_rate", "max_backlog", "drain_s",
            "worker_tasks_done", "smtp_messages")
    print(f"{group} {mode} #{number}:", {key: result[key] for key in keys}, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("name", help="Folder name under benchmarks/results")
    parser.add_argument("--groups", default="simulated,smtp")
    parser.add_argument("--modes", default="sync,async")
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--duration", default="20s", help="Anything but 20s is only a smoke test")
    args = parser.parse_args()

    out = HERE / "results" / args.name
    out.mkdir(parents=True)
    try:
        compose("build", "web", "worker", "tools")
        compose("up", "-d", "--wait", "db", "redis", "rabbitmq")
        tool("python", "manage.py", "migrate", "-v0")
        (out / "environment.json").write_text(json.dumps(environment(), indent=2))
        for group in args.groups.split(","):
            for number in range(1, args.runs + 1):
                # Modes alternate, so slow drift of the machine affects both.
                for mode in args.modes.split(","):
                    run_once(group, mode, number, out / f"{group}-{mode}-{number}", args.duration)
    except subprocess.CalledProcessError as e:
        raise SystemExit(f"{e}\n{e.stderr or ''}")
    finally:
        # Removes only this benchmark project and its own data.
        compose("--profile", "*", "down", "-v")


if __name__ == "__main__":
    main()
