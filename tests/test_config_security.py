import os
import subprocess
import sys
import unittest


class ConfigSecurityTests(unittest.TestCase):
    def _import_config(self, *, secret_key, flask_env):
        env = os.environ.copy()
        env["SECRET_KEY"] = secret_key
        env["FLASK_ENV"] = flask_env
        return subprocess.run(
            [sys.executable, "-c", "import config"],
            cwd=os.path.dirname(os.path.dirname(__file__)),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_production_refuses_default_secret(self):
        result = self._import_config(secret_key="dev-insecure-change-me", flask_env="production")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Set a strong SECRET_KEY", result.stderr)

    def test_production_accepts_configured_secret(self):
        result = self._import_config(secret_key="a-strong-production-secret", flask_env="production")
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
