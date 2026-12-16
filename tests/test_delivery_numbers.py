import base64
import json
import os
import re
import unittest
import unittest.mock
from datetime import date, datetime, timedelta, timezone

from fakes import ActionsEnv, FakeGitHub
from ci_policy import delivery_numbers as dn
from ci_policy import gh

TODAY = date(2030, 1, 15)
NOW = datetime(2030, 1, 15, 12, 0, tzinfo=timezone.utc)
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def pr(minutes, green=True):
    merged = datetime(2030, 1, 10, 10, 0) + timedelta(minutes=minutes)
    return {"created_at": "2030-01-10T10:00:00Z", "first_green": green,
            "merged_at": merged.strftime("%Y-%m-%dT%H:%M:%SZ")}


class EvaluateTests(unittest.TestCase):
    def test_normal_week(self):
        n = dn.evaluate([pr(20), pr(30), pr(40), pr(50), pr(300, green=False)], 2, [], TODAY)
        self.assertEqual(n["crossed"], [])
        self.assertEqual((n["merges"], n["open_prs"], n["first_green"]), (5, 2, 4))
        self.assertEqual(n["median_minutes"], 40.0)
        self.assertEqual(n["median_minutes_first_green"], 35.0)
        self.assertEqual(n["first_green_percent"], 80.0)

    def test_slow_median_counts_first_time_green_only(self):
        n = dn.evaluate([pr(90), pr(100), pr(110)], 0, None, TODAY)
        self.assertEqual(len(n["crossed"]), 1)
        self.assertIn("100.0 minutes (limit 60)", n["crossed"][0])
        # A slow PR that was not green the first time does not move this limit.
        slow_red = dn.evaluate([pr(10), pr(20), pr(30), pr(40), pr(900, green=False)], 0, None, TODAY)
        self.assertEqual(slow_red["crossed"], [])
        self.assertEqual(dn.evaluate([pr(90)], 0, None, TODAY, max_median_minutes=120)["crossed"], [])

    def test_low_green_share(self):
        n = dn.evaluate([pr(10), pr(10), pr(10, green=False), pr(10, green=False)], 0, None, TODAY)
        self.assertEqual(len(n["crossed"]), 1)
        self.assertIn("50.0% of merged", n["crossed"][0])
        none_green = dn.evaluate([pr(10, green=False)], 0, None, TODAY)
        self.assertIsNone(none_green["median_minutes_first_green"])
        self.assertEqual(len(none_green["crossed"]), 1)   # the share, never the empty median

    def test_expired_quarantine_entry(self):
        q = [{"id": "a", "expires": "2030-01-14"}, {"id": "b", "expires": "2030-01-15"},
             {"id": "c", "expires": "2031-01-01"}]
        n = dn.evaluate([pr(10)], 0, q, TODAY)
        self.assertEqual((n["quarantine_entries"], n["quarantine_expired"]), (3, 1))
        self.assertEqual(n["crossed"], ["1 quarantine entries are past their expiry date."])

    def test_zero_merges_with_open_prs(self):
        n = dn.evaluate([], 3, None, TODAY)
        self.assertEqual(n["crossed"], ["No merges in the window while 3 pull requests are open."])
        self.assertIsNone(n["first_green_percent"])

    def test_zero_merges_and_none_open_is_quiet(self):
        n = dn.evaluate([], 0, None, TODAY)
        self.assertEqual(n["crossed"], [])
        self.assertEqual((n["merges"], n["median_minutes"], n["first_green_percent"]), (0, None, None))
        self.assertIn("No limit crossed.", dn.render(n, 7))

    def test_empty_or_missing_quarantine_list(self):
        for q in (None, [], dn.parse_quarantine("[]")):
            n = dn.evaluate([pr(10)], 0, q, TODAY)
            self.assertEqual((n["quarantine_entries"], n["quarantine_expired"], n["crossed"]),
                             (0, 0, []))

    def test_malformed_quarantine_file_fails_loudly(self):
        for text in ("", "not json", "{}", '[{"expires": "2030-01-01"}]', '[{"id": "a"}]',
                     '[{"id": "a", "expires": "soon"}]', '["a"]'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                dn.parse_quarantine(text)


def routes(pulls, runs, open_prs=(), issues=(), quarantine=None):
    def list_pulls(params):
        if params["state"] == "open":
            return list(open_prs)
        return pulls if params["page"] == 1 else []
    r = {"GET /repos/o/r": {"default_branch": "main"}, "GET /repos/o/r/pulls": list_pulls,
         "GET /repos/o/r/pulls/*": [{"sha": "a" * 40}],
         "GET /repos/o/r/commits/*": {"check_runs": runs},
         "GET /repos/o/r/issues": list(issues),
         "POST /repos/o/r/labels": {}, "POST /repos/o/r/issues": {"number": 9},
         "POST /repos/o/r/issues/*": {}, "PATCH /repos/o/r/issues/*": {}}
    if quarantine is not None:
        r["GET /repos/o/r/contents/q.json"] = {"content": base64.b64encode(quarantine.encode()).decode()}
    return r


MERGED = {"number": 4, "created_at": "2030-01-14T10:00:00Z", "merged_at": "2030-01-14T10:30:00Z",
          "updated_at": "2030-01-14T10:30:00Z", "title": "SECRET-TITLE",
          "head": {"ref": "SECRET-BRANCH"}, "user": {"login": "SECRET-AUTHOR"}}
OLD = dict(MERGED, number=3, merged_at="2029-12-01T10:00:00Z", updated_at="2029-12-01T10:00:00Z")


class WrapperTests(unittest.TestCase):
    def run_it(self, api, inputs=None):
        with ActionsEnv({}, inputs or {}) as env:
            n = dn.run(api, "o/r", NOW)
            return n, env.summary()

    def test_green_week_closes_the_open_issue(self):
        api = FakeGitHub(routes([MERGED, OLD], [{"conclusion": "success"}], issues=[{"number": 5}]))
        n, summary = self.run_it(api)
        self.assertEqual((n["merges"], n["first_green"], n["crossed"]), (1, 1, []))
        self.assertIn(("PATCH", "/repos/o/r/issues/5"), [c[:2] for c in api.calls])
        self.assertIn("closed #5", summary)

    def test_a_failed_check_run_opens_an_issue_with_numbers_only(self):
        api = FakeGitHub(routes([MERGED], [{"conclusion": "success"}, {"conclusion": "timed_out"}],
                                quarantine='[{"id": "x", "expires": "2029-01-01"}]'))
        n, _ = self.run_it(api, {"quarantine-file": "q.json"})
        self.assertEqual((n["first_green"], n["quarantine_expired"], len(n["crossed"])), (0, 1, 2))
        path, issue = api.posts[-1]
        self.assertEqual((path, issue["title"], issue["labels"]),
                         ("/repos/o/r/issues", dn.TITLE, ["delivery"]))
        self.assertNotRegex(issue["body"], r"SECRET|http|#\d")

    def test_api_failure_fails_the_job_and_is_never_zero_merges(self):
        r = routes([MERGED], [], open_prs=[{}])
        r["GET /repos/o/r/pulls"] = gh.GitHubError("HTTP 502", 502)
        api = FakeGitHub(r)
        env = ActionsEnv({}, extra={"GITHUB_REPOSITORY": "o/r"})
        with env, unittest.mock.patch.object(gh, "GitHub", return_value=api):
            self.assertEqual(dn.main(), 1)
        self.assertIn("/repos/o/r/pulls", [c[1] for c in api.calls])
        self.assertEqual(api.posts, [])

    def test_a_set_but_malformed_quarantine_file_fails(self):
        api = FakeGitHub(routes([MERGED], [], quarantine="{oops"))
        with self.assertRaises(ValueError):
            self.run_it(api, {"quarantine-file": "q.json"})
        self.assertEqual(api.posts, [])


class WiringTests(unittest.TestCase):
    def test_every_input_reaches_the_script_and_the_example_grants_the_permissions(self):
        def read(*parts):
            with open(os.path.join(ROOT, *parts), encoding="utf-8") as f:
                return f.read()
        text = read(".github", "workflows", "delivery-numbers.yml")
        inputs = re.findall(r"^      ([a-z-]+):\n", text, re.M)
        self.assertEqual(len(inputs), 7)
        for name in inputs[2:]:
            env = "INPUT_" + name.upper().replace("-", "_")
            self.assertIn(f"{env}: ${{{{ inputs.{name} }}}}", text)
        example = read("examples", "delivery-numbers.yml")
        for scope in ("contents: read", "pull-requests: read", "checks: read", "issues: write"):
            self.assertIn(scope, text)
            self.assertIn(scope, example)
        self.assertRegex(example, r"schedule:\n\s+- cron: ")


if __name__ == "__main__":
    unittest.main()
