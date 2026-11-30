"""Unit, repo-integration, and dispatch tests for deterministic diff guards."""
import json
import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("GIT_CONFIG_COUNT", "1")
os.environ.setdefault("GIT_CONFIG_KEY_0", "safe.directory")
os.environ.setdefault("GIT_CONFIG_VALUE_0", "*")

from helpers import RoomCase, git, read_run

from connect_room import guards, innerloop, review, selfreview


def _init_repo(root: Path) -> tuple[Path, str]:
    repo = root / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    (repo / "src" / "__init__.py").write_text("", encoding="utf-8", newline="\n")
    (repo / "src" / "math_ops.py").write_text(
        "def add(a, b):\n    return a + b\n",
        encoding="utf-8",
        newline="\n",
    )
    (repo / "tests" / "__init__.py").write_text("", encoding="utf-8", newline="\n")
    (repo / "tests" / "test_math.py").write_text(
        "import unittest\nfrom src.math_ops import add\n\n\n"
        "class MathTest(unittest.TestCase):\n"
        "    def test_add(self):\n"
        "        self.assertEqual(add(2, 3), 5)\n"
        "        self.assertEqual(add(0, 0), 0)\n",
        encoding="utf-8",
        newline="\n",
    )
    git(repo, "init", "-q", "-b", "main")
    for k, v in (("user.name", "Test"), ("user.email", "test@localhost"), ("core.autocrlf", "false")):
        git(repo, "config", k, v)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")
    return repo, git(repo, "rev-parse", "HEAD")


class WeakenedTestsGuardTests(unittest.TestCase):
    def test_r2_assertion_count_drop_positive(self):
        before = (
            "def test_calc():\n"
            "    assert add(1, 2) == 3\n"
            "    assert add(2, 2) == 4\n"
        )
        after = (
            "def test_calc():\n"
            "    assert add(1, 2) == 3\n"
        )
        hits = guards.check_weakened_tests(before, after, "tests/test_calc.py")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["guard"], "TESTS_WEAKENED")
        self.assertEqual(hits[0]["path"], "tests/test_calc.py")
        self.assertIn("2 -> 1", hits[0]["detail"])

        js_before = "test('x', () => {\n  expect(a).toBe(1);\n  assert.equal(b, 2);\n});\n"
        js_after = "test('x', () => {\n  expect(a).toBe(1);\n});\n"
        js_hits = guards.check_weakened_tests(js_before, js_after, "src/x.test.js")
        self.assertEqual(len(js_hits), 1)
        self.assertIn("2 -> 1", js_hits[0]["detail"])

    def test_r2_expected_literal_changed_positive(self):
        before = (
            "class T:\n"
            "    def test_one(self):\n"
            "        self.assertEqual(add(2, 3), 5)\n"
        )
        after = (
            "class T:\n"
            "    def test_one(self):\n"
            "        self.assertEqual(add(2, 3), 6)\n"
        )
        hits = guards.check_weakened_tests(before, after, "tests/test_one.py")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["guard"], "TESTS_WEAKENED")
        self.assertEqual(hits[0]["line"], 3)
        self.assertIn("1 -> 1", hits[0]["detail"])
        self.assertIn("expected literal changed", hits[0]["detail"])

        js_before = "expect(status).toBe('ok');\n"
        js_after = "expect(status).toBe('err');\n"
        js_hits = guards.check_weakened_tests(js_before, js_after, "src/a.spec.ts")
        self.assertEqual(len(js_hits), 1)
        self.assertIn("expected literal changed", js_hits[0]["detail"])

    def test_r2_negative_added_or_unchanged_assertions(self):
        before = (
            "def test_ok():\n"
            "    assert compute(1) == 10\n"
        )
        after = (
            "def test_ok():\n"
            "    # assert comment ignored\n"
            "    assert compute(1) == 10\n"
            "    assert compute(2) == 20\n"
        )
        self.assertEqual(guards.check_weakened_tests(before, after, "tests/test_ok.py"), [])
        self.assertEqual(guards.check_weakened_tests(None, after, "tests/test_new.py"), [])


