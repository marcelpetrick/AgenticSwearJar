from __future__ import annotations

import contextlib
import io
import json
import runpy
import sys
import tempfile
import unittest
import unittest.mock
import warnings
from pathlib import Path

from swearstats import __version__
from swearstats.cli import main


class CliTests(unittest.TestCase):
    def test_prints_its_version_at_startup(self) -> None:
        stdout = io.StringIO()
        with tempfile.TemporaryDirectory() as temp, contextlib.redirect_stdout(stdout):
            root = Path(temp)
            main(
                [
                    "--claude-history",
                    str(root / "missing-claude"),
                    "--codex-history",
                    str(root / "missing-codex"),
                    "--output",
                    str(root / "report.html"),
                ]
            )
        self.assertEqual(stdout.getvalue().splitlines()[0], f"swear-stats {__version__}")

    def test_requires_at_least_one_history(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            status = main(
                [
                    "--claude-history",
                    str(root / "missing-claude"),
                    "--codex-history",
                    str(root / "missing-codex"),
                    "--output",
                    str(root / "report.html"),
                ]
            )
            self.assertEqual(status, 2)
            self.assertFalse((root / "report.html").exists())


class CliEndToEndTests(unittest.TestCase):
    """Exercise the paths a user actually runs, not only the early failures."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.lexicon = self.root / "words.tsv"
        self.lexicon.write_text(
            "heck\theck\texpletive\t1\nblast\tblast\texpletive\t2\n", encoding="utf-8"
        )
        self.claude = self.write_jsonl(
            "claude.jsonl",
            [
                {"display": "what the heck", "timestamp": 1_725_235_200_000, "sessionId": "a"},
                {"display": "a calm question", "timestamp": 1_725_321_600_000, "sessionId": "a"},
            ],
        )
        self.codex = self.write_jsonl(
            "codex.jsonl", [{"text": "blast it", "ts": 1_725_408_000, "session_id": "b"}]
        )
        self.report = self.root / "out" / "report.html"
        self.json_output = self.root / "out" / "report.json"

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def write_jsonl(self, name: str, rows: list[object]) -> Path:
        path = self.root / name
        path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
        return path

    def run_cli(self, *extra: str) -> tuple[int, str]:
        stdout = io.StringIO()
        argv = [
            "--claude-history",
            str(self.claude),
            "--codex-history",
            str(self.codex),
            "--lexicon",
            str(self.lexicon),
            "--replace-lexicon",
            "--output",
            str(self.report),
            *extra,
        ]
        with contextlib.redirect_stdout(stdout):
            status = main(argv)
        return status, stdout.getvalue()

    def test_writes_a_report_and_summarizes_both_sources(self) -> None:
        status, output = self.run_cli()

        self.assertEqual(status, 0)
        self.assertTrue(self.report.is_file())
        rendered = self.report.read_text(encoding="utf-8")
        self.assertIn("Agentic Swear Jar", rendered)
        self.assertIn("Scanned 3 prompts from 2 tools", output)
        self.assertIn("Claude Code:", output)
        self.assertIn("Codex CLI:", output)

    def test_json_output_mirrors_the_report_aggregates(self) -> None:
        status, _ = self.run_cli("--json", str(self.json_output))

        self.assertEqual(status, 0)
        data = json.loads(self.json_output.read_text(encoding="utf-8"))
        self.assertEqual(data["sources"]["all"]["totals"]["prompts"], 3)
        self.assertEqual(data["sources"]["all"]["totals"]["hits"], 2)
        self.assertNotIn("terms_redacted", data)

    def test_redact_terms_reaches_both_outputs(self) -> None:
        status, _ = self.run_cli("--redact-terms", "--json", str(self.json_output))

        self.assertEqual(status, 0)
        data = json.loads(self.json_output.read_text(encoding="utf-8"))
        self.assertTrue(data["terms_redacted"])
        self.assertNotIn("heck", json.dumps(data))
        self.assertNotIn("heck", self.report.read_text(encoding="utf-8"))

    def test_strict_inputs_fails_when_a_history_is_missing(self) -> None:
        self.codex = self.root / "absent.jsonl"

        status, _ = self.run_cli("--strict-inputs")

        self.assertEqual(status, 2)
        self.assertFalse(self.report.exists())

    def test_replace_lexicon_without_a_lexicon_is_rejected(self) -> None:
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            status = main(
                [
                    "--claude-history",
                    str(self.claude),
                    "--codex-history",
                    str(self.codex),
                    "--replace-lexicon",
                    "--output",
                    str(self.report),
                ]
            )
        self.assertEqual(status, 2)
        self.assertFalse(self.report.exists())

    def run_with_stderr(self, *extra: str) -> tuple[int, str, str]:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            status, output = self.run_cli(*extra)
        return status, output, stderr.getvalue()

    def test_the_bundled_lexicon_is_used_by_default(self) -> None:
        self.write_jsonl("claude.jsonl", [{"display": "damn it", "timestamp": 1_725_235_200}])
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            status = main(
                [
                    "--claude-history",
                    str(self.claude),
                    "--codex-history",
                    str(self.root / "absent.jsonl"),
                    "--output",
                    str(self.report),
                ]
            )
        self.assertEqual(status, 0)
        self.assertIn("found 1 matches", stdout.getvalue())

    def test_an_unreadable_lexicon_is_reported(self) -> None:
        self.lexicon = self.root / "missing.tsv"

        status, _, errors = self.run_with_stderr()

        self.assertEqual(status, 2)
        self.assertIn("error:", errors)
        self.assertIn("missing.tsv", errors)
        self.assertFalse(self.report.exists())

    def test_an_invalid_date_is_reported(self) -> None:
        status, _, errors = self.run_with_stderr("--since", "yesterday")

        self.assertEqual(status, 2)
        self.assertIn("use YYYY-MM-DD", errors)

    def test_a_reversed_date_window_is_rejected(self) -> None:
        status, _, errors = self.run_with_stderr("--since", "2026-02-01", "--until", "2026-01-01")

        self.assertEqual(status, 2)
        self.assertIn("--since must be on or before --until", errors)

    def test_undated_prompts_are_announced_when_a_window_excludes_them(self) -> None:
        self.write_jsonl("codex.jsonl", [{"text": "blast it", "session_id": "b"}])

        status, _, errors = self.run_with_stderr("--since", "2024-01-01")

        self.assertEqual(status, 0)
        self.assertIn("excluded 1 prompts without a timestamp", errors)

    def test_a_single_available_source_is_summarized_alone(self) -> None:
        self.claude = self.root / "absent.jsonl"

        status, output, errors = self.run_with_stderr()

        self.assertEqual(status, 0)
        self.assertIn("skipping Claude Code", errors)
        self.assertIn("from 1 tools", output)
        self.assertNotIn("Claude Code:", output)
        self.assertIn("Codex CLI:", output)

    def test_open_hands_the_report_to_the_browser(self) -> None:
        with unittest.mock.patch("webbrowser.open") as browser:
            status, _ = self.run_cli("--open")

        self.assertEqual(status, 0)
        browser.assert_called_once_with(self.report.resolve().as_uri())

    def test_runs_as_a_module_and_as_a_script(self) -> None:
        argv = [
            "swear-stats",
            "--claude-history",
            str(self.claude),
            "--codex-history",
            str(self.codex),
            "--output",
            str(self.report),
        ]
        for module in ("swearstats", "swearstats.cli"):
            with self.subTest(module=module):
                with (
                    unittest.mock.patch.object(sys, "argv", argv),
                    contextlib.redirect_stdout(io.StringIO()),
                    warnings.catch_warnings(),
                    self.assertRaises(SystemExit) as raised,
                ):
                    # runpy warns that swearstats.cli is already imported; that is expected.
                    warnings.simplefilter("ignore", RuntimeWarning)
                    runpy.run_module(module, run_name="__main__", alter_sys=True)
                self.assertEqual(raised.exception.code, 0)


if __name__ == "__main__":
    unittest.main()
