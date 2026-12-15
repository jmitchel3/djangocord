"""Call the console entry point from another directory with an actual project."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from djangocord._launcher import _configure_start_method


class LauncherTests(unittest.TestCase):
    def test_start_method_only_changes_in_unsupported_parallel_context(self):
        with patch("djangocord._launcher.multiprocessing") as mp:
            mp.get_all_start_methods.return_value = ["forkserver", "spawn", "fork"]
            mp.get_start_method.return_value = None
            _configure_start_method((5, 2), [])
            _configure_start_method((6, 0), ["--parallel=3"])
            mp.set_start_method.assert_not_called()
            _configure_start_method((5, 2), ["--parallel=3"])
            mp.set_start_method.assert_called_once_with("spawn")
            mp.get_start_method.return_value = "forkserver"
            _configure_start_method((5, 2), ["--parallel"])
            mp.set_start_method.assert_called_once_with("spawn")

    def test_preserves_custom_runner_arguments_and_exit_codes(self):
        with tempfile.TemporaryDirectory() as root:
            project = Path(root) / "backend"
            project.mkdir()
            (project / "manage.py").write_text(
                """import os
if __name__ == '__main__':
    os.environ.setdefault('DJANGO_SETTINGS_MODULE','local_settings')
    from django.core.management import execute_from_command_line
    execute_from_command_line()
""",
                encoding="utf-8",
            )
            (project / "local_settings.py").write_text(
                """SECRET_KEY='local'
TEST_RUNNER='myrunner.ProjectRunner'
INSTALLED_APPS=[]
""",
                encoding="utf-8",
            )
            (project / "myrunner.py").write_text(
                """from django.test.runner import DiscoverRunner
class ProjectRunner(DiscoverRunner):
    def setup_test_environment(self,**kwargs):
        print("CUSTOM ENVIRONMENT")
        super().setup_test_environment(**kwargs)
""",
                encoding="utf-8",
            )
            (project / "test_demo.py").write_text(
                """from django.test import SimpleTestCase
class One(SimpleTestCase):
    def test_a(self): pass
class Two(SimpleTestCase):
    def test_b(self): pass
class Three(SimpleTestCase):
    def test_bad(self): self.fail("intentional error")
""",
                encoding="utf-8",
            )

            def run(*args):
                env = dict(os.environ)
                env.pop("DJANGO_SETTINGS_MODULE", None)
                return subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "djangocord",
                        "test",
                        "--manage",
                        "backend/manage.py",
                        *args,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=90,
                    cwd=root,
                    env=env,
                )

            ok = run(
                "test_demo.One",
                "test_demo.Two",
                "--parallel=2",
                "--cord-migrate",
                "--cord-report=report.json",
            )
            self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
            self.assertIn("CUSTOM ENVIRONMENT", ok.stdout)
            self.assertTrue((Path(root) / "report.json").exists())
            self.assertTrue((Path(root) / ".djangocord/django-history.json").exists())
            bad = run("test_demo.Three")
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn("intentional error", bad.stderr)
