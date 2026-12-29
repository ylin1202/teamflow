#!/usr/bin/env python3
"""Measures the code before this branch (1495a74) and the cost of the invitation row lock.

Each variant is an unmodified commit, or a commit plus one patch from patches/, checked
out in its own temporary worktree. All of them run with the normal config.settings:

  original-sync     1495a74 + sync-sleep-800ms.patch (time.sleep(0.8) in the request)
  original-async    1495a74
  rowlock-async     b3b33a7 (permissions, webhook and quota changes)
  norowlock-async   b3b33a7 + no-invitation-row-lock.patch

As in the original code, every variant queues the email with Celery, also the sync one:
its delay is simulated by the sleep. The worker sends to the local SMTP test server,
which adds no delay here, so nothing reaches a real mailbox.
"""
import argparse
import json
import subprocess
import tempfile
from pathlib import Path

import run
from run import HERE, ROOT, compose, env, sh, tool

VARIANTS = {
    "original-sync": ("1495a74", "sync-sleep-800ms.patch"),
    "original-async": ("1495a74", None),
    "rowlock-async": ("b3b33a7", None),
    "norowlock-async": ("b3b33a7", "no-invitation-row-lock.patch"),
}


def host_load():
    """CPU use of everything outside Docker's virtual machine, in percent of one core."""
    lines = sh("ps", "-Aceo", "pcpu,comm").splitlines()[1:]
    busy = [float(line.split()[0]) for line in lines if "Virtualization" not in line and "docker" not in line]
    return {"load_average": sh("sysctl", "-n", "vm.loadavg"), "cpu_percent_outside_docker": round(sum(busy), 1),
            "busiest_process_percent": max(busy)}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("name", help="Folder name under benchmarks/results")
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--duration", default="20s", help="Anything but 20s is only a smoke test")
    args = parser.parse_args()

    out = HERE / "results" / args.name
    out.mkdir(parents=True)
    env.update(BENCH_SETTINGS="config.settings", BENCH_DELAY_MS="0")
    checkouts = Path(tempfile.mkdtemp(prefix="bench-", dir=ROOT / ".."))
    try:
        for name, (commit, patch) in VARIANTS.items():
            sh("git", "-C", str(ROOT), "worktree", "add", "--detach", str(checkouts / name), commit)
            if patch:
                sh("git", "-C", str(checkouts / name), "apply", str(HERE / "patches" / patch))

        compose("build", "web", "worker", "tools")
        compose("up", "-d", "--wait", "db", "redis", "rabbitmq")
        env["BENCH_BACKEND"] = str(checkouts / "rowlock-async" / "backend")
        tool("python", "manage.py", "migrate", "-v0")

        environment = run.environment()
        environment["tooling_commit"] = environment.pop("commit")
        environment["other_containers_running"] = len(environment["other_containers_running"])
        environment["variants"] = {
            name: {"commit": sh("git", "-C", str(checkouts / name), "rev-parse", "HEAD"), "patch": patch,
                   "changed_files": sh("git", "-C", str(checkouts / name), "diff", "--name-only").splitlines()}
            for name, (_, patch) in VARIANTS.items()
        }
        environment["host_load_before"] = host_load()
        (out / "environment.json").write_text(json.dumps(environment, indent=2))

        for number in range(1, args.runs + 1):
            # The order is reversed every other round, so drift does not favor one variant.
            for name in list(VARIANTS)[:: 1 if number % 2 else -1]:
                env["BENCH_BACKEND"] = str(checkouts / name / "backend")
                load = host_load()
                folder = out / f"{name}-{number}"
                result = {
                    "variant": name, "run": number, "commit": VARIANTS[name][0], "patch": VARIANTS[name][1],
                    "request_delay": "simulated: time.sleep(0.8)" if name == "original-sync" else "none",
                    "worker_email": "local SMTP test server, no added delay",
                    "host_load_before": load,
                    **run.measure(folder, args.duration, ["smtp", "web", "worker"]),
                }
                (folder / "result.json").write_text(json.dumps(result, indent=2))
                print(name, number, {k: result[k] for k in (
                    "requests", "requests_per_s", "avg_ms", "p95_ms", "error_rate", "max_backlog", "drain_s",
                    "worker_tasks_done", "smtp_messages")}, load, flush=True)
    except subprocess.CalledProcessError as e:
        raise SystemExit(f"{e}\n{e.stderr or ''}")
    finally:
        compose("--profile", "*", "down", "-v")
        for name in VARIANTS:
            subprocess.run(["git", "-C", str(ROOT), "worktree", "remove", "--force", str(checkouts / name)])
        checkouts.rmdir()


if __name__ == "__main__":
    main()
