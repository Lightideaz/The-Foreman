"""Get started: the starter prompt that lets the manager agent set a project up."""
import tempfile
import unittest
from pathlib import Path

from foreman_ui import starter
from foreman_ui.commands import DEFAULT_ROOMS_DIR, InvalidInput

OLD_CLI = {"project_flag": False, "update": False}
NEW_CLI = {"project_flag": True, "update": True}
RULES = {
    "en": ["Never push", "Never skip git hooks", "without reading its diff and running verify",
           "reports as claims", "wait for my yes", "wait for my go-ahead", "300 changed lines",
           "installs software or uses the network"],
    "ar": ["لا تدفع (push)", "لا تتجاوز git hooks", "دون قراءة الـ diff وتشغيل verify", "ادعاءات",
           "وانتظر موافقتي", "300 سطر", "يثبّت برامج أو يستخدم الشبكة"],
}


class StarterPromptTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.repo = Path(self._tmp.name) / "my app"
        self.repo.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def prompt(self, lang="en", name="my-app", features=OLD_CLI, rooms=DEFAULT_ROOMS_DIR):
        return starter.starter_prompt(lang, name, str(self.repo), rooms, features)

    def test_both_languages_carry_every_step_and_rule(self):
        for lang, rules in RULES.items():
            text = self.prompt(lang)["text"]
            for rule in rules:
                self.assertIn(rule, text, (lang, rule))
            for part in ("README.md", "OPERATOR-GUIDE.md", "init --repo", "doctor", "PROJECT-NOTES.md", "--verify",
                         "--protect", "--deny", "my-app", self.repo.resolve().as_posix()):
                self.assertIn(part, text, (lang, part))
            self.assertNotRegex(text, r"\{\w+\}")          # every placeholder filled

    def test_uses_project_flag_only_when_the_cli_has_it(self):
        old, new = self.prompt(features=OLD_CLI), self.prompt(features=NEW_CLI)
        self.assertEqual((old["flag"], new["flag"]), ("--room", "--project"))
        self.assertIn('room.py" --room my-app init --repo', old["text"])
        self.assertIn('room.py" --project my-app init --repo', new["text"])

    def test_non_default_rooms_folder_is_named_by_path(self):
        other = Path(self._tmp.name) / "rooms"
        text = self.prompt(rooms=other)["text"]
        self.assertIn(f'--room "{(other / "my-app").as_posix()}"', text)
        self.assertIn((other / "my-app" / "PROJECT-NOTES.md").as_posix(), text)

    def test_bad_input_is_refused(self):
        for name in ("My App", "", "../x", "a" * 41):
            with self.assertRaises(InvalidInput, msg=name):
                self.prompt(name=name)
        with self.assertRaises(InvalidInput):
            starter.starter_prompt("en", "ok", "relative/path", DEFAULT_ROOMS_DIR, OLD_CLI)
        with self.assertRaises(InvalidInput):
            starter.starter_prompt("en", "ok", str(self.repo / "missing"), DEFAULT_ROOMS_DIR, OLD_CLI)
        self.assertIn("Never push", starter.starter_prompt("fr", "ok", str(self.repo), DEFAULT_ROOMS_DIR, OLD_CLI)["text"])

    def test_cli_features_reads_the_installed_parser(self):
        features = starter.cli_features()
        self.assertEqual(set(features), {"project_flag", "update"})
        self.assertTrue(all(isinstance(v, bool) for v in features.values()))


if __name__ == "__main__":
    unittest.main()