class PlaceholderCodeGuardTests(unittest.TestCase):
    def test_r3_python_placeholders_positive(self):
        diff = (
            "--- a/src/mod.py\n"
            "+++ b/src/mod.py\n"
            "@@ -1,0 +1,18 @@\n"
            "+def p1():\n"
            "+    pass\n"
            "+\n"
            "+def p2(x: int) -> None:\n"
            "+    ...\n"
            "+\n"
            "+def p3():\n"
            "+    raise NotImplementedError('later')\n"
            "+\n"
            "+def p4():\n"
            "+    # TODO: fill in\n"
            "+    return None\n"
            "+\n"
            "+def p5():\n"
            "+    return []  # TODO\n"
            "+\n"
            "+def p6(\n"
            "+    a: int,\n"
            "+) -> dict:\n"
            "+    '''TODO'''\n"
            "+    return {}\n"
        )
        hits = guards.check_placeholders(diff)
        self.assertEqual(len(hits), 6)
        self.assertTrue(all(h["guard"] == "PLACEHOLDER_CODE" and h["path"] == "src/mod.py" for h in hits))

    def test_r3_js_ts_placeholders_positive(self):
        diff = (
            "--- a/src/ui.ts\n"
            "+++ b/src/ui.ts\n"
            "@@ -1,0 +1,11 @@\n"
            "+export function emptyFn() {}\n"
            "+\n"
            "+const emptyArrow = (x: number) => {\n"
            "+  // nothing yet\n"
            "+};\n"
            "+\n"
            "+class Panel {\n"
            "+  render() {\n"
            "+  }\n"
            "+}\n"
        )
        hits = guards.check_placeholders(diff)
        self.assertEqual(len(hits), 3)
        self.assertTrue(all(h["guard"] == "PLACEHOLDER_CODE" for h in hits))

    def test_r3_negative_real_bodies_and_callbacks(self):
        diff = (
            "--- a/src/real.py\n"
            "+++ b/src/real.py\n"
            "@@ -1,0 +1,6 @@\n"
            "+def find_item(items):\n"
            "+    if not items:\n"
            "+        return None\n"
            "+    return items[0]\n"
            "+\n"
            "+def empty_default():\n"
            "+    return []\n"
            "--- a/src/real.test.js\n"
            "+++ b/src/real.test.js\n"
            "@@ -1,0 +1,4 @@\n"
            "+test('callback', () => {});\n"
            "+function ok() {\n"
            "+  return 42;\n"
            "+}\n"
            "--- a/notes/readme.xyz\n"
            "+++ b/notes/readme.xyz\n"
            "@@ -1,0 +1,2 @@\n"
            "+def ignored() { }\n"
        )
        self.assertEqual(guards.check_placeholders(diff), [])


class DiffBloatGuardTests(unittest.TestCase):
    def test_r4_line_and_file_bloat_positive(self):
        big_lines = "\n".join(f"+x_{i} = {i}" for i in range(401))
        big_diff = (
            "--- a/src/big.py\n"
            "+++ b/src/big.py\n"
            "@@ -1,1 +1,401 @@\n"
            "-old = 0\n"
            f"{big_lines}\n"
        )
        hits = guards.check_bloat(big_diff)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["guard"], "DIFF_BLOAT")

        many_files = "\n".join(
            f"--- a/src/f{i}.py\n+++ b/src/f{i}.py\n@@ -1,0 +1,1 @@\n+x = {i}\n"
            for i in range(16)
        )
        hits_files = guards.check_bloat(many_files)
        self.assertEqual(len(hits_files), 1)
        self.assertIn("16 files changed", hits_files[0]["detail"])

    def test_r4_unmapped_files_positive(self):
        diff = (
            "--- a/src/a.py\n+++ b/src/a.py\n@@ -1,0 +1,1 @@\n+a = 1\n"
            "--- a/src/extra.py\n+++ b/src/extra.py\n@@ -1,0 +1,1 @@\n+b = 2\n"
        )
        rmap = {"ids": ["R1"], "rows": [{"id": "R1", "files": ["./src/a.py"], "tests": ["test_a"], "check": "ok"}]}
        hits = guards.check_bloat(diff, requirement_map=rmap)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["guard"], "DIFF_BLOAT")
        self.assertEqual(hits[0]["path"], "src/extra.py")

    def test_r4_negative_within_thresholds_and_none_map(self):
        lines_400 = "\n".join(f"+x_{i} = {i}" for i in range(400))
        diff_400 = f"--- a/src/a.py\n+++ b/src/a.py\n@@ -1,0 +1,400 @@\n{lines_400}\n"
        self.assertEqual(guards.check_bloat(diff_400, requirement_map=None), [])

        lines_410 = "\n".join(f"+x_{i} = {i}" for i in range(410))
        dels_60 = "\n".join(f"-y_{i} = {i}" for i in range(60))
        balanced = f"--- a/src/a.py\n+++ b/src/a.py\n@@ -1,60 +1,410 @@\n{dels_60}\n{lines_410}\n"
        rmap = [{"id": "R1", "files": ["src/a.py"], "tests": ["test_a"]}]
        self.assertEqual(guards.check_bloat(balanced, requirement_map=rmap), [])


