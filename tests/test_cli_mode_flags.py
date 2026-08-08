"""Tests for the --dry-run / --live / --profile / --yes CLI flags on auto-loop."""

import contextlib
import json
import os
import tempfile

os.environ["POLYMARKET_SKIP_DOTENV"] = "1"
for _k in [k for k in os.environ if k.startswith("POLYMARKET_") and k != "POLYMARKET_SKIP_DOTENV"]:
    del os.environ[_k]

import unittest
from pathlib import Path
from unittest.mock import patch

from typer.testing import CliRunner


def _clean_env():
    for k in [k for k in os.environ if k.startswith("POLYMARKET_") and k != "POLYMARKET_SKIP_DOTENV"]:
        del os.environ[k]


class CliAutoLoopFlagsTests(unittest.TestCase):
    def setUp(self):
        self._snapshot = dict(os.environ)
        _clean_env()
        from polymarket_bot.main import app
        self.app = app
        # mix_stderr=False is unsupported on newer typer/click; without it stderr is
        # merged into stdout, which our assertions tolerate.
        try:
            self.runner = CliRunner(mix_stderr=False)
        except TypeError:
            self.runner = CliRunner()

    def tearDown(self):
        _clean_env()
        for k, v in self._snapshot.items():
            os.environ[k] = v
        # Cleanup any snapshot files created during the test.
        for name in ("dry_run_config_snapshot.toml", "live_config_snapshot.toml"):
            p = Path("data") / name
            if p.exists():
                p.unlink()
        # Cleanup default run directory possibly created.
        import shutil
        default_run = Path("data") / "dry_runs" / "default"
        if default_run.exists():
            shutil.rmtree(default_run, ignore_errors=True)

    def test_no_mode_flag_rejects(self):
        result = self.runner.invoke(self.app, ["auto-loop"])
        self.assertNotEqual(result.exit_code, 0)
        combined = (result.stderr or "") + (result.stdout or "")
        self.assertIn("--dry-run or --live", combined)

    def test_both_modes_rejects(self):
        result = self.runner.invoke(self.app, ["auto-loop", "--dry-run", "--live"])
        self.assertNotEqual(result.exit_code, 0)
        combined = (result.stderr or "") + (result.stdout or "")
        self.assertIn("mutually exclusive", combined)

    def test_unknown_profile_rejects(self):
        result = self.runner.invoke(
            self.app, ["auto-loop", "--dry-run", "--profile", "does-not-exist"]
        )
        self.assertNotEqual(result.exit_code, 0)
        combined = (result.stderr or "") + (result.stdout or "")
        self.assertIn("not found", combined.lower())

    def test_dry_run_loads_baseline_profile(self):
        with patch("polymarket_bot.main.smart_money_loop") as loop_mock:
            result = self.runner.invoke(
                self.app, ["auto-loop", "--dry-run", "--profile", "baseline"]
            )
        self.assertEqual(result.exit_code, 0, msg=(result.stderr or "") + (result.stdout or ""))
        loop_mock.assert_called_once()
        settings = loop_mock.call_args.args[0]
        # baseline.toml sets position_pct = 0.10 (10% du cash par trade).
        self.assertAlmostEqual(settings.smart_position_pct, 0.10)
        # baseline.toml sets starting_cash = 20.0 (paper_balance_usd)
        self.assertAlmostEqual(settings.paper_balance_usd, 20.0)

    def test_live_without_yes_aborts_on_non_tty(self):
        with patch("polymarket_bot.race_strategies.grinder_loop") as loop_mock:
            result = self.runner.invoke(
                self.app, ["auto-loop", "--live", "--profile", "grinder"]
            )
        # CliRunner provides a non-TTY stdin -> confirmation refuses.
        self.assertNotEqual(result.exit_code, 0)
        loop_mock.assert_not_called()

    def test_live_with_yes_skips_prompt(self):
        with patch("polymarket_bot.race_strategies.grinder_loop") as loop_mock:
            result = self.runner.invoke(
                self.app,
                ["auto-loop", "--live", "--profile", "grinder", "--yes"],
            )
        self.assertEqual(result.exit_code, 0, msg=(result.stderr or "") + (result.stdout or ""))
        loop_mock.assert_called_once()
        settings = loop_mock.call_args.args[0]
        self.assertTrue(settings.race_weather_only)
        self.assertAlmostEqual(settings.race_weather_forecast_min_edge, 0.02)

    def test_every_research_profile_is_blocked_from_live_execution(self):
        profiles_dir = Path("configs/profiles")
        research_profiles = sorted(
            path.stem
            for path in profiles_dir.glob("*.toml")
            if path.stem not in {"grinder", "grinder_b", "grinder_c"}
        )
        self.assertTrue(research_profiles)

        for profile in research_profiles:
            with self.subTest(profile=profile):
                result = self.runner.invoke(
                    self.app,
                    ["auto-loop", "--live", "--profile", profile, "--yes"],
                )
                self.assertNotEqual(result.exit_code, 0)
                combined = (result.stderr or "") + (result.stdout or "")
                self.assertIn("research-only", combined)

    def test_live_hot_swap_rejects_research_profile(self):
        from polymarket_bot.config import Settings
        from polymarket_bot.main import _maybe_reload_active_profile

        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp):
            data_dir = Path("data")
            data_dir.mkdir()
            active = data_dir / "live_active_profile.json"
            active.write_text(json.dumps({"profile": "smart"}), encoding="utf-8")
            settings = Settings(dry_run=False, live_trading_enabled=True)

            replacement, mtime = _maybe_reload_active_profile(settings, 0.0)

        self.assertIsNone(replacement)
        self.assertGreater(mtime, 0.0)

    def test_dry_run_does_not_apply_live_value_from_profile(self):
        # In dry-run mode the assumed_live_balance_usd from live-90 should still apply,
        # but starting_cash governs the ledger initial cash.
        with patch("polymarket_bot.main.smart_money_loop") as loop_mock:
            result = self.runner.invoke(
                self.app, ["auto-loop", "--dry-run", "--profile", "baseline"]
            )
        self.assertEqual(result.exit_code, 0)
        settings = loop_mock.call_args.args[0]
        self.assertTrue(settings.dry_run)
        self.assertTrue(str(settings.state_path).endswith("data/dry_runs/default/state.json"))




