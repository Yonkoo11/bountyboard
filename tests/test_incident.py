import json
import unittest

from scripts import incident


class FakeGitHub:
    """Remembers issues, and counts the calls that make GitHub send a mail."""

    def __init__(self, issues=()):
        self.issues = list(issues)
        self.mails = 0

    def __call__(self, *args):
        command = args[1]
        if command == "list":
            return json.dumps([issue for issue in self.issues if issue["open"]])
        if command == "create":
            self.mails += 1
            self.issues.append({"number": len(self.issues) + 1, "title": args[args.index("--title") + 1],
                                "author": {"login": "app/github-actions"}, "open": True})
        if command == "close":
            self.mails += 1
            next(issue for issue in self.issues if str(issue["number"]) == args[2])["open"] = False
        return ""


def play(github, *states):
    return [incident.run(state, [], "owner", "https://run.example", github) for state in states]


class IncidentTests(unittest.TestCase):
    def test_one_long_outage_sends_one_alert_and_one_all_clear(self):
        github = FakeGitHub()
        actions = play(github, "ok", "alert", "alert", "crashed", "stale", "alert", "ok", "ok")
        self.assertEqual(actions, ["none", "open", "update", "update", "update", "update", "close", "none"])
        self.assertEqual(github.mails, 2)

    def test_every_kind_of_real_failure_alerts(self):
        for state in incident.BROKEN:
            with self.subTest(state):
                self.assertEqual(play(FakeGitHub(), state), ["open"])

    def test_a_second_outage_alerts_again(self):
        self.assertEqual(play(FakeGitHub(), "alert", "ok", "crashed"), ["open", "close", "open"])

    def test_a_short_hiccup_is_silent_and_does_not_close_an_outage(self):
        self.assertEqual(play(FakeGitHub(), "watching"), ["none"])
        self.assertEqual(play(FakeGitHub(), "alert", "watching"), ["open", "none"])

    def test_a_strangers_issue_with_the_same_title_cannot_silence_the_alert(self):
        stranger = {"number": 1, "title": incident.TITLE, "author": {"login": "someone"}, "open": True}
        self.assertEqual(play(FakeGitHub([stranger]), "alert"), ["open"])

    def test_text_from_other_sites_stays_on_one_indented_line(self):
        text = incident.body("alert", ["bad\n@someone <b>"], "https://run.example")
        self.assertIn("\n    bad @someone <b>\n", text)


if __name__ == "__main__":
    unittest.main()