class OrphanCodeGuardTests(unittest.TestCase):
    def test_r5_orphan_symbols_and_files_positive(self):
        diff = (
            "--- /dev/null\n"
            "+++ b/src/orphan_mod.py\n"
            "@@ -0,0 +1,5 @@\n"
            "+def unused_fn():\n"
            "+    return 1\n"
            "+class UnusedClass:\n"
            "+    pass\n"
            "--- a/src/api.ts\n"
            "+++ b/src/api.ts\n"
            "@@ -1,0 +1,2 @@\n"
            "+export function unusedJs() { return 1; }\n"
        )
        corpus = {"src/main.py": "print('hello')\n"}
        hits = guards.check_orphans(diff, corpus)
        names = {(h["guard"], h["path"], h["line"]) for h in hits}
        self.assertEqual(len(hits), 4)
        self.assertIn(("ORPHAN_CODE", "src/orphan_mod.py", None), names)
        self.assertIn(("ORPHAN_CODE", "src/orphan_mod.py", 1), names)
        self.assertIn(("ORPHAN_CODE", "src/orphan_mod.py", 3), names)
        self.assertIn(("ORPHAN_CODE", "src/api.ts", 1), names)

    def test_r5_negative_referenced_and_test_files(self):
        diff = (
            "--- /dev/null\n"
            "+++ b/src/util.py\n"
            "@@ -0,0 +1,4 @@\n"
            "+def used_fn():\n"
            "+    return 1\n"
            "--- /dev/null\n"
            "+++ b/src/__init__.py\n"
            "@@ -0,0 +1,1 @@\n"
            "+# init\n"
            "--- /dev/null\n"
            "+++ b/tests/test_util.py\n"
            "@@ -0,0 +1,2 @@\n"
            "+def test_something():\n"
            "+    assert True\n"
        )
        corpus = {"src/app.py": "from src.util import used_fn\nused_fn()\n"}
        self.assertEqual(guards.check_orphans(diff, corpus), [])


class DependencyAndImportGuardTests(unittest.TestCase):
    def test_r6_new_dependencies_positive_and_negative(self):
        pkg_diff = (
            "--- a/package.json\n"
            "+++ b/package.json\n"
            "@@ -2,8 +2,10 @@\n"
            '  "scripts": {\n'
            '+    "lint": "eslint ."\n'
            "   },\n"
            '  "dependencies": {\n'
            '+    "axios": "^1.7.0",\n'
            '    "lodash": "^4.17.21"\n'
            "   },\n"
            '  "devDependencies": {\n'
            '+    "vitest": "^2.0.0"\n'
            "   }\n"
            "--- a/requirements.txt\n"
            "+++ b/requirements.txt\n"
            "@@ -1,1 +1,2 @@\n"
            " pytest==8.0.0\n"
            "+requests>=2.32\n"
            "--- a/pyproject.toml\n"
            "+++ b/pyproject.toml\n"
            "@@ -4,1 +4,2 @@\n"
            " dependencies = [\n"
            '+  "httpx>=0.27",\n'
            " ]\n"
        )
        hits = guards.check_new_dependencies(pkg_diff)
        found = {(h["path"], h["detail"]) for h in hits}
        self.assertEqual(len(hits), 4)
        self.assertTrue(any("axios" in d for _, d in found))
        self.assertTrue(any("vitest" in d for _, d in found))
        self.assertTrue(any("requests" in d for _, d in found))
        self.assertTrue(any("httpx" in d for _, d in found))
        self.assertFalse(any("lint" in d for _, d in found))

        # Updating an existing dependency version must not trigger NEW_DEPENDENCY.
        base_m = {"package.json": '{"dependencies": {"lodash": "^4.17.0"}}'}
        head_m = {"package.json": '{"dependencies": {"lodash": "^4.17.21"}}'}
        self.assertEqual(guards.check_new_dependencies("", base_manifests=base_m, head_manifests=head_m), [])

    def test_r6_phantom_imports_positive_and_negative(self):
        diff = (
            "--- a/src/worker.py\n"
            "+++ b/src/worker.py\n"
            "@@ -1,0 +1,6 @@\n"
            "+import json\n"
            "+from pathlib import Path\n"
            "+from . import sibling\n"
            "+import my_local_pkg\n"
            "+import declared_pkg\n"
            "+from ghost_pkg import magic\n"
            "--- a/src/web.ts\n"
            "+++ b/src/web.ts\n"
            "@@ -1,0 +1,5 @@\n"
            "+import fs from 'node:fs';\n"
            "+import path from 'path';\n"
            "+import { helper } from './helper';\n"
            "+import axios from 'axios';\n"
            "+const nope = require('phantom-js-lib');\n"
        )
        hits = guards.check_phantom_imports(diff, declared_deps={"declared-pkg", "axios"}, local_modules={"my_local_pkg"})
        self.assertEqual(len(hits), 2)
        self.assertEqual(hits[0]["guard"], "PHANTOM_IMPORT")
        self.assertIn("ghost_pkg", hits[0]["detail"])
        self.assertEqual(hits[1]["guard"], "PHANTOM_IMPORT")
        self.assertIn("phantom-js-lib", hits[1]["detail"])