class CliAutoLoopIntegrationTests(unittest.TestCase):
    def setUp(self):
        self._snapshot = dict(os.environ)
        _clean_env()
        from polymarket_bot.main import app
        self.app = app
        try:
            self.runner = CliRunner(mix_stderr=False)
        except TypeError:
            self.runner = CliRunner()

    def tearDown(self):
        _clean_env()
        for k, v in self._snapshot.items():
            os.environ[k] = v
        import shutil
        default_run = Path("data") / "dry_runs" / "default"
        if default_run.exists():
            shutil.rmtree(default_run, ignore_errors=True)

    def test_dry_run_baseline_writes_snapshot(self):
        with patch("polymarket_bot.main.smart_money_loop"):
            result = self.runner.invoke(
                self.app, ["auto-loop", "--dry-run", "--profile", "baseline"]
            )
        self.assertEqual(result.exit_code, 0, msg=(result.stderr or "") + (result.stdout or ""))
        # Snapshot lives in the named-run directory (default).
        snap = Path("data") / "dry_runs" / "default" / "config_snapshot.toml"
        self.assertTrue(snap.is_file(), f"snapshot not found at {snap}")
        content = snap.read_text(encoding="utf-8")
        self.assertIn("# source: baseline.toml", content)
        self.assertIn("[sizing]", content)

    def test_dry_run_override_env_wins_over_profile(self):
        # Profile sets position_pct = 0.0 ; we override via env.
        os.environ["POLYMARKET_SMART_POSITION_PCT"] = "0.33"
        with patch("polymarket_bot.main.smart_money_loop") as loop_mock:
            result = self.runner.invoke(
                self.app, ["auto-loop", "--dry-run", "--profile", "baseline"]
            )
        self.assertEqual(result.exit_code, 0, msg=(result.stderr or "") + (result.stdout or ""))
        settings = loop_mock.call_args.args[0]
        self.assertAlmostEqual(settings.smart_position_pct, 0.33)

    def test_dry_run_starting_cash_from_profile(self):
        # baseline.toml sets starting_cash = 20.0
        with patch("polymarket_bot.main.smart_money_loop") as loop_mock:
            result = self.runner.invoke(
                self.app, ["auto-loop", "--dry-run", "--profile", "baseline"]
            )
        self.assertEqual(result.exit_code, 0)
        settings = loop_mock.call_args.args[0]
        self.assertAlmostEqual(settings.paper_balance_usd, 20.0)


class CliAutoLoopNamedRunTests(unittest.TestCase):
    def setUp(self):
        self._snapshot = dict(os.environ)
        _clean_env()
        from polymarket_bot.main import app
        self.app = app
        try:
            self.runner = CliRunner(mix_stderr=False)
        except TypeError:
            self.runner = CliRunner()

    def tearDown(self):
        _clean_env()
        for k, v in self._snapshot.items():
            os.environ[k] = v
        # Cleanup any run directories created by the tests.
        import shutil
        for d in ("sim1", "sim2", "default"):
            p = Path("data") / "dry_runs" / d
            if p.exists():
                shutil.rmtree(p, ignore_errors=True)

    def test_default_run_name_creates_default_dir(self):
        with patch("polymarket_bot.main.smart_money_loop"):
            result = self.runner.invoke(self.app, ["auto-loop", "--dry-run", "--profile", "baseline"])
        self.assertEqual(result.exit_code, 0, msg=(result.stderr or "") + (result.stdout or ""))
        self.assertTrue((Path("data") / "dry_runs" / "default" / "metadata.json").is_file())

    def test_explicit_run_name_creates_named_dir(self):
        with patch("polymarket_bot.main.smart_money_loop"):
            result = self.runner.invoke(
                self.app, ["auto-loop", "--dry-run", "--run", "sim1", "--profile", "baseline"]
            )
        self.assertEqual(result.exit_code, 0)
        run_dir = Path("data") / "dry_runs" / "sim1"
        self.assertTrue((run_dir / "metadata.json").is_file())
        self.assertTrue((run_dir / "config_snapshot.toml").is_file())

    def test_run_name_validated(self):
        with patch("polymarket_bot.main.smart_money_loop"):
            result = self.runner.invoke(
                self.app, ["auto-loop", "--dry-run", "--run", "bad/name", "--profile", "baseline"]
            )
        self.assertNotEqual(result.exit_code, 0)

    def test_run_rejected_in_live_mode(self):
        with patch("polymarket_bot.main.smart_money_loop") as loop_mock:
            result = self.runner.invoke(
                self.app, ["auto-loop", "--live", "--run", "sim2", "--profile", "live-90", "--yes"]
            )
        self.assertNotEqual(result.exit_code, 0)
        loop_mock.assert_not_called()
        combined = (result.stderr or "") + (result.stdout or "")
        self.assertIn("dry-run only", combined)


if __name__ == "__main__":
    unittest.main()
