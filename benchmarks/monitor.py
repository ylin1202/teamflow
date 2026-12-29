"""Samples the email backlog once a second until k6 is done and everything is drained.

Backlog = messages in RabbitMQ (ready + unacknowledged) + unpublished outbox rows.
"""
import json
import os
import sys
import time
from pathlib import Path

import django
import requests

django.setup()

from django.apps import apps

out = Path(sys.argv[1])
k6_done = out / ".k6_done"
outbox = apps.all_models["core"].get("outboxtask")
auth = (os.environ["RABBITMQ_DEFAULT_USER"], os.environ["RABBITMQ_DEFAULT_PASS"])
started = time.time()
samples, finished_at, empty_since = [], None, None

while True:
    now = time.time()
    queues = requests.get("http://rabbitmq:15672/api/queues", auth=auth, timeout=10).json()
    queued = sum(q.get("messages", 0) for q in queues if q["name"] == "celery")
    waiting = outbox.objects.filter(sent_at__isnull=True).count() if outbox else 0
    samples.append({"t": round(now - started, 1), "rabbitmq": queued, "outbox": waiting})
    if finished_at is None and k6_done.exists():
        finished_at = k6_done.stat().st_mtime
    if queued + waiting:
        empty_since = None
    else:
        empty_since = empty_since or now
        # RabbitMQ refreshes its numbers every second, so wait for a stable zero.
        if finished_at and now - max(empty_since, finished_at) >= 4:
            break
    time.sleep(1)

(out / "backlog.json").write_text(json.dumps({
    "max_backlog": max(s["rabbitmq"] + s["outbox"] for s in samples),
    "max_outbox": max(s["outbox"] for s in samples),
    "drain_seconds_after_k6": round(max(0, empty_since - finished_at), 1),
    "samples": samples,
}, indent=1))
