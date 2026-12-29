"""config.settings is loaded in a separate process, once per environment."""
import json
import os
import subprocess
import sys

from django.conf import settings
from django.test import SimpleTestCase

PRINT_SETTINGS = (
    "import json; from config import settings as s; "
    "print(json.dumps([s.SECRET_KEY, s.DEBUG, s.ALLOWED_HOSTS]))"
)


class SettingsTests(SimpleTestCase):
    def load(self, **env):
        base = {k: v for k, v in os.environ.items() if k not in ("SECRET_KEY", "DEBUG", "ALLOWED_HOSTS")}
        return subprocess.run(
            [sys.executable, "-c", PRINT_SETTINGS],
            cwd=settings.BASE_DIR, env={**base, **env}, capture_output=True, text=True,
        )

    def test_values_come_from_the_environment(self):
        result = self.load(SECRET_KEY="from-env", DEBUG="True", ALLOWED_HOSTS="a.example.com, b.example.com")
        self.assertEqual(json.loads(result.stdout), ["from-env", True, ["a.example.com", "b.example.com"]])

    def test_defaults_are_safe(self):
        key, debug, hosts = json.loads(self.load(SECRET_KEY="from-env").stdout)
        self.assertFalse(debug)
        self.assertNotIn("*", hosts)

    def test_startup_fails_without_a_private_key(self):
        for env in ({}, {"SECRET_KEY": ""}, {"SECRET_KEY": "django-insecure-published"}):
            with self.subTest(env=env):
                result = self.load(DEBUG="False", **env)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("ImproperlyConfigured: SECRET_KEY", result.stderr)

    def test_debug_works_without_a_key(self):
        self.assertEqual(self.load(DEBUG="True").returncode, 0)
