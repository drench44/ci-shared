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
    return {"pushed_at": "2030-01-10T10:00:00Z", "first_green": green,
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

    def test_a_merge_stamped_before_the_last_push_counts_as_zero_minutes(self):
        early = dict(pr(0), pushed_at="2030-01-10T10:05:00Z")
        self.assertEqual(dn.evaluate([early], 0, None, TODAY)["median_minutes"], 0.0)

    def test_the_labels_say_last_push_to_merge(self):
        text = dn.render(dn.evaluate([pr(90)], 0, None, TODAY), 7)
        self.assertIn("| Median last push to merge, minutes | 90.0 |", text)
        self.assertIn("Median last push to merge for first-time-green pull requests is 90.0 minutes", text)
        self.assertNotIn("open to merge", text)

    def test_malformed_quarantine_file_fails_loudly(self):
        for text in ("", "not json", "{}", '[{"expires": "2030-01-01"}]', '[{"id": "a"}]',
                     '[{"id": "a", "expires": "soon"}]', '["a"]'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                dn.parse_quarantine(text)


class LastPushTests(unittest.TestCase):
    PR = {"created_at": "2030-01-14T09:00:00Z"}

    @staticmethod
    def commit(stamp):
        return {"sha": "a" * 40, "commit": {"committer": {"date": stamp}}}

    def test_the_newest_committed_date_wins(self):
        commits = [self.commit("2030-01-14T09:30:00Z"), self.commit("2030-01-14T11:00:00Z"),
                   self.commit("2030-01-14T10:00:00Z")]
        self.assertEqual(dn.last_push(self.PR, commits), "2030-01-14T11:00:00Z")

    def test_a_pull_request_opened_after_its_last_commit_starts_at_opening(self):
        self.assertEqual(dn.last_push(self.PR, [self.commit("2030-01-13T08:00:00Z")]), "2030-01-14T09:00:00Z")
        self.assertEqual(dn.last_push(self.PR, []), "2030-01-14T09:00:00Z")

    def test_offsets_are_compared_as_times_not_text(self):
        # 10:30 at +02:00 is 08:30 UTC, before the opening.
        self.assertEqual(dn.last_push(self.PR, [self.commit("2030-01-14T10:30:00+02:00")]), "2030-01-14T09:00:00Z")

    def test_a_commit_without_a_committed_date_raises(self):
        for bad in ({"sha": "a"}, {"sha": "a", "commit": {}}, {"sha": "a", "commit": {"committer": {}}}):
            with self.subTest(bad=bad), self.assertRaises(KeyError):
                dn.last_push(self.PR, [bad])


class ReleaseBranchTests(unittest.TestCase):
    def test_only_release_slash_date_dash_time_is_a_release(self):
        for ref, release in [("release/20300114-093000", True), ("release/2030-01-14", False),
                             ("release/20300114-0930", False), ("release/20300114-093000x", False),
                             ("xrelease/20300114-093000", False), ("my/release/20300114-093000", False),
                             ("release/20300114_093000", False), ("Release/20300114-093000", False),
                             ("release/20300114-093000\n", False), ("feature", False)]:
            with self.subTest(ref=ref):
                self.assertIs(dn.is_release({"head": {"ref": ref}}), release)

    def test_an_unreadable_head_branch_is_counted(self):
        for p in ({}, {"head": None}, {"head": {}}, {"head": {"ref": 7}}):
            with self.subTest(p=p):
                self.assertFalse(dn.is_release(p))


def routes(pulls, runs, open_prs=(), issues=(), quarantine=None,
           commits=({"sha": "a" * 40, "commit": {"committer": {"date": "2030-01-14T10:00:00Z"}}},)):
    def list_pulls(params):
        if params["state"] == "open":
            return list(open_prs)
        return pulls if params["page"] == 1 else []
    r = {"GET /repos/o/r": {"default_branch": "main"}, "GET /repos/o/r/pulls": list_pulls,
         "GET /repos/o/r/pulls/*": list(commits),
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
        api = FakeGitHub(routes([MERGED, OLD], [{"conclusion": "success"}], issues=[{"number": 5, "title": dn.TITLE}]))
        n, summary = self.run_it(api)
        self.assertEqual((n["merges"], n["first_green"], n["crossed"]), (1, 1, []))
        self.assertIn(("PATCH", "/repos/o/r/issues/5"), [c[:2] for c in api.calls])
        self.assertIn("closed #5", summary)

    def test_an_issue_with_the_label_but_another_title_is_never_touched(self):
        api = FakeGitHub(routes([MERGED], [{"conclusion": "success"}], issues=[{"number": 5, "title": "Ship the delivery van"}]))
        _, summary = self.run_it(api)
        self.assertEqual([c for c in api.calls if c[0] in ("PATCH", "POST")], [])
        self.assertIn("no issue needed", summary)

    def test_open_drafts_and_pull_requests_into_other_branches_do_not_count(self):
        r = routes([], [], open_prs=[{"head": {"ref": "x"}, "draft": True}])
        seen = []
        inner = r["GET /repos/o/r/pulls"]
        def list_pulls(params):
            seen.append(dict(params))
            return inner(params)
        r["GET /repos/o/r/pulls"] = list_pulls
        n, _ = self.run_it(FakeGitHub(r))
        self.assertEqual((n["open_prs"], n["crossed"]), (0, []))
        self.assertIn("main", [q.get("base") for q in seen if q.get("state") == "open"])

    def test_a_pull_request_with_250_commits_fails_instead_of_reading_short(self):
        many = [{"sha": f"{i:040d}", "commit": {"committer": {"date": "2030-01-14T10:00:00Z"}}} for i in range(250)]
        api = FakeGitHub(routes([MERGED], [{"conclusion": "success"}], commits=many))
        with self.assertRaisesRegex(gh.GitHubError, "250 or more commits"):
            self.run_it(api)

    def test_a_limit_that_is_not_a_finite_number_fails(self):
        for name in ("max-median-minutes", "min-first-green-percent"):
            for bad in ("nan", "inf", "-inf"):
                with self.subTest(name=name, bad=bad), self.assertRaisesRegex(ValueError, "finite"):
                    self.run_it(FakeGitHub(routes([MERGED], [{"conclusion": "success"}])), {name: bad})

    def test_a_failed_check_run_opens_an_issue_with_numbers_only(self):
        api = FakeGitHub(routes([MERGED], [{"conclusion": "success"}, {"conclusion": "timed_out"}],
                                quarantine='[{"id": "x", "expires": "2029-01-01"}]'))
        n, _ = self.run_it(api, {"quarantine-file": "q.json"})
        self.assertEqual((n["first_green"], n["quarantine_expired"], len(n["crossed"])), (0, 1, 2))
        path, issue = api.posts[-1]
        self.assertEqual((path, issue["title"], issue["labels"]),
                         ("/repos/o/r/issues", dn.TITLE, ["delivery"]))
        self.assertNotRegex(issue["body"], r"SECRET|http|#\d")

    def test_time_to_merge_runs_from_the_last_push_not_the_opening(self):
        # Opened at 02:00, last pushed at 10:15 (after a night waiting for a go-ahead), merged at 10:30.
        waited = dict(MERGED, created_at="2030-01-14T02:00:00Z")
        commits = [{"sha": "b" * 40, "commit": {"committer": {"date": "2030-01-14T03:00:00Z"}}},
                   {"sha": "c" * 40, "commit": {"committer": {"date": "2030-01-14T10:15:00Z"}}}]
        api = FakeGitHub(routes([waited], [{"conclusion": "success"}], commits=commits))
        n, summary = self.run_it(api)
        self.assertEqual((n["merges"], n["median_minutes"], n["median_minutes_first_green"]), (1, 15.0, 15.0))
        self.assertIn("| Median last push to merge, minutes | 15.0 |", summary)
        # Both commits' check runs were read, from the one commits list.
        self.assertEqual([c[1] for c in api.calls].count("/repos/o/r/pulls/4/commits"), 1)
        for sha in ("b", "c"):
            self.assertIn(f"/repos/o/r/commits/{sha * 40}/check-runs", [c[1] for c in api.calls])

    def test_release_pull_requests_are_left_out_of_every_count(self):
        release = dict(MERGED, number=6, head={"ref": "release/20300114-101500"},
                       created_at="2030-01-10T00:00:00Z")
        r = routes([MERGED, release], [{"conclusion": "success"}],
                   open_prs=[{"head": {"ref": "release/20300115-080000"}}, {"head": {"ref": "feature"}}])
        r["GET /repos/o/r/pulls/6/commits"] = gh.GitHubError("must not be read", 500)
        api = FakeGitHub(r)
        n, _ = self.run_it(api)
        self.assertEqual((n["merges"], n["open_prs"], n["median_minutes"]), (1, 1, 30.0))
        self.assertNotIn("/repos/o/r/pulls/6/commits", [c[1] for c in api.calls])

    def test_a_week_of_only_release_merges_counts_as_no_merges(self):
        release = dict(MERGED, head={"ref": "release/20300114-101500"})
        api = FakeGitHub(routes([release], [{"conclusion": "success"}],
                                open_prs=[{"head": {"ref": "release/20300115-080000"}}]))
        n, _ = self.run_it(api)
        self.assertEqual((n["merges"], n["open_prs"], n["crossed"]), (0, 0, []))

    def test_a_commit_without_a_committed_date_fails_the_job(self):
        api = FakeGitHub(routes([MERGED], [{"conclusion": "success"}], commits=[{"sha": "a" * 40, "commit": {}}]))
        env = ActionsEnv({}, extra={"GITHUB_REPOSITORY": "o/r"})
        with env, unittest.mock.patch.object(gh, "GitHub", return_value=api):
            self.assertEqual(dn.main(), 1)
        self.assertEqual(api.posts, [])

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
