from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from swearstats import __version__
from swearstats.analyzer import (
    DAILY_WINDOW_DAYS,
    _length_bucket,
    _streaks,
    analyze,
    load_lexicon,
    parse_boundary,
    parse_timestamp,
    redact_terms,
    serialize,
)
from swearstats.report import write_report


class AnalyzerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.lexicon_path = self.root / "words.tsv"
        self.lexicon_path.write_text(
            "heck\theck\texpletive\t1\nhecking\theck\texpletive\t1\nblast\tblast\texpletive\t2\n",
            encoding="utf-8",
        )
        self.lexicon = load_lexicon([self.lexicon_path])

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def write_jsonl(self, name: str, rows: list[object]) -> Path:
        path = self.root / name
        path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
        return path

    def test_combines_both_sources_and_canonicalizes_inflections(self) -> None:
        claude = self.write_jsonl(
            "claude.jsonl",
            [
                {
                    "display": "What the HECK is this?",
                    "timestamp": 1_725_235_200_000,
                    "sessionId": "claude-a",
                    "project": "/private/project",
                },
                {
                    "display": "A clean follow-up",
                    "timestamp": 1_725_321_600_000,
                    "sessionId": "claude-a",
                },
            ],
        )
        codex = self.write_jsonl(
            "codex.jsonl",
            [
                {"text": "Hecking blast!", "ts": 1_725_408_000, "session_id": "codex-a"},
                {"text": "shellcheck is not heck", "ts": 1_725_494_400, "session_id": "codex-b"},
            ],
        )

        result = analyze([("claude", claude), ("codex", codex)], self.lexicon)
        data = serialize(result, {"claude": claude, "codex": codex}, len(self.lexicon))

        self.assertEqual(data["sources"]["all"]["totals"]["prompts"], 4)
        self.assertEqual(data["sources"]["all"]["totals"]["hits"], 4)
        self.assertEqual(data["sources"]["claude"]["totals"]["hits"], 1)
        self.assertEqual(data["sources"]["codex"]["totals"]["hits"], 3)
        self.assertEqual(data["sources"]["all"]["terms"][0], {"term": "heck", "count": 3})
        self.assertEqual(data["source_meta"]["claude"]["projects"], 1)

    def test_whole_words_avoid_substring_false_positives(self) -> None:
        codex = self.write_jsonl(
            "codex.jsonl",
            [{"text": "shellcheck shell_heck heck", "ts": 1_725_408_000, "session_id": "a"}],
        )
        result = analyze([("codex", codex)], self.lexicon)
        self.assertEqual(result.totals["all"].hits, 2)

    def test_malformed_records_are_skipped_and_counted(self) -> None:
        path = self.root / "codex.jsonl"
        path.write_text('{"text":"heck","ts":1725408000}\nnot json\n{"ts":1}\n', encoding="utf-8")
        result = analyze([("codex", path)], self.lexicon)
        self.assertEqual(result.totals["all"].prompts, 1)
        self.assertEqual(result.malformed["codex"], 2)

    def test_date_window_is_inclusive(self) -> None:
        codex = self.write_jsonl(
            "codex.jsonl",
            [
                {"text": "heck", "ts": "2024-09-01T12:00:00+00:00"},
                {"text": "blast", "ts": "2024-09-02T12:00:00+00:00"},
                {"text": "heck", "ts": "2024-09-03T12:00:00+00:00"},
            ],
        )
        result = analyze(
            [("codex", codex)],
            self.lexicon,
            since=parse_boundary("2024-09-02"),
            until=parse_boundary("2024-09-02", end=True),
        )
        self.assertEqual(result.totals["all"].prompts, 1)
        self.assertEqual(result.terms["all"]["blast"], 1)

    def test_undated_prompts_are_excluded_from_a_requested_window(self) -> None:
        codex = self.write_jsonl(
            "codex.jsonl",
            [
                {"text": "heck"},
                {"text": "blast", "ts": "2024-09-02T12:00:00+00:00"},
            ],
        )

        result = analyze(
            [("codex", codex)],
            self.lexicon,
            since=parse_boundary("2024-09-02"),
            until=parse_boundary("2024-09-02", end=True),
        )

        self.assertEqual(result.totals["all"].prompts, 1)
        self.assertEqual(result.terms["all"]["blast"], 1)
        self.assertEqual(result.undated_excluded["codex"], 1)

    def test_undated_prompts_are_kept_when_no_window_is_requested(self) -> None:
        codex = self.write_jsonl(
            "codex.jsonl",
            [
                {"text": "heck"},
                {"text": "blast", "ts": "2024-09-02T12:00:00+00:00"},
            ],
        )

        result = analyze([("codex", codex)], self.lexicon)

        self.assertEqual(result.totals["all"].prompts, 2)
        self.assertEqual(result.undated_excluded["codex"], 0)

    def test_report_does_not_embed_prompt_text_or_project_path(self) -> None:
        secret = "SUPER_SECRET_PROMPT_TEXT"
        claude = self.write_jsonl(
            "claude.jsonl",
            [
                {
                    "display": f"heck {secret}",
                    "timestamp": 1_725_235_200_000,
                    "project": "/secret/path",
                }
            ],
        )
        result = analyze([("claude", claude)], self.lexicon)
        data = serialize(result, {"claude": claude}, len(self.lexicon))
        report = self.root / "report.html"
        write_report(data, report)
        rendered = report.read_text(encoding="utf-8")
        self.assertNotIn(secret, rendered)
        self.assertNotIn("/secret/path", rendered)
        self.assertIn("Aggregate counts only", rendered)

    def test_one_stale_timestamp_does_not_inflate_the_daily_series(self) -> None:
        codex = self.write_jsonl(
            "codex.jsonl",
            [
                {"text": "heck", "ts": 0},
                {"text": "heck", "ts": "2024-09-03T12:00:00+00:00"},
            ],
        )
        result = analyze([("codex", codex)], self.lexicon)
        data = serialize(result, {"codex": codex}, len(self.lexicon))

        self.assertEqual(len(data["daily"]["all"]), DAILY_WINDOW_DAYS)
        self.assertEqual(data["daily"]["all"][-1]["date"], "2024-09-03")
        self.assertEqual(data["sources"]["all"]["totals"]["prompts"], 2)

    def test_daily_series_covers_short_histories_exactly(self) -> None:
        codex = self.write_jsonl(
            "codex.jsonl",
            [
                {"text": "heck", "ts": "2024-09-01T12:00:00+00:00"},
                {"text": "heck", "ts": "2024-09-03T12:00:00+00:00"},
            ],
        )
        data = serialize(
            analyze([("codex", codex)], self.lexicon), {"codex": codex}, len(self.lexicon)
        )

        self.assertEqual(
            [entry["date"] for entry in data["daily"]["all"]],
            [
                "2024-09-01",
                "2024-09-02",
                "2024-09-03",
            ],
        )

    def test_streaks_are_chronological_per_source_and_combined(self) -> None:
        claude = self.write_jsonl(
            "claude.jsonl",
            [
                {"display": "clean", "timestamp": "2024-09-01T10:00:00+00:00"},
                {"display": "heck", "timestamp": "2024-09-01T12:00:00+00:00"},
            ],
        )
        codex = self.write_jsonl(
            "codex.jsonl",
            [
                {"text": "clean", "ts": "2024-09-01T11:00:00+00:00"},
                {"text": "blast", "ts": "2024-09-01T13:00:00+00:00"},
            ],
        )
        sources = {"claude": claude, "codex": codex}

        data = serialize(analyze(sources.items(), self.lexicon), sources, len(self.lexicon))

        # Interleaved by time: clean, clean, profane, profane.
        self.assertEqual(data["sources"]["all"]["streaks"]["longest_clean"], 2)
        self.assertEqual(data["sources"]["all"]["streaks"]["longest_profane"], 2)
        self.assertEqual(data["sources"]["claude"]["streaks"]["longest_clean"], 1)
        self.assertEqual(data["sources"]["codex"]["streaks"]["longest_profane"], 1)

    def test_lexicon_errors_name_the_offending_file_and_line(self) -> None:
        path = self.root / "broken.tsv"
        path.write_text("heck\theck\texpletive\t1\nblast\tblast\texpletive\thigh\n")

        with self.assertRaises(ValueError) as raised:
            load_lexicon([path])

        message = str(raised.exception)
        self.assertIn(f"{path}:2", message)
        self.assertIn("severity must be 1, 2 or 3", message)

    def test_wordless_prompts_land_in_the_zero_labelled_bucket(self) -> None:
        codex = self.write_jsonl(
            "codex.jsonl",
            [
                {"text": "!!! ???", "ts": "2024-09-01T12:00:00+00:00"},
                {"text": "heck", "ts": "2024-09-02T12:00:00+00:00"},
            ],
        )

        data = serialize(
            analyze([("codex", codex)], self.lexicon), {"codex": codex}, len(self.lexicon)
        )

        first_bucket = data["sources"]["all"]["lengths"][0]
        self.assertEqual(first_bucket["label"], "0–10")
        self.assertEqual(first_bucket["prompts"], 2)
        self.assertEqual(first_bucket["words"], 1)

    def test_aggregate_output_records_the_tool_version(self) -> None:
        codex = self.write_jsonl(
            "codex.jsonl", [{"text": "heck", "ts": "2024-09-02T12:00:00+00:00"}]
        )

        data = serialize(
            analyze([("codex", codex)], self.lexicon), {"codex": codex}, len(self.lexicon)
        )

        self.assertEqual(data["version"], __version__)

    def test_report_states_the_version_that_generated_it(self) -> None:
        codex = self.write_jsonl(
            "codex.jsonl", [{"text": "heck", "ts": "2024-09-02T12:00:00+00:00"}]
        )
        data = serialize(
            analyze([("codex", codex)], self.lexicon), {"codex": codex}, len(self.lexicon)
        )
        report = self.root / "report.html"

        write_report(data, report)

        rendered = report.read_text(encoding="utf-8")
        self.assertIn(f'"version":"{__version__}"', rendered)
        self.assertIn("swear-stats v${DATA.version", rendered)

    def test_public_redaction_keeps_only_first_character(self) -> None:
        codex = self.write_jsonl(
            "codex.jsonl",
            [{"text": "hecking blast", "ts": 1_725_408_000, "session_id": "a"}],
        )
        result = analyze([("codex", codex)], self.lexicon)
        data = serialize(result, {"codex": codex}, len(self.lexicon))

        redact_terms(data)

        rendered = json.dumps(data)
        self.assertNotIn("heck", rendered)
        self.assertNotIn("blast", rendered)
        self.assertEqual(data["sources"]["all"]["terms"][0]["term"], "h███")
        self.assertTrue(data["terms_redacted"])

    def test_bare_slash_commands_are_skipped_but_commands_with_text_count(self) -> None:
        claude = self.write_jsonl(
            "claude.jsonl",
            [
                {"display": "/exit", "timestamp": 1_725_408_000_000},
                {"display": "  /plugin:review-branch  ", "timestamp": 1_725_408_000_000},
                {"display": "/loop fix the heck out of it", "timestamp": 1_725_408_000_000},
                {"display": "/usr/bin/heck", "timestamp": 1_725_408_000_000},
            ],
        )

        result = analyze([("claude", claude)], self.lexicon)
        data = serialize(result, {"claude": claude}, len(self.lexicon))

        self.assertEqual(result.totals["claude"].prompts, 2)
        self.assertEqual(result.totals["claude"].hits, 2)
        self.assertEqual(data["source_meta"]["claude"]["commands_skipped"], 2)

    def test_words_inside_a_pattern_alternation_are_mentions_not_hits(self) -> None:
        codex = self.write_jsonl(
            "codex.jsonl",
            [{"text": "grep -E '(heck|blast)' log; heck, |blast| twice", "ts": 1_725_408_000}],
        )

        result = analyze([("codex", codex)], self.lexicon)
        data = serialize(result, {"codex": codex}, len(self.lexicon))

        self.assertEqual(result.totals["codex"].hits, 1)
        self.assertEqual(result.totals["codex"].words, 8)
        self.assertEqual(data["source_meta"]["codex"]["pattern_mentions"], 3)

    def test_bundled_lexicon_does_not_mistake_a_misspelt_assess_for_profanity(self) -> None:
        bundled = load_lexicon([Path(__file__).parent.parent / "swearstats/data/en.tsv"])

        self.assertNotIn("asses", bundled)
        self.assertIn("ass", bundled)


class LexiconValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def load(self, content: str) -> str:
        path = self.root / "words.tsv"
        path.write_text(content, encoding="utf-8")
        with self.assertRaises(ValueError) as raised:
            load_lexicon([path])
        return str(raised.exception)

    def test_rows_must_have_exactly_four_fields(self) -> None:
        message = self.load("# comment\n\nheck\theck\texpletive\n")
        self.assertIn(":3: expected 4 tab-separated fields", message)

    def test_severity_must_be_within_range(self) -> None:
        self.assertIn(":1: invalid lexicon entry", self.load("heck\theck\texpletive\t4\n"))

    def test_empty_fields_are_rejected(self) -> None:
        self.assertIn(":1: invalid lexicon entry", self.load("heck\t\texpletive\t1\n"))

    def test_a_lexicon_without_entries_is_rejected(self) -> None:
        self.assertEqual(self.load("# only a comment\n"), "the lexicon is empty")


class TimestampParsingTests(unittest.TestCase):
    def test_epoch_seconds_and_milliseconds_agree(self) -> None:
        self.assertEqual(parse_timestamp(1_725_408_000), parse_timestamp(1_725_408_000_000))

    def test_naive_iso_strings_are_read_as_utc(self) -> None:
        parsed = parse_timestamp("2026-01-02T03:04:05")
        assert parsed is not None
        self.assertEqual(parsed, datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc))

    def test_zulu_iso_strings_are_read_as_utc(self) -> None:
        parsed = parse_timestamp("2026-01-02T03:04:05Z")
        assert parsed is not None
        self.assertEqual(parsed, datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc))

    def test_unusable_values_yield_none(self) -> None:
        for value in (None, True, "not a date", 10**30, ["2026-01-02"]):
            with self.subTest(value=value):
                self.assertIsNone(parse_timestamp(value))


