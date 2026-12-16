"""Exercise the benchmark's parity checks without installing third-party apps."""

import io
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch

from benchmarks import real_histories
from djangocord.migrate import Stats


class RealHistoryTests(unittest.TestCase):
    def test_disagreement_stops_profiled_and_timed_rounds(self):
        for stage in ("fresh", "rollback", "restore"):
            app = None if stage == "fresh" else "catalogue"
            for profile in (True, False):
                for component in ("schema", "row counts", "migration records", "models"):
                    with self.subTest(stage=stage, profile=profile, component=component):
                        self.check_mismatch(app, stage, profile, component)

    def check_mismatch(self, app, stage, profiled, component):
        def measure(app, mode, profile):
            stages = ("rollback", "restore") if app else ("fresh",)
            results = {key: {component: ["original"]} for key in stages}
            if mode == "rust" and profile == profiled:
                results[stage][component] = ["different"]
            return results, 0.1, 1, Stats(mode), 1

        with (
            patch.object(real_histories, "measure", measure),
            redirect_stderr(io.StringIO()),
            self.assertRaisesRegex(
                RuntimeError, f"rust differs from stock after {stage} in {component}"
            ),
        ):
            real_histories.benchmark("example", app, 1, "sqlite")

    def test_postgres_requires_explicit_opt_in_before_any_work(self):
        with (
            patch("sys.argv", ["real_histories.py", "--database", "both"]),
            patch.dict("os.environ", {"DFM_TEST_POSTGRES": "0"}),
            patch("subprocess.run") as run,
            redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit) as error,
        ):
            real_histories.main()
        self.assertEqual(error.exception.code, 2)
        run.assert_not_called()
