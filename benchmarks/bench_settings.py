"""Django settings for benchmarks only.

This is the only place where synchronous email exists. The file is not part of the
backend image (its build context is ./backend), and config.settings has no switch or
environment variable for it, so a normal deployment cannot turn it on.
"""
import os

from config.settings import *  # noqa: F401,F403

MODE = os.environ.get("BENCH_MODE", "async")
if MODE not in ("async", "sync"):
    raise ValueError(f"BENCH_MODE must be async or sync, not {MODE!r}")

# The switch. Eager means the task body runs inside the request instead of a worker.
CELERY_TASK_ALWAYS_EAGER = MODE == "sync"
CELERY_TASK_EAGER_PROPAGATES = True

# Identical in both modes. No setting here can reach a real mail server.
EMAIL_HOST = "smtp"
EMAIL_PORT = 1025
EMAIL_USE_TLS = False
EMAIL_HOST_USER = ""
EMAIL_HOST_PASSWORD = ""
DEFAULT_FROM_EMAIL = "bench@example.com"
if os.environ["BENCH_GROUP"] == "simulated":
    EMAIL_BACKEND = "bench_email.SimulatedDelayBackend"