class HistoryRecordTests(unittest.TestCase):
    def test_json_values_that_are_not_objects_are_malformed(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            lexicon_path = root / "words.tsv"
            lexicon_path.write_text("heck\theck\texpletive\t1\n", encoding="utf-8")
            history = root / "codex.jsonl"
            history.write_text('[1, 2]\n"text"\n{"text": "heck", "ts": 1725408000}\n')

            result = analyze([("codex", history)], load_lexicon([lexicon_path]))

        self.assertEqual(result.malformed["codex"], 2)
        self.assertEqual(result.totals["codex"].prompts, 1)


class HelperTests(unittest.TestCase):
    def test_length_buckets_cover_every_non_negative_count(self) -> None:
        self.assertEqual(_length_bucket(0), "0–10")
        self.assertEqual(_length_bucket(11), "11–30")
        self.assertEqual(_length_bucket(10**6), "151+")

    def test_a_negative_length_is_rejected(self) -> None:
        with self.assertRaises(AssertionError):
            _length_bucket(-1)

    def test_streaks_ignore_sources_outside_the_requested_keys(self) -> None:
        moment = datetime(2026, 1, 1, tzinfo=timezone.utc)
        events = [(moment, True, "claude"), (moment, False, "codex")]

        streaks = _streaks(events, ["codex"])

        self.assertEqual(streaks, {"codex": {"longest_clean": 1, "longest_profane": 0}})

    def test_invalid_boundaries_name_the_expected_format(self) -> None:
        with self.assertRaisesRegex(ValueError, "use YYYY-MM-DD"):
            parse_boundary("01/02/2026")


if __name__ == "__main__":
    unittest.main()
