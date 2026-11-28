"""Unit tests for manager_cost: folder encoding, id deduplication, windows, pricing, and unknown/missing cases."""
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import helpers  # noqa: F401 - puts app/ on sys.path
from foreman_ui import manager_cost

T0 = datetime(2026, 11, 1, 10, 0, tzinfo=timezone.utc)


def _assistant_line(ts: datetime, msg_id: str | None, model: str, inp=0, out=0, cw=0, cr=0) -> str:
    msg: dict = {
        "model": model,
        "usage": {
            "input_tokens": inp,
            "output_tokens": out,
            "cache_creation_input_tokens": cw,
            "cache_read_input_tokens": cr,
        },
    }
    if msg_id is not None:
        msg["id"] = msg_id
    return json.dumps({"type": "assistant", "timestamp": ts.isoformat().replace("+00:00", "Z"), "message": msg})


class ManagerCostTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.project = self.root / "Code" / "my-app"
        self.project.mkdir(parents=True)

    def tearDown(self):
        self._tmp.cleanup()

    def _write_transcript(self, project_dir: Path, name: str, lines: list[str]) -> Path:
        tdir = manager_cost.transcript_dir(project_dir, self.home)
        tdir.mkdir(parents=True, exist_ok=True)
        path = tdir / name
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def test_folder_name_encoding(self):
        self.assertEqual(manager_cost.encode_project_dir(Path(r"D:\Code\my-app")), "D--Code-my-app")
        self.assertEqual(manager_cost.encode_project_dir(Path("D:/Code/my_app.v2")), "D--Code-my-app-v2")
        expected = self.home / ".claude" / "projects" / "D--Code-my-app"
        self.assertEqual(manager_cost.transcript_dir(Path(r"D:\Code\my-app"), self.home), expected)

    def test_missing_folder_returns_empty_totals(self):
        res = manager_cost.usage_between(self.project, T0, T0 + timedelta(hours=1), self.home)
        self.assertEqual(res, {})
        summary = manager_cost.summarize(res)
        self.assertEqual((summary["total"], summary["requests"], summary["cost_usd"]), (0, 0, None))
        self.assertEqual(summary["cost_label"], "API-equivalent estimate")

    def test_id_deduplication_and_non_assistant_lines(self):
        lines1 = [
            "not json",
            json.dumps({"type": "user", "timestamp": T0.isoformat(), "message": {"role": "user"}}),
            _assistant_line(T0 + timedelta(minutes=1), "msg_1", "claude-sonnet-5-5-20261001", inp=100, out=5, cw=20, cr=50),
            _assistant_line(T0 + timedelta(minutes=1, seconds=1), "msg_1", "claude-sonnet-5-5-20261001", inp=100, out=40, cw=20, cr=50),
            _assistant_line(T0 + timedelta(minutes=2), None, "claude-sonnet-5-5-20261001", inp=10, out=5),
        ]
        lines2 = [
            _assistant_line(T0 + timedelta(minutes=3), "msg_1", "claude-sonnet-5-5-20261001", inp=100, out=40, cw=20, cr=50),
            _assistant_line(T0 + timedelta(minutes=4), "msg_2", "claude-sonnet-5-5-20261001", inp=50, out=10),
        ]
        self._write_transcript(self.project, "session-a.jsonl", lines1)
        self._write_transcript(self.project, "session-b.jsonl", lines2)

        res = manager_cost.usage_between(self.project, T0, T0 + timedelta(minutes=10), self.home)
        self.assertEqual(
            res,
            {
                "claude-sonnet-5-5-20261001": {
                    "input": 160,
                    "output": 55,
                    "cache_write": 20,
                    "cache_read": 50,
                    "requests": 3,
                }
            },
        )

    def test_window_boundaries(self):
        start = T0
        end = T0 + timedelta(minutes=30)
        plus2 = timezone(timedelta(hours=2))
        lines = [
            _assistant_line(start - timedelta(seconds=1), "before", "claude-opus-5-5", inp=999),
            _assistant_line(start, "at_start", "claude-opus-5-5", inp=100, out=10),
            _assistant_line((start + timedelta(minutes=10)).astimezone(plus2), "inside_tz", "claude-opus-5-5", inp=200, out=20),
            _assistant_line(end, "at_end", "claude-opus-5-5", inp=300, out=30),
            _assistant_line(end + timedelta(seconds=1), "after", "claude-opus-5-5", inp=999),
        ]
        self._write_transcript(self.project, "s.jsonl", lines)

        res = manager_cost.usage_between(self.project, start, end, self.home)
        self.assertEqual(res["claude-opus-5-5"], {"input": 600, "output": 60, "cache_write": 0, "cache_read": 0, "requests": 3})
        self.assertEqual(manager_cost.usage_between(self.project, end, start, self.home), {})

    def test_price_table_and_cache_rates(self):
        # Opus 5.5: in 4, out 20, cache_read 0.20, cache_write 5.0 per 1M
        opus = {"input": 1_000_000, "output": 500_000, "cache_write": 200_000, "cache_read": 5_000_000, "requests": 2}
        # 4.0 + 10.0 + 1.0 + 1.0 = 16.0
        self.assertAlmostEqual(manager_cost.model_cost_usd("claude-opus-5-5-20261101", opus), 16.0, places=6)

        # Sonnet 5.5: in 2, out 10, cache_read 0.10, cache_write 2.50 per 1M
        sonnet = {"input": 1_000_000, "output": 1_000_000, "cache_write": 1_000_000, "cache_read": 1_000_000, "requests": 1}
        # 2.0 + 10.0 + 2.50 + 0.10 = 14.60
        self.assertAlmostEqual(manager_cost.model_cost_usd("claude-sonnet-5.5", sonnet), 14.6, places=6)

        # Haiku 5.5: in 0.10, out 0.50, cache_read 0.005, cache_write 0.125 per 1M
        haiku = {"input": 1_000_000, "output": 1_000_000, "cache_write": 1_000_000, "cache_read": 1_000_000, "requests": 1}
        # 0.10 + 0.50 + 0.125 + 0.005 = 0.73
        self.assertAlmostEqual(manager_cost.model_cost_usd("claude-haiku-5-5", haiku), 0.73, places=6)

        summary = manager_cost.summarize({"claude-opus-5-5": opus, "claude-haiku-5-5": haiku})
        self.assertAlmostEqual(summary["cost_usd"], 16.73, places=6)
        self.assertFalse(summary["cost_partial"])
        self.assertEqual(summary["cost_label"], "API-equivalent estimate")

    def test_unknown_model_tokens_only_no_price(self):
        self._write_transcript(
            self.project,
            "u.jsonl",
            [
                _assistant_line(T0 + timedelta(minutes=1), "m1", "custom-model-x", inp=5000, out=1000, cw=200, cr=300),
            ],
        )
        res = manager_cost.usage_between(self.project, T0, T0 + timedelta(minutes=5), self.home)
        self.assertEqual(
            res,
            {"custom-model-x": {"input": 5000, "output": 1000, "cache_write": 200, "cache_read": 300, "requests": 1}},
        )
        summary = manager_cost.summarize(res)
        self.assertEqual(summary["total"], 6500)
        self.assertEqual(summary["requests"], 1)
        self.assertIsNone(summary["cost_usd"])
        self.assertEqual(summary["unpriced_models"], ["custom-model-x"])
        self.assertIsNone(summary["by_model"]["custom-model-x"]["cost_usd"])

        # Mixed known + unknown reports partial cost for the known portion and flags the unknown model.
        mixed = manager_cost.summarize({
            **res,
            "claude-sonnet-5-5": {"input": 1_000_000, "output": 0, "cache_write": 0, "cache_read": 0, "requests": 1},
        })
        self.assertAlmostEqual(mixed["cost_usd"], 2.0, places=6)
        self.assertTrue(mixed["cost_partial"])
        self.assertEqual(mixed["unpriced_models"], ["custom-model-x"])


if __name__ == "__main__":
    unittest.main()