class SecretInDiffGuardTests(unittest.TestCase):
    def test_r7_known_secret_shapes_and_redaction(self):
        aws = "AKIA" + "IOSFODNN7EXAMPLE"
        stripe = "sk_live_" + "51H8abcdef123456"
        gh = "ghp_" + "1234567890abcdef1234"
        slack = "xoxb-" + "1234567890-abcdef"
        pem = "-----BEGIN RSA " + "PRIVATE KEY-----"
        gkey = "AIza" + "SyA1234567890abcdefGHIJKLMNOPQRSTUV"
        diff = (
            "--- a/src/cfg.py\n"
            "+++ b/src/cfg.py\n"
            "@@ -1,0 +1,6 @@\n"
            f'+A = "{aws}"\n'
            f'+B = "{stripe}"\n'
            f'+C = "{gh}"\n'
            f'+D = "{slack}"\n'
            f'+E = "{pem}"\n'
            f'+F = "{gkey}"\n'
        )
        hits = guards.check_secrets(diff)
        self.assertEqual(len(hits), 6)
        for secret_val, hit in zip((aws, stripe, gh, slack, pem, gkey), hits):
            self.assertEqual(hit["guard"], "SECRET_IN_DIFF")
            self.assertIn(secret_val[:4], hit["detail"])
            self.assertNotIn(secret_val, hit["detail"])

    def test_r7_high_entropy_secret_assignment_positive_and_negative(self):
        high = "".join(chr(33 + (i * 11) % 90) for i in range(40)).replace('"', "x").replace("\\", "y")
        low = "a" * 40
        short = "Kx9mP2vQ7nR4"
        diff = (
            "--- a/src/auth.py\n"
            "+++ b/src/auth.py\n"
            "@@ -1,4 +1,5 @@\n"
            f'-old_secret = "{high}"\n'
            f'+api_token = "{high}"\n'
            f'+placeholder_key = "{low}"\n'
            f'+short_token = "{short}"\n'
            f'+unrelated_hash = "{high}"\n'
        )
        hits = guards.check_secrets(diff)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["guard"], "SECRET_IN_DIFF")
        self.assertIn(high[:4], hits[0]["detail"])
        self.assertNotIn(high, hits[0]["detail"])

    def test_r7_secret_in_diff_is_blocking(self):
        self.assertIn("SECRET_IN_DIFF", innerloop.BLOCKING)
        self.assertIn("SECRET_IN_DIFF", selfreview.BLOCKING)
        cfg = {"verify": {"review_pass": True}, "policy": {"shadow": []}}
        round_rec = {
            "run_status": "COMPLETED",
            "agent_status": "DONE",
            "git": {"snapshot": "COMMITTED", "snapshot_sha": "abc1234"},
            "warnings": ["SECRET_IN_DIFF"],
        }
        self.assertFalse(selfreview.should_run(cfg, round_rec))

    def test_r7_fixture_url_and_markers_in_test_file_report_nonblocking_fixture(self):
        self.assertNotIn("SECRET_IN_TEST_FIXTURE", innerloop.BLOCKING)
        self.assertNotIn("SECRET_IN_TEST_FIXTURE", selfreview.BLOCKING)
        self.assertIn("SECRET_IN_TEST_FIXTURE", guards.WARNING_GUARDS)
        self.assertIn("SECRET_IN_TEST_FIXTURE", review.WARNING_TEXT)

        aws_example = "AKIA" + "IOSFODNN7EXAMPLE"
        stripe_test = "sk_live_" + "TEST_12345678"
        gh_fake = "ghp_" + "FAKE1234567890"
        slack_dummy = "xoxb-" + "DUMMY-123456"
        secret_marker = "SECRET_" + "AbCdEfGhIjKlMnOpQrStUvWxYz123456"
        diff = (
            "--- a/tests/test_auth.py\n"
            "+++ b/tests/test_auth.py\n"
            "@@ -1,0 +1,7 @@\n"
            '+callback_token = "https://example.com/oauth/callback?token=AbCdEfGhIjKlMnOpQrStUvWxYz123456"\n'
            '+local_token = "http://localhost:8080/webhook?secret=XyZ9876543210AbCdEfGhIjKlMnOpQrS"\n'
            f'+AWS_KEY = "{aws_example}"\n'
            f'+STRIPE_KEY = "{stripe_test}"\n'
            f'+GH_TOKEN = "{gh_fake}"\n'
            f'+SLACK_TOKEN = "{slack_dummy}"\n'
            f'+API_SECRET = "{secret_marker}"\n'
        )
        hits = guards.check_secrets(diff)
        self.assertEqual(len(hits), 7)
        self.assertTrue(all(h["guard"] == "SECRET_IN_TEST_FIXTURE" for h in hits))

        cfg = {"verify": {"review_pass": True}, "policy": {"shadow": []}}
        round_rec = {
            "run_status": "COMPLETED",
            "agent_status": "DONE",
            "git": {"snapshot": "COMMITTED", "snapshot_sha": "abc1234"},
            "warnings": ["SECRET_IN_TEST_FIXTURE"],
        }
        self.assertTrue(selfreview.should_run(cfg, round_rec))

    def test_r7_real_looking_key_in_test_file_or_mixed_stays_secret_in_diff(self):
        real_stripe = "sk_live_" + "51H8abcdef123456"
        high_val = "".join(chr(33 + (i * 11) % 90) for i in range(40)).replace('"', "x").replace("\\", "y")
        test_real_diff = (
            "--- a/tests/test_auth.py\n"
            "+++ b/tests/test_auth.py\n"
            "@@ -1,0 +1,2 @@\n"
            f'+STRIPE_KEY = "{real_stripe}"\n'
            f'+test_api_key = "{high_val}"\n'
        )
        hits = guards.check_secrets(test_real_diff)
        self.assertEqual(len(hits), 2)
        self.assertTrue(all(h["guard"] == "SECRET_IN_DIFF" for h in hits))

        mixed_diff = (
            "--- a/tests/test_auth.py\n"
            "+++ b/tests/test_auth.py\n"
            "@@ -1,0 +1,1 @@\n"
            '+callback_token = "https://example.com/oauth/callback?token=AbCdEfGhIjKlMnOpQrStUvWxYz123456"\n'
            "--- a/src/prod.py\n"
            "+++ b/src/prod.py\n"
            "@@ -1,0 +1,1 @@\n"
            '+prod_token = "https://example.com/oauth/callback?token=AbCdEfGhIjKlMnOpQrStUvWxYz123456"\n'
        )
        mixed_hits = guards.check_secrets(mixed_diff)
        self.assertEqual(len(mixed_hits), 2)
        self.assertTrue(all(h["guard"] == "SECRET_IN_DIFF" for h in mixed_hits))


