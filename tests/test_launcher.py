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
    def teardown_databases(self,*args,**kwargs):
        import os
        super().teardown_databases(*args,**kwargs)
        if os.environ.get("CORD_FAIL_TEARDOWN"):
            raise RuntimeError("teardown failed")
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
            history = Path(root) / ".djangocord/django-history.json"
            saved = history.read_bytes()
            report = Path(root) / "report.json"
            prior = report.read_bytes()
            with patch.dict(os.environ, CORD_FAIL_TEARDOWN="1"):
                failure = run(
                    "test_demo.One", "test_demo.Two", "--parallel=2", "--cord-report=report.json"
                )
            self.assertNotEqual(failure.returncode, 0)
            self.assertIn("teardown failed", failure.stderr)
            self.assertEqual(history.read_bytes(), saved)
            self.assertEqual(report.read_bytes(), prior)
            bad = run("test_demo.Three")
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn("intentional error", bad.stderr)

    def test_report_counts_accelerated_models_during_real_database_setup(self):
        import json

        with tempfile.TemporaryDirectory() as root:
            project = Path(root)
            migrations = project / "sample" / "migrations"
            migrations.mkdir(parents=True)
            (migrations / "__init__.py").touch()
            (project / "sample" / "__init__.py").touch()
            (project / "sample" / "models.py").touch()
            (project / "manage.py").write_text(
                """if __name__ == '__main__':
    from django.core.management import execute_from_command_line
    execute_from_command_line()
""",
                encoding="utf-8",
            )
            (project / "config.py").write_text(
                """SECRET_KEY="test"
INSTALLED_APPS=["sample"]
DATABASES={"default":{"ENGINE":"django.db.backends.sqlite3","NAME":":memory:"}}
""",
                encoding="utf-8",
            )
            (migrations / "0001_initial.py").write_text(
                """from django.db import migrations, models

def key():
    return ("id",models.AutoField(primary_key=True))

class Migration(migrations.Migration):
    dependencies=[]
    operations=[
        migrations.CreateModel("Author",[key()]),
        *[migrations.CreateModel(f"Story{i}",[
            key(),
            ("author",models.ForeignKey("sample.Author",models.CASCADE)),
        ]) for i in range(6)],
    ]
""",
                encoding="utf-8",
            )
            (project / "test_example.py").write_text(
                """from django.test import TestCase
from django.db import connection

class Verify(TestCase):
    def test_last_table(self):
        self.assertIn("sample_story5",connection.introspection.table_names())
""",
                encoding="utf-8",
            )
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "djangocord",
                    "test",
                    "test_example",
                    "--cord-migrate",
                    "--cord-report=report.json",
                    "--noinput",
                ],
                cwd=project,
                env={**os.environ, "DJANGO_SETTINGS_MODULE": "config"},
                capture_output=True,
                text=True,
                timeout=90,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            payload = json.loads((project / "report.json").read_text(encoding="utf-8"))
            self.assertEqual(payload["ran"], 1)
            self.assertEqual(payload["database_migrations"]["forward_creates"], 1)
            self.assertEqual(payload["database_migrations"]["created_models"], 7)
            self.assertIn("batched models 7", result.stderr)