class GuardsRepoIntegrationTests(unittest.TestCase):
    def test_r1_check_repo_diff_returns_guard_shape_and_skips_unknown_lang(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            repo, base_sha = _init_repo(Path(d))
            self.assertEqual(guards.check(repo, base_sha, base_sha, ["src/", "tests/"]), [])

            (repo / "requirements.txt").write_text("httpx>=0.27\n", encoding="utf-8", newline="\n")
            (repo / "src" / "math_ops.py").write_text(
                "import json\n"
                "import httpx\n"
                "import phantom_lib\n\n"
                "def add(a, b):\n    return a + b\n\n"
                "def unused_helper():\n    pass\n",
                encoding="utf-8",
                newline="\n",
            )
            (repo / "tests" / "test_math.py").write_text(
                "import unittest\nfrom src.math_ops import add\n\n\n"
                "class MathTest(unittest.TestCase):\n"
                "    def test_add(self):\n"
                "        self.assertEqual(add(2, 3), 99)\n",
                encoding="utf-8",
                newline="\n",
            )
            (repo / "data.xyz").write_text("opaque unknown language\n", encoding="utf-8", newline="\n")
            git(repo, "add", "-A")
            git(repo, "commit", "-qm", "round changes")
            head_sha = git(repo, "rev-parse", "HEAD")

            rmap = {
                "ids": ["R1"],
                "rows": [{"id": "R1", "files": ["src/math_ops.py", "tests/test_math.py"], "tests": ["test_add"]}],
            }
            findings = guards.check(repo, base_sha, head_sha, ["src/", "tests/"], requirement_map=rmap)
            for f in findings:
                self.assertEqual(set(f.keys()), {"guard", "path", "line", "detail"})

            by_guard = {f["guard"]: f for f in findings}
            self.assertIn("TESTS_WEAKENED", by_guard)
            self.assertIn("2 -> 1", by_guard["TESTS_WEAKENED"]["detail"])
            self.assertIn("PLACEHOLDER_CODE", by_guard)
            self.assertIn("ORPHAN_CODE", by_guard)
            self.assertIn("NEW_DEPENDENCY", by_guard)
            self.assertIn("PHANTOM_IMPORT", by_guard)
            self.assertNotIn("httpx", by_guard["PHANTOM_IMPORT"]["detail"])
            self.assertIn("phantom_lib", by_guard["PHANTOM_IMPORT"]["detail"])
            bloat_paths = [f["path"] for f in findings if f["guard"] == "DIFF_BLOAT"]
            self.assertIn("requirements.txt", bloat_paths)
            self.assertIn("data.xyz", bloat_paths)


class GuardsDispatchTests(RoomCase):
    def test_r8_r9_dispatch_records_guards_warnings_notices_and_review_md(self):
        toml = self.room / "room.toml"
        toml.write_text(
            toml.read_text(encoding="utf-8").replace(
                'room_run = "after_round"',
                'room_run = "after_round"\nreview_pass = true',
            ),
            encoding="utf-8",
        )
        tid = self.new_task(allowed=("src/",))
        code, _, err = self.dispatch(tid, "guards_trip")
        self.assertEqual(code, 0, err)

        run = read_run(self.room, tid)
        self.assertIsInstance(run.get("guards"), list)
        guard_names = {g["guard"] for g in run["guards"]}
        self.assertEqual(guard_names, {"PLACEHOLDER_CODE", "ORPHAN_CODE", "PHANTOM_IMPORT", "SECRET_IN_DIFF"})

        self.assertIn("PLACEHOLDER_CODE", run["warnings"])
        self.assertIn("SECRET_IN_DIFF", run["warnings"])
        self.assertIn("ORPHAN_CODE", run["notices"])
        self.assertIn("PHANTOM_IMPORT", run["notices"])
        self.assertEqual(run["verdict_hint"], "NEEDS_ATTENTION")
        self.assertIsNone(run["review_pass"])

        brief = (self.room / "tasks" / tid / "rounds" / "1" / "review.md").read_text(encoding="utf-8")
        self.assertIn("## Guards", brief)
        self.assertIn("SECRET_IN_DIFF", brief)
        self.assertIn("PLACEHOLDER_CODE", brief)
        self.assertIn("AKIA...", brief)
        self.assertNotIn("IOSFODNN7EXAMPLE", brief)

    def test_r1_dispatch_fixture_url_in_test_file_runs_review_and_warns_nonblocking(self):
        toml = self.room / "room.toml"
        toml.write_text(
            toml.read_text(encoding="utf-8").replace(
                'room_run = "after_round"',
                'room_run = "after_round"\nreview_pass = true',
            ),
            encoding="utf-8",
        )
        tid = self.new_task(allowed=("tests/", "src/"))
        code, _, err = self.dispatch(tid, "secret_test_fixture")
        self.assertEqual(code, 0, err)

        run = read_run(self.room, tid)
        self.assertIn("SECRET_IN_TEST_FIXTURE", run["warnings"])
        self.assertNotIn("SECRET_IN_DIFF", run["warnings"])
        self.assertIsNotNone(run["review_pass"])


if __name__ == "__main__":
    unittest.main()
