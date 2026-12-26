import datetime as dt
import json
import os
import tempfile
import unittest
from unittest import mock

from fakes import ActionsEnv, FakeGitHub
from ci_policy import allowlist, gh, main_watch
from ci_policy.globs import GlobSet
from ci_policy.main_watch import Commit, Config, Watcher, parse_allow_rules, plan_push

R = "/repos/drench44/demo"
# Merged one hour before "now": inside the default 180 minute pending timeout.
MERGED = "2026-09-22T00:00:00Z"
NOW = dt.datetime(2026, 9, 22, 1, 0, tzinfo=dt.timezone.utc)
LATE = dt.datetime(2026, 9, 22, 4, 0, tzinfo=dt.timezone.utc)
A, B, C, D = "a" * 40, "b" * 40, "c" * 40, "d" * 40
HEAD = "e" * 40


def api_commit(sha, subject, login="drench44"):
    return {"sha": sha, "commit": {"message": subject + "\n\nbody",
                                   "author": {"name": "Dev", "email": "d@example.com"}},
            "author": {"login": login}}


def event(before=A, after=C, commits=(), **extra):
    e = {"ref": "refs/heads/main", "before": before, "after": after,
         "repository": {"default_branch": "main"}, "pusher": {"name": "drench44"},
         "commits": [{"id": sha, "message": msg, "author": {"username": "drench44",
                                                             "name": "Dev",
                                                             "email": "d@example.com"}}
                     for sha, msg in commits]}
    e.update(extra)
    return e


def merged_pr(number=5, head=HEAD, merge_sha=None, base="main"):
    return {"number": number, "merged_at": "2026-09-22T00:00:00Z", "base": {"ref": base},
            "head": {"sha": head}, "merge_commit_sha": merge_sha}


def green_checks(sha=HEAD, runs=None, statuses=None, suites=None):
    return {
        f"GET {R}/commits/{sha}/check-suites": {"check_suites": suites or [
            {"id": 1, "head_branch": "feature"}]},
        f"GET {R}/commits/{sha}/check-runs": {"check_runs": runs if runs is not None else [
            {"name": "test", "status": "completed", "conclusion": "success",
             "check_suite": {"id": 1}, "details_url": "https://x/actions/runs/1/job/2"}]},
        f"GET {R}/commits/{sha}/status": {"statuses": statuses or []},
    }


def commit(sha=B, subject="Add feature (#5)", login="drench44"):
    return Commit(sha=sha, subject=subject, author_login=login, author_name="Dev",
                  author_email="d@example.com")


class PlanPushTests(unittest.TestCase):
    def test_normal_push_uses_compare(self):
        api = FakeGitHub({f"GET {R}/compare/{A}...{C}": {
            "status": "ahead", "total_commits": 2,
            "commits": [api_commit(B, "one"), api_commit(C, "two")]}})
        plan = plan_push(event(), api, "drench44/demo")
        self.assertEqual([c.sha for c in plan.commits], [B, C])
        self.assertEqual(plan.alerts, [])
        self.assertEqual(plan.commits[0].subject, "one")

    def test_compare_pagination(self):
        def page(params):
            if params.get("page") == 2:
                return {"status": "ahead", "total_commits": 3, "commits": [api_commit(D, "3")]}
            return {"status": "ahead", "total_commits": 3,
                    "commits": [api_commit(B, "1"), api_commit(C, "2")]}
        api = FakeGitHub({f"GET {R}/compare/{A}...{C}": page})
        plan = plan_push(event(), api, "drench44/demo")
        self.assertEqual(len(plan.commits), 3)

    def test_short_compare_is_flagged(self):
        def page(params):
            if params.get("page"):
                return {"commits": []}
            return {"status": "ahead", "total_commits": 5, "commits": [api_commit(B, "1")]}
        api = FakeGitHub({f"GET {R}/compare/{A}...{C}": page})
        plan = plan_push(event(), api, "drench44/demo")
        self.assertTrue(any("1 of 5" in a for a in plan.alerts))

    def test_diverged_without_forced_flag_is_still_a_force_push(self):
        api = FakeGitHub({f"GET {R}/compare/{A}...{C}": {
            "status": "diverged", "total_commits": 1, "commits": [api_commit(C, "rewritten")]}})
        plan = plan_push(event(), api, "drench44/demo")
        self.assertTrue(any("Force push" in a for a in plan.alerts))

    def test_force_push_diverged_is_alert_and_checks_new_commits(self):
        api = FakeGitHub({f"GET {R}/compare/{A}...{C}": {
            "status": "diverged", "total_commits": 1, "commits": [api_commit(C, "rewritten")]}})
        plan = plan_push(event(forced=True), api, "drench44/demo")
        self.assertTrue(any("Force push" in a for a in plan.alerts))
        self.assertEqual([c.sha for c in plan.commits], [C])

    def test_rewind_is_alert(self):
        api = FakeGitHub({f"GET {R}/compare/{A}...{C}": {
            "status": "behind", "total_commits": 0, "commits": []}})
        plan = plan_push(event(), api, "drench44/demo")
        self.assertTrue(plan.alerts)
        self.assertEqual(plan.commits, [])

    def test_old_tip_gone_falls_back_to_event_commits(self):
        api = FakeGitHub({f"GET {R}/compare/{A}...{C}": gh.GitHubError("gone", 404)})
        plan = plan_push(event(commits=[(C, "x")]), api, "drench44/demo")
        self.assertEqual([c.sha for c in plan.commits], [C])
        self.assertTrue(any("no longer exists" in a for a in plan.alerts))

    def test_compare_server_error_raises(self):
        api = FakeGitHub({f"GET {R}/compare/{A}...{C}": gh.GitHubError("down", 502)})
        with self.assertRaises(gh.GitHubError):
            plan_push(event(), api, "drench44/demo")

    def test_first_push_uses_event_commits(self):
        plan = plan_push(event(before="0" * 40, created=True, commits=[(B, "init"), (C, "x")]),
                         FakeGitHub(), "drench44/demo")
        self.assertEqual([c.sha for c in plan.commits], [B, C])
        self.assertEqual(plan.alerts, [])
        self.assertTrue(plan.notes)

    def test_first_push_with_20_commits_alerts(self):
        commits = [("%040x" % i, f"c{i}") for i in range(1, 21)]
        plan = plan_push(event(before="0" * 40, commits=commits, created=True),
                         FakeGitHub(), "drench44/demo")
        self.assertEqual(len(plan.commits), 20)
        self.assertTrue(any("at most 20" in a for a in plan.alerts), plan.alerts)

    def test_first_push_with_no_commits_alerts(self):
        plan = plan_push(event(before="0" * 40, created=True), FakeGitHub(), "drench44/demo")
        self.assertEqual(plan.commits, [])
        self.assertTrue(any("lists no commits" in a for a in plan.alerts), plan.alerts)

    def test_first_push_without_commit_list_uses_head_commit(self):
        e = event(before="0" * 40, commits=[])
        e["head_commit"] = {"id": C, "message": "init", "author": {}}
        plan = plan_push(e, FakeGitHub(), "drench44/demo")
        self.assertEqual([c.sha for c in plan.commits], [C])

    def test_branch_deleted(self):
        plan = plan_push(event(after="0" * 40, deleted=True), FakeGitHub(), "drench44/demo")
        self.assertTrue(any("deleted" in a for a in plan.alerts))


def rules(*items):
    return [allowlist.make_rule(item, f"rule[{i}]") for i, item in enumerate(items, 1)]


class AllowRuleTests(unittest.TestCase):
    def test_make_rule(self):
        r = rules({"name": "bump", "subject": "^chore: bump", "paths": "package.json"},
                  {"subject": "^release"})
        self.assertEqual([x.name for x in r], ["bump", "rule[2]"])
        self.assertTrue(r[0].paths.matches("package.json"))

    def test_bad_rules(self):
        for raw in ['{"author": "x"}', '{"subject": "(unclosed"}', '{"subject": "x", "paths": 3}',
                    '{"subject": "x", "not_paths": [1]}']:
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                allowlist.make_rule(json.loads(raw), "r")

    def test_allowlist_file_rules_for_this_repo_only(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump({"repos": {"drench44/Demo": [{"name": "rel", "subject": "^release"}],
                                 "drench44/other": [{"subject": "^anything"}]}}, f)
        try:
            r = parse_allow_rules(f.name, "drench44/demo")
            self.assertEqual([x.name for x in r], ["rel"])
            self.assertEqual(parse_allow_rules(f.name, "drench44/nope"), [])
        finally:
            os.unlink(f.name)

    def test_shipped_allowlist_is_valid(self):
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "policy", "main-allowlist.json")
        r = parse_allow_rules(path, "drench44/family-hub")
        self.assertEqual(len(r), 1)

    def watcher(self, rules, files=None):
        routes = {f"GET {R}/commits/{B}": {"files": [{"filename": f} for f in (files or [])]}}
        return Watcher(FakeGitHub(routes), "drench44/demo", "main", Config(allow=rules))

    def test_release_commit_allowed(self):
        r = rules({"name": "release", "subject": r"^release: v\d+\.\d+\.\d+$",
                   "author": "drench44", "paths": ["VERSION", "CHANGELOG.md", "**/index.html"]})
        w = self.watcher(r, ["VERSION", "CHANGELOG.md", "src/web/index.html"])
        v = w.verdict(commit(subject="release: v1.8.0"))
        self.assertTrue(v.ok, v.reason)
        self.assertIn("allowed by release", v.reason)

    def test_release_commit_touching_other_paths_not_allowed(self):
        w = self.watcher(rules({"subject": "^release: v", "paths": ["VERSION"]}),
                         ["VERSION", "src/app.py"])
        w.api.routes[f"GET {R}/commits/{B}/pulls"] = []
        v = w.verdict(commit(subject="release: v1.8.0"))
        self.assertFalse(v.ok)

    def test_wrong_author_not_allowed(self):
        w = self.watcher(rules({"subject": "^release: v", "author": "drench44"}))
        w.api.routes[f"GET {R}/commits/{B}/pulls"] = []
        v = w.verdict(commit(subject="release: v1", login="mallory"))
        self.assertFalse(v.ok)

    def test_author_matches_email_or_name(self):
        r = rules({"subject": "^release", "author": "d@example.com"})
        self.assertTrue(self.watcher(r).verdict(commit(subject="release", login=None)).ok)

    def test_rule_for_other_branch_does_not_apply(self):
        w = self.watcher(rules({"subject": "^release", "branch": "master"}))
        w.api.routes[f"GET {R}/commits/{B}/pulls"] = []
        self.assertFalse(w.verdict(commit(subject="release")).ok)

    def test_truncated_file_list_never_matches_paths_rule(self):
        w = self.watcher(rules({"subject": "^release", "paths": ["**"]}),
                         [f"f{i}" for i in range(300)])
        w.api.routes[f"GET {R}/commits/{B}/pulls"] = []
        self.assertFalse(w.verdict(commit(subject="release")).ok)

    def test_truncated_file_list_never_matches_any_rule(self):
        w = self.watcher(rules({"subject": "^release"}), [f"f{i}" for i in range(300)])
        w.api.routes[f"GET {R}/commits/{B}/pulls"] = []
        self.assertFalse(w.verdict(commit(subject="release")).ok)

    def test_no_rule_passes_a_commit_touching_github(self):
        for r in (rules({"subject": "^release"}),
                  rules({"subject": "^release", "paths": ["**"]}),
                  rules({"subject": "^release", "paths": [".github/workflows/ci.yml", "VERSION"]})):
            for files in ([".github/workflows/ci.yml", "VERSION"], [".github/CODEOWNERS"]):
                with self.subTest(rule=r[0].describe(), files=files):
                    w = self.watcher(r, files)
                    w.api.routes[f"GET {R}/commits/{B}/pulls"] = []
                    v = w.verdict(commit(subject="release"))
                    self.assertFalse(v.ok, v.reason)
                    self.assertIn("no merged PR", v.reason)

    def test_not_paths_refuses_matching_files(self):
        r = rules({"subject": "^backup: ", "not_paths": ["secrets/**"]})
        self.assertTrue(self.watcher(r, ["notes/a.md"]).verdict(commit(subject="backup: x")).ok)
        w = self.watcher(r, ["notes/a.md", "secrets/k"])
        w.api.routes[f"GET {R}/commits/{B}/pulls"] = []
        self.assertFalse(w.verdict(commit(subject="backup: x")).ok)


class VerdictTests(unittest.TestCase):
    """Judged long after the merge (LATE), so nothing here is still waiting."""

    def watcher(self, routes, **cfg):
        cfg.setdefault("run_id", "999")
        cfg.setdefault("now", lambda: LATE)
        return Watcher(FakeGitHub(routes), "drench44/demo", "main", Config(**cfg))

    def test_merged_pr_with_green_checks_passes(self):
        routes = {f"GET {R}/commits/{B}/pulls": [merged_pr()], **green_checks()}
        v = self.watcher(routes).verdict(commit())
        self.assertTrue(v.ok, v.reason)
        self.assertIn("PR #5", v.reason)

    def test_no_pr_is_flagged(self):
        v = self.watcher({f"GET {R}/commits/{B}/pulls": []}).verdict(commit())
        self.assertFalse(v.ok)
        self.assertIn("no merged PR", v.reason)

    def test_open_pr_only_is_flagged_and_named(self):
        pr = {"number": 9, "merged_at": None, "base": {"ref": "main"}, "head": {"sha": HEAD}}
        v = self.watcher({f"GET {R}/commits/{B}/pulls": [pr]}).verdict(commit())
        self.assertFalse(v.ok)
        self.assertIn("#9", v.reason)

    def test_pr_merged_into_other_branch_is_flagged(self):
        routes = {f"GET {R}/commits/{B}/pulls": [merged_pr(base="develop")], **green_checks(),
                  f"GET {R}/pulls": []}
        v = self.watcher(routes).verdict(commit())
        self.assertEqual(v.state, "flag")
        self.assertIn("#5 into `develop`", v.reason)

    def test_failing_check_is_flagged(self):
        runs = [{"name": "test", "status": "completed", "conclusion": "failure",
                 "check_suite": {"id": 1}}]
        routes = {f"GET {R}/commits/{B}/pulls": [merged_pr()], **green_checks(runs=runs)}
        v = self.watcher(routes).verdict(commit())
        self.assertFalse(v.ok)
        self.assertIn("test failure", v.reason)

    def test_pending_check_is_flagged(self):
        runs = [{"name": "build", "status": "in_progress", "conclusion": None,
                 "check_suite": {"id": 1}}]
        routes = {f"GET {R}/commits/{B}/pulls": [merged_pr()], **green_checks(runs=runs)}
        v = self.watcher(routes).verdict(commit())
        self.assertEqual(v.state, "flag")
        self.assertIn("in_progress", v.reason)

    def test_skipped_and_neutral_are_ok(self):
        runs = [{"name": n, "status": "completed", "conclusion": c, "check_suite": {"id": 1}}
                for n, c in [("a", "success"), ("b", "skipped"), ("c", "neutral")]]
        routes = {f"GET {R}/commits/{B}/pulls": [merged_pr()], **green_checks(runs=runs)}
        v = self.watcher(routes).verdict(commit())
        self.assertTrue(v.ok)
        self.assertIn("1 passing check", v.reason)

    def test_only_skipped_checks_prove_nothing(self):
        runs = [{"name": n, "status": "completed", "conclusion": c, "check_suite": {"id": 1}}
                for n, c in [("b", "skipped"), ("c", "neutral")]]
        routes = {f"GET {R}/commits/{B}/pulls": [merged_pr()], **green_checks(runs=runs)}
        v = self.watcher(routes).verdict(commit())
        self.assertEqual(v.state, "flag")
        self.assertIn("no checks", v.reason)

    def test_no_checks_flagged_unless_not_required(self):
        routes = {f"GET {R}/commits/{B}/pulls": [merged_pr()], **green_checks(runs=[])}
        v = self.watcher(routes).verdict(commit())
        self.assertEqual(v.state, "flag")
        self.assertIn("no checks", v.reason)
        self.assertTrue(self.watcher(routes, require_checks=False).verdict(commit()).ok)

    def test_failed_status_is_flagged(self):
        statuses = [{"context": "Vercel", "state": "failure"}]
        routes = {f"GET {R}/commits/{B}/pulls": [merged_pr()],
                  **green_checks(statuses=statuses)}
        v = self.watcher(routes).verdict(commit())
        self.assertFalse(v.ok)
        self.assertIn("Vercel failure", v.reason)

    def test_pending_status_is_flagged_but_can_be_ignored(self):
        statuses = [{"context": "Vercel Preview", "state": "pending"}]
        routes = {f"GET {R}/commits/{B}/pulls": [merged_pr()],
                  **green_checks(statuses=statuses)}
        self.assertEqual(self.watcher(routes).verdict(commit()).state, "flag")
        w = self.watcher(routes, ignore_checks=GlobSet(["Vercel*"]))
        self.assertTrue(w.verdict(commit()).ok)

    def test_statuses_forbidden_is_flagged_with_fix(self):
        routes = {f"GET {R}/commits/{B}/pulls": [merged_pr()], **green_checks()}
        routes[f"GET {R}/commits/{HEAD}/status"] = gh.GitHubError("forbidden", 403)
        v = self.watcher(routes).verdict(commit())
        self.assertFalse(v.ok)
        self.assertIn("statuses: read", v.reason)

    def test_post_merge_suite_and_own_run_are_ignored(self):
        # Fast-forward merge: the PR head IS the pushed commit, so main's own
        # push-triggered runs (still in progress) sit on the same sha.
        runs = [
            {"name": "test", "status": "completed", "conclusion": "success",
             "check_suite": {"id": 1}},
            {"name": "ci on main", "status": "in_progress", "check_suite": {"id": 2}},
            {"name": "main-watch", "status": "in_progress", "check_suite": {"id": 3},
             "details_url": "https://github.com/x/actions/runs/999/job/1"},
        ]
        suites = [{"id": 1, "head_branch": "feature"},
                  {"id": 2, "head_branch": "main", "created_at": "2026-09-22T00:05:00Z"},
                  {"id": 3, "head_branch": "feature"}]
        routes = {f"GET {R}/commits/{B}/pulls": [merged_pr(head=B)],
                  **green_checks(sha=B, runs=runs, suites=suites)}
        v = self.watcher(routes).verdict(commit())
        self.assertTrue(v.ok, v.reason)

    def test_pr_checks_cached_per_pr(self):
        routes = {f"GET {R}/commits/{B}/pulls": [merged_pr()],
                  f"GET {R}/commits/{C}/pulls": [merged_pr()], **green_checks()}
        w = self.watcher(routes)
        w.verdict(commit(B))
        w.verdict(commit(C))
        runs_calls = [c for c in w.api.calls if c[1].endswith("/check-runs")]
        self.assertEqual(len(runs_calls), 1)

    def test_prefers_pr_whose_merge_commit_is_this_commit(self):
        other = merged_pr(number=4, head="f" * 40)
        mine = merged_pr(number=5, merge_sha=B)
        routes = {f"GET {R}/commits/{B}/pulls": [other, mine], **green_checks()}
        v = self.watcher(routes).verdict(commit())
        self.assertIn("PR #5", v.reason)


_ids = iter(range(1000, 10 ** 6))


def run(name, status="completed", conclusion="success", suite=1, **extra):
    # Check run ids grow with time, like GitHub's; later calls are newer runs.
    r = {"id": next(_ids), "name": name, "status": status,
         "conclusion": conclusion if status == "completed" else None, "check_suite": {"id": suite},
         "app": {"slug": "github-actions"}}
    r.update(extra)
    return r


POST_MERGE = "2026-09-22T00:05:00Z"   # after MERGED


def suite(id_, app="github-actions", status="completed", conclusion="success",
          branch="feature", created_at=None):
    s = {"id": id_, "app": {"slug": app}, "status": status, "conclusion": conclusion,
         "head_branch": branch}
    if created_at or branch == "main":
        s["created_at"] = created_at or POST_MERGE
    return s


class JudgeHelpers(unittest.TestCase):
    def watcher(self, routes, now=NOW, **cfg):
        cfg.setdefault("run_id", "999")
        return Watcher(FakeGitHub(routes), "drench44/demo", "main",
                       Config(now=lambda: now, **cfg))

    def judge(self, runs=None, statuses=None, suites=None, now=NOW, extra_routes=None, **cfg):
        # The production mode: the Actions API names a workflow per suite (one
        # workflow file per suite unless a test says otherwise).
        ids = {x["id"] for x in (suites or [{"id": 1}])} | {
            (r.get("check_suite") or {}).get("id") for r in (runs or [])}
        wf = {f"GET {R}/actions/runs": {"workflow_runs": [
            {"check_suite_id": i, "path": f".github/workflows/w{i}.yml"} for i in ids if i]}}
        routes = {f"GET {R}/commits/{B}/pulls": [merged_pr()],
                  **green_checks(runs=runs, statuses=statuses, suites=suites),
                  **wf, **(extra_routes or {})}
        return self.watcher(routes, now=now, **cfg).verdict(commit())


class AllGreenTests(JudgeHelpers):
    """Every check on the head must be green, not just one of them."""

    def test_one_pass_does_not_cover_a_failure(self):
        v = self.judge(runs=[run("lint"), run("typecheck"), run("test", conclusion="failure")],
                       statuses=[{"context": "Vercel", "state": "success"}])
        self.assertEqual(v.state, "flag")
        self.assertIn("test failure", v.reason)

    def test_every_bad_conclusion_is_red(self):
        for c in ["failure", "cancelled", "timed_out", "action_required", "stale",
                  "startup_failure"]:
            with self.subTest(conclusion=c):
                v = self.judge(runs=[run("ok"), run("x", conclusion=c)])
                self.assertEqual(v.state, "flag")

    def test_error_status_is_red_even_with_green_runs(self):
        v = self.judge(statuses=[{"context": "ci/legacy", "state": "error"}])
        self.assertEqual(v.state, "flag")
        self.assertIn("ci/legacy error", v.reason)

    SAME_WORKFLOW = {f"GET {R}/actions/runs": {"workflow_runs": [
        {"check_suite_id": 1, "path": ".github/workflows/ci.yml"},
        {"check_suite_id": 2, "path": ".github/workflows/ci.yml"}]}}

    def test_newest_run_of_a_check_counts_failure_after_success(self):
        runs = [run("test", suite=1), run("test", conclusion="failure", suite=2)]
        v = self.judge(runs=runs, suites=[suite(1), suite(2)], extra_routes=self.SAME_WORKFLOW)
        self.assertEqual(v.state, "flag")

    def test_newest_run_of_a_check_counts_success_after_failure(self):
        runs = [run("test", conclusion="failure", suite=1), run("test", suite=2)]
        v = self.judge(runs=runs, suites=[suite(1), suite(2)], extra_routes=self.SAME_WORKFLOW)
        self.assertEqual(v.state, "pass", v.reason)

    def test_actions_runs_are_read_for_the_head_only(self):
        w = self.watcher({f"GET {R}/commits/{B}/pulls": [merged_pr()], **green_checks(),
                          f"GET {R}/actions/runs": {"workflow_runs": []}})
        w.verdict(commit())
        (call,) = [c for c in w.api.calls if c[1] == f"{R}/actions/runs"]
        self.assertEqual(call[2], {"head_sha": HEAD})

    def test_status_only_pr_passes(self):
        # A repo whose only CI reports a commit status (an outside service).
        v = self.judge(runs=[], statuses=[{"context": "ci/external", "state": "success"}])
        self.assertEqual(v.state, "pass", v.reason)

    def test_same_name_from_two_apps_both_count(self):
        runs = [run("build", conclusion="failure", suite=2, app={"slug": "circleci"}),
                run("build", suite=3, app={"slug": "vercel"}), run("test", suite=1)]
        wf = {f"GET {R}/actions/runs": {"workflow_runs": [
            {"check_suite_id": 1, "path": ".github/workflows/ci.yml"}]}}
        v = self.judge(runs=runs, suites=[suite(1), suite(2, app="circleci"),
                                          suite(3, app="vercel")], extra_routes=wf)
        self.assertEqual(v.state, "flag")

    POLICY_RUNS = {f"GET {R}/actions/runs": {"workflow_runs": [
        {"check_suite_id": 1, "path": ".github/workflows/pr-policy.yml"},
        {"check_suite_id": 2, "path": ".github/workflows/pr-policy.yml"},
        {"check_suite_id": 3, "path": ".github/workflows/pr-policy.yml"},
        {"check_suite_id": 4, "path": ".github/workflows/ci.yml"}]}}

    def test_failed_run_rerun_green_on_the_same_head_is_green(self):
        # pr-policy failed, the body was fixed, the `edited` run passed: three
        # suites on one head (seen live).
        runs = [run("policy / pr-policy", conclusion="failure", suite=1),
                run("policy / pr-policy", conclusion="failure", suite=2),
                run("policy / pr-policy", suite=3), run("test", suite=4)]
        v = self.judge(runs=runs, suites=[suite(i) for i in (1, 2, 3, 4)],
                       extra_routes=self.POLICY_RUNS)
        self.assertEqual(v.state, "pass", v.reason)

    def test_rerun_still_running_waits(self):
        runs = [run("policy / pr-policy", conclusion="failure", suite=1),
                run("policy / pr-policy", status="queued", suite=2), run("test", suite=4)]
        v = self.judge(runs=runs, suites=[suite(1), suite(2), suite(4)],
                       extra_routes=self.POLICY_RUNS)
        self.assertEqual(v.state, "pending")

    def test_without_the_actions_api_every_suite_counts_on_its_own(self):
        # Strict fallback: a red run in an older suite stays red, and it says why.
        runs = [run("policy / pr-policy", conclusion="failure", suite=1),
                run("policy / pr-policy", suite=3), run("test", suite=4)]
        with mock.patch.object(gh, "annotate") as annotate:
            v = self.judge(runs=runs, suites=[suite(1), suite(3), suite(4)],
                           extra_routes={f"GET {R}/actions/runs": gh.GitHubError("no", 403)})
        self.assertEqual(v.state, "flag")
        self.assertIn("actions: read", annotate.call_args[0][1])

    def test_policy_jobs_alone_do_not_count_as_the_prs_checks(self):
        # pr-policy runs on every PR; a PR whose CI never ran must not pass on it.
        runs = [run("policy / pr-policy"), run("watch / main-watch")]
        self.assertEqual(self.judge(runs=runs).state, "pending")
        v = self.judge(runs=runs, now=LATE)
        self.assertEqual(v.state, "flag")
        self.assertIn("no checks ran", v.reason)

    def test_policy_job_failure_still_counts(self):
        v = self.judge(runs=[run("test"), run("policy / pr-policy", conclusion="failure")])
        self.assertEqual(v.state, "flag")

    def test_newest_run_of_a_workflow_cancelled_before_any_job_is_red(self):
        wf = {f"GET {R}/actions/runs": {"workflow_runs": [
            {"check_suite_id": 1, "path": ".github/workflows/ci.yml"},
            {"check_suite_id": 2, "path": ".github/workflows/lint.yml"}]}}
        v = self.judge(runs=[run("test", suite=1)],
                       suites=[suite(1), suite(2, conclusion="cancelled")], extra_routes=wf)
        self.assertEqual(v.state, "flag")
        self.assertIn(".github/workflows/lint.yml was cancelled", v.reason)

    def test_a_fork_branch_named_main_is_still_the_prs_gate(self):
        # A fork PR from a branch called main: its suite ran BEFORE the merge,
        # so it is the PR's gate and its failure counts.
        v = self.judge(runs=[run("lint", suite=1), run("test", suite=2, conclusion="failure")],
                       suites=[suite(1), suite(2, branch="main",
                                                created_at="2026-09-21T23:00:00Z")])
        self.assertEqual(v.state, "flag", v.reason)
        # Unknown times: only this repo's own branch counts as post-merge.
        w = Watcher(FakeGitHub({}), "drench44/demo", "main", Config())
        self.assertFalse(w._post_merge({"head_branch": "main",
                                        "head_repository": {"full_name": "fork/demo"}}, None))
        self.assertTrue(w._post_merge({"head_branch": "main",
                                       "head_repository": {"full_name": "drench44/demo"}}, None))

    def test_post_merge_suite_does_not_supersede_a_failed_pr_suite(self):
        # Fast-forward: main's push run of ci.yml shares the sha and is newer.
        wf = {f"GET {R}/actions/runs": {"workflow_runs": [
            {"check_suite_id": 1, "path": ".github/workflows/ci.yml"},
            {"check_suite_id": 2, "path": ".github/workflows/ci.yml"},
            {"check_suite_id": 3, "path": ".github/workflows/other.yml"}]}}
        v = self.judge(runs=[run("x", suite=3)],
                       suites=[suite(1, conclusion="startup_failure"),
                               suite(2, branch="main"), suite(3)], extra_routes=wf)
        self.assertEqual(v.state, "flag")

    def test_same_job_name_in_two_workflows_counts_twice(self):
        runs = [run("test", conclusion="failure", suite=1), run("test", suite=2)]
        wf = {f"GET {R}/actions/runs": {"workflow_runs": [
            {"check_suite_id": 1, "path": ".github/workflows/a.yml"},
            {"check_suite_id": 2, "path": ".github/workflows/b.yml"}]}}
        v = self.judge(runs=runs, suites=[suite(1), suite(2)], extra_routes=wf)
        self.assertEqual(v.state, "flag")

    def test_superseded_empty_suite_of_the_same_workflow_is_ignored(self):
        wf = {f"GET {R}/actions/runs": {"workflow_runs": [
            {"check_suite_id": 1, "path": ".github/workflows/ci.yml"},
            {"check_suite_id": 2, "path": ".github/workflows/ci.yml"}]}}
        v = self.judge(runs=[run("test", suite=2)],
                       suites=[suite(1, conclusion="failure"), suite(2)], extra_routes=wf)
        self.assertEqual(v.state, "pass", v.reason)

    def test_actions_api_error_other_than_forbidden_is_raised(self):
        with self.assertRaises(gh.GitHubError):
            self.judge(extra_routes={f"GET {R}/actions/runs": gh.GitHubError("down", 502)})

    def test_workflow_that_could_not_start_is_red(self):
        suites = [suite(1), suite(2, conclusion="startup_failure")]
        v = self.judge(runs=[run("test")], suites=suites)
        self.assertEqual(v.state, "flag")
        self.assertIn("startup_failure before any check ran", v.reason)

    def test_empty_failed_suite_from_any_app_is_red(self):
        v = self.judge(runs=[run("test")],
                       suites=[suite(1), suite(2, app="vercel", conclusion="failure")])
        self.assertEqual(v.state, "flag")

    def test_suite_cancelled_before_it_started_is_ignored_when_superseded(self):
        # Concurrency cancels a queued run when a newer one of the same
        # workflow on the same commit starts.
        wf = {f"GET {R}/actions/runs": {"workflow_runs": [
            {"check_suite_id": 1, "path": ".github/workflows/ci.yml"},
            {"check_suite_id": 2, "path": ".github/workflows/ci.yml"}]}}
        v = self.judge(runs=[run("test", suite=2)],
                       suites=[suite(1, conclusion="cancelled"), suite(2)], extra_routes=wf)
        self.assertEqual(v.state, "pass", v.reason)

    def test_cancelled_empty_suite_of_an_unknown_workflow_is_ignored(self):
        # No workflow file to compare with (another app): lenient.
        v = self.judge(runs=[run("test")],
                       suites=[suite(1), suite(2, app="vercel", conclusion="cancelled")],
                       extra_routes={f"GET {R}/actions/runs": {"workflow_runs": [
                           {"check_suite_id": 1, "path": ".github/workflows/ci.yml"}]}})
        self.assertEqual(v.state, "pass", v.reason)

    def test_app_that_never_reports_is_ignored(self):
        # Seen on every drench44 PR: the Claude app's suite stays queued with no runs.
        v = self.judge(runs=[run("test")],
                       suites=[suite(1), suite(2, app="claude", status="queued",
                                                 conclusion=None)])
        self.assertEqual(v.state, "pass", v.reason)

    def test_actions_workflow_without_jobs_yet_is_pending(self):
        v = self.judge(runs=[run("test")],
                       suites=[suite(1), suite(2, status="queued", conclusion=None)])
        self.assertEqual(v.state, "pending")
        self.assertIn("has not started its jobs", v.reason)

    def test_own_status_on_the_head_is_ignored(self):
        v = self.judge(statuses=[{"context": "ci-policy/main-watch", "state": "pending"}])
        self.assertEqual(v.state, "pass", v.reason)


class PendingAtMergeTests(JudgeHelpers):
    """Automation that merges without waiting: wait, then decide."""

    def test_check_still_running_waits(self):
        v = self.judge(runs=[run("lint"), run("Vitest", status="queued")])
        self.assertEqual(v.state, "pending")
        self.assertIn("Vitest is queued", v.reason)
        self.assertIn("merged 60 min ago", v.reason)
        self.assertEqual(v.pr, 5)

    def test_pending_status_waits(self):
        v = self.judge(statuses=[{"context": "Vercel", "state": "pending"}])
        self.assertEqual(v.state, "pending")

    def test_still_running_after_the_timeout_is_flagged(self):
        v = self.judge(runs=[run("lint"), run("Vitest", status="in_progress")], now=LATE)
        self.assertEqual(v.state, "flag")
        self.assertIn("still not green 240 minutes after the merge", v.reason)
        self.assertIn("Vitest is in_progress", v.reason)

    def test_exactly_at_the_timeout_flags(self):
        v = self.judge(runs=[run("lint"), run("Vitest", status="queued")],
                       now=NOW + dt.timedelta(minutes=120))   # 180 min after the merge
        self.assertEqual(v.state, "flag")

    def test_timeout_is_configurable(self):
        runs = [run("lint"), run("Vitest", status="in_progress")]
        self.assertEqual(self.judge(runs=runs, pending_timeout_minutes=30).state, "flag")
        self.assertEqual(self.judge(runs=runs, now=LATE,
                                    pending_timeout_minutes=300).state, "pending")

    def test_failure_does_not_wait_for_the_rest(self):
        v = self.judge(runs=[run("lint", conclusion="failure"), run("Vitest", status="queued")])
        self.assertEqual(v.state, "flag")

    def test_no_checks_yet_waits_then_flags(self):
        self.assertEqual(self.judge(runs=[]).state, "pending")
        v = self.judge(runs=[], now=LATE)
        self.assertEqual(v.state, "flag")
        self.assertIn("no checks ran on the PR head", v.reason)

    def test_unknown_merge_time_does_not_wait(self):
        routes = {f"GET {R}/commits/{B}/pulls": [dict(merged_pr(), merged_at="garbage")],
                  **green_checks(runs=[run("Vitest", status="queued")])}
        v = self.watcher(routes).verdict(commit())
        self.assertEqual(v.state, "flag")
        self.assertIn("merge time is unknown", v.reason)


class RequiredChecksTests(JudgeHelpers):
    def test_required_check_present_and_green_passes(self):
        v = self.judge(runs=[run("Vitest (full suite)"), run("lint")],
                       required_checks=["Vitest (full suite)"])
        self.assertEqual(v.state, "pass", v.reason)

    def test_required_status_context_counts(self):
        v = self.judge(statuses=[{"context": "Vercel", "state": "success"}],
                       required_checks=["Vercel"])
        self.assertEqual(v.state, "pass", v.reason)

    def test_missing_required_check_is_not_green(self):
        v = self.judge(runs=[run("lint")], required_checks=["Vitest (full suite)"])
        self.assertEqual(v.state, "pending")
        self.assertIn("required check `Vitest (full suite)` has not reported", v.reason)
        v = self.judge(runs=[run("lint")], required_checks=["Vitest (full suite)"], now=LATE)
        self.assertEqual(v.state, "flag")
        self.assertIn("Vitest (full suite)", v.reason)

    def test_required_check_skipped_counts_as_green(self):
        # GitHub treats a skipped required check as passing.
        v = self.judge(runs=[run("lint"), run("Vitest", conclusion="skipped")],
                       required_checks=["Vitest"])
        self.assertEqual(v.state, "pass", v.reason)

    def test_required_status_beats_ignore(self):
        v = self.judge(statuses=[{"context": "Vercel", "state": "failure"}],
                       required_checks=["Vercel"], ignore_checks=GlobSet(["Vercel*"]))
        self.assertEqual(v.state, "flag")

    def test_required_beats_ignore(self):
        v = self.judge(runs=[run("lint"), run("Vitest", conclusion="failure")],
                       required_checks=["Vitest"], ignore_checks=GlobSet(["Vitest"]))
        self.assertEqual(v.state, "flag")

    def test_required_check_from_post_merge_suite_does_not_count(self):
        # Fast-forward: main's own run of the check sits on the same sha.
        runs = [run("lint", suite=1), run("Vitest", suite=2)]
        routes = {f"GET {R}/commits/{B}/pulls": [merged_pr(head=B)],
                  **green_checks(sha=B, runs=runs,
                                 suites=[suite(1), suite(2, branch="main")])}
        v = self.watcher(routes, required_checks=["Vitest"]).verdict(commit())
        self.assertEqual(v.state, "pending")


class RequireChecksAutoTests(JudgeHelpers):
    WF = f"GET {R}/actions/workflows"

    def flows(self, *paths, state="active"):
        return {self.WF: {"workflows": [{"path": p, "state": state} for p in paths]}}

    def test_repo_with_other_workflows_needs_a_check(self):
        v = self.judge(runs=[], now=LATE, require_checks=None,
                       workflow_path=".github/workflows/main-watch.yml",
                       extra_routes=self.flows(".github/workflows/main-watch.yml",
                                               ".github/workflows/ci.yml"))
        self.assertEqual(v.state, "flag")

    def test_repo_whose_only_workflow_is_main_watch_needs_none(self):
        v = self.judge(runs=[], now=LATE, require_checks=None,
                       workflow_path=".github/workflows/main-watch.yml",
                       extra_routes=self.flows(".github/workflows/main-watch.yml",
                                               "dynamic/dependabot/dependabot-updates"))
        self.assertEqual(v.state, "pass", v.reason)
        self.assertIn("none are required", v.reason)

    def test_disabled_workflows_do_not_count(self):
        v = self.judge(runs=[], now=LATE, require_checks=None,
                       extra_routes=self.flows(".github/workflows/old.yml",
                                               state="disabled_manually"))
        self.assertEqual(v.state, "pass", v.reason)

    def test_unreadable_workflow_list_means_required(self):
        with mock.patch("builtins.print"):
            v = self.judge(runs=[], now=LATE, require_checks=None,
                           extra_routes={self.WF: gh.GitHubError("forbidden", 403)})
        self.assertEqual(v.state, "flag")

    def test_skipped_only_still_proves_nothing_when_required(self):
        v = self.judge(runs=[run("a", conclusion="skipped")], now=LATE, require_checks=None,
                       extra_routes=self.flows(".github/workflows/ci.yml"))
        self.assertEqual(v.state, "flag")


H_A, H_B, X, M = "1" * 40, "2" * 40, "3" * 40, "4" * 40


def pr(number, head, base, merged=True, merge_sha=None):
    return {"number": number, "merged_at": MERGED if merged else None, "base": {"ref": base},
            "head": {"sha": head}, "merge_commit_sha": merge_sha}


class StackedPRTests(JudgeHelpers):
    """PR #7 (branch feat-b, base feat-a) merged into feat-a; PR #6 (feat-a) into main."""

    def routes(self, a_checks=None, compare="ahead"):
        return {
            # X is a commit of the child PR; M is PR #6's merge commit.
            f"GET {R}/commits/{X}/pulls": [pr(7, H_B, "feat-a")],
            f"GET {R}/commits/{M}/pulls": [pr(6, H_A, "main", merge_sha=M)],
            f"GET {R}/compare/{X}...{H_A}": {"status": compare},
            **(a_checks or green_checks(sha=H_A)),
        }

    def test_child_commit_reached_main_inside_the_parent_pr(self):
        w = self.watcher(self.routes())
        verdicts = w.evaluate([commit(X, "child work"), commit(M, "Merge pull request #6")])
        self.assertEqual([v.state for v in verdicts], ["pass", "pass"], verdicts)
        self.assertIn("PR #6: stacked PR #7 into `feat-a`", verdicts[0].reason)
        self.assertEqual(verdicts[0].pr, 6)

    def test_parent_checks_red_flags_the_child_commit(self):
        runs = [run("test", conclusion="failure")]
        w = self.watcher(self.routes(a_checks=green_checks(sha=H_A, runs=runs)))
        verdicts = w.evaluate([commit(X), commit(M)])
        self.assertEqual([v.state for v in verdicts], ["flag", "flag"])
        self.assertIn("stacked PR #7", verdicts[0].reason)

    def test_found_by_walking_the_base_branch_without_the_push(self):
        # A re-check sees the child commit alone: find PR #6 from feat-a.
        routes = self.routes()
        routes[f"GET {R}/pulls"] = lambda params: (
            [pr(6, H_A, "main")] if params["head"] == "drench44:feat-a" else [])
        v = self.watcher(routes).verdict(commit(X))
        self.assertEqual(v.state, "pass", v.reason)
        self.assertIn("PR #6", v.reason)

    def test_two_level_stack(self):
        # #8 (feat-c -> feat-b), #7 (feat-b -> feat-a), #6 (feat-a -> main).
        routes = {f"GET {R}/commits/{X}/pulls": [pr(8, "5" * 40, "feat-b")],
                  f"GET {R}/pulls": lambda params: {
                      "drench44:feat-b": [pr(7, H_B, "feat-a")],
                      "drench44:feat-a": [pr(6, H_A, "main")]}.get(params["head"], []),
                  f"GET {R}/compare/{X}...{H_B}": {"status": "ahead"},
                  f"GET {R}/compare/{X}...{H_A}": {"status": "ahead"},
                  **green_checks(sha=H_A)}
        v = self.watcher(routes).verdict(commit(X))
        self.assertEqual(v.state, "pass", v.reason)
        self.assertIn("PR #6", v.reason)

    def test_parent_pr_that_does_not_contain_the_commit_is_not_a_carrier(self):
        routes = self.routes(compare="diverged")
        routes[f"GET {R}/pulls"] = [pr(6, H_A, "main")]
        w = self.watcher(routes)
        verdicts = w.evaluate([commit(X), commit(M)])
        self.assertEqual(verdicts[0].state, "flag")
        self.assertIn("merged in #7 into `feat-a`", verdicts[0].reason)

    def test_parent_merged_somewhere_else_is_flagged(self):
        routes = {f"GET {R}/commits/{X}/pulls": [pr(7, H_B, "feat-a")],
                  f"GET {R}/pulls": lambda params: {
                      "drench44:feat-a": [pr(6, H_A, "develop")]}.get(params["head"], []),
                  f"GET {R}/compare/{X}...{H_A}": {"status": "ahead"}}
        v = self.watcher(routes).verdict(commit(X))
        self.assertEqual(v.state, "flag")

    def test_unmerged_parent_is_not_a_carrier(self):
        routes = {f"GET {R}/commits/{X}/pulls": [pr(7, H_B, "feat-a")],
                  f"GET {R}/pulls": [pr(6, H_A, "main", merged=False)]}
        v = self.watcher(routes).verdict(commit(X))
        self.assertEqual(v.state, "flag")

    def test_stack_cycle_terminates(self):
        routes = {f"GET {R}/commits/{X}/pulls": [pr(7, H_B, "feat-a")],
                  f"GET {R}/pulls": lambda params: {
                      "drench44:feat-a": [pr(6, H_A, "feat-b")],
                      "drench44:feat-b": [pr(5, "6" * 40, "feat-a")]}.get(params["head"], []),
                  f"GET {R}/compare/{X}...{H_A}": {"status": "ahead"},
                  f"GET {R}/compare/{X}...{'6' * 40}": {"status": "ahead"}}
        v = self.watcher(routes).verdict(commit(X))
        self.assertEqual(v.state, "flag")


class ParseTests(unittest.TestCase):
    def test_required_checks_one_per_line(self):
        self.assertEqual(main_watch.parse_required_checks(
            "Vitest (full suite)\n  # comment\n\nBuild, lint and test\nVitest (full suite)\n"),
            ["Vitest (full suite)", "Build, lint and test"])
        self.assertEqual(main_watch.parse_required_checks(""), [])

    def test_require_checks(self):
        self.assertIsNone(main_watch.parse_require_checks(""))
        self.assertIsNone(main_watch.parse_require_checks("auto"))
        self.assertTrue(main_watch.parse_require_checks("true"))
        self.assertFalse(main_watch.parse_require_checks("false"))
        with self.assertRaises(ValueError):
            main_watch.parse_require_checks("sometimes")

    def test_workflow_path_from_ref(self):
        self.assertEqual(main_watch.workflow_path_from_ref(
            "drench44/demo/.github/workflows/main-watch.yml@refs/heads/main"),
            ".github/workflows/main-watch.yml")
        self.assertEqual(main_watch.workflow_path_from_ref(""), "")

    def test_status_description_keeps_pr_prefix_and_fits(self):
        v = main_watch.Verdict(commit(), "pending", "PR #12: " + "x" * 300, 12)
        d = main_watch.status_description(v)
        self.assertEqual(len(d), 140)
        self.assertTrue(main_watch.PR_REF.match(d))
        v = main_watch.Verdict(commit(), "pass", "PR #12: merged with 3 passing", 12)
        self.assertEqual(main_watch.status_description(v), "PR #12: checks green")
        v = main_watch.Verdict(commit(), "pass", "allowed by release script")
        self.assertEqual(main_watch.status_description(v), "allowed by release script")


class AlertTests(unittest.TestCase):
    def test_comments_on_open_issue(self):
        api = FakeGitHub({f"GET {R}/issues": [{"number": 3}, {"number": 2},
                                              {"number": 1, "pull_request": {}}],
                          f"POST {R}/issues/2/comments": {"id": 1}})
        self.assertEqual(main_watch.raise_alert(api, "drench44/demo", "main-watch", "main", "b"),
                         "commented on #2")

    def test_opens_issue_and_label(self):
        api = FakeGitHub({f"GET {R}/issues": [],
                          f"POST {R}/labels": gh.GitHubError("exists", 422),
                          f"POST {R}/issues": {"number": 11}})
        self.assertEqual(main_watch.raise_alert(api, "drench44/demo", "main-watch", "main", "b"),
                         "opened #11")
        path, body = api.posts[-1]
        self.assertEqual(body["labels"], ["main-watch"])

    def test_label_error_other_than_exists_raises(self):
        api = FakeGitHub({f"GET {R}/issues": [],
                          f"POST {R}/labels": gh.GitHubError("forbidden", 403)})
        with self.assertRaises(gh.GitHubError):
            main_watch.raise_alert(api, "drench44/demo", "main-watch", "main", "b")


class MainTests(unittest.TestCase):
    def run_main(self, routes, ev, inputs=None, repo="drench44/demo", extra=None):
        routes = dict(routes)
        routes.setdefault(f"POST /repos/{repo}/statuses/*", {})
        fake = FakeGitHub(routes)
        env_extra = {"GITHUB_REPOSITORY": repo, **(extra or {})}
        with ActionsEnv(ev, inputs, env_extra) as env, \
                mock.patch.object(gh, "GitHub", return_value=fake), \
                mock.patch("builtins.print"):
            code = main_watch.main()
            return code, env.summary(), env.outputs(), fake

    @staticmethod
    def issue_bodies(fake):
        return [b["body"] for p, b in fake.posts if "/statuses/" not in p and "body" in b]

    @staticmethod
    def statuses(fake):
        return {p.rsplit("/", 1)[1]: b for p, b in fake.posts if "/statuses/" in p}

    def compare(self, *commits, status="ahead"):
        return {f"GET {R}/compare/{A}...{C}": {"status": status, "total_commits": len(commits),
                                                "commits": list(commits)}}

    def test_clean_push_passes_without_issue(self):
        routes = {**self.compare(api_commit(C, "Feature (#5)")),
                  f"GET {R}/commits/{C}/pulls": [merged_pr()], **green_checks()}
        code, summary, out, fake = self.run_main(routes, event())
        self.assertEqual(code, 0)
        self.assertIn("passed", summary)
        self.assertIn("result=pass", out)
        self.assertEqual(self.issue_bodies(fake), [])
        self.assertEqual(self.statuses(fake)[C]["state"], "success")
        self.assertEqual(self.statuses(fake)[C]["context"], "ci-policy/main-watch")
        self.assertEqual(self.statuses(fake)[C]["description"], "PR #5: checks green")
        self.assertIn("/actions/runs/999", self.statuses(fake)[C]["target_url"])

    def test_direct_push_opens_issue_and_fails(self):
        routes = {**self.compare(api_commit(C, "hotfix straight to main")),
                  f"GET {R}/commits/{C}/pulls": [],
                  f"GET {R}/issues": [], f"POST {R}/labels": {"name": "main-watch"},
                  f"POST {R}/issues": {"number": 12}}
        code, summary, out, fake = self.run_main(routes, event())
        self.assertEqual(code, 1)
        self.assertIn("opened #12", summary)
        self.assertIn("result=alert", out)
        issue_body = self.issue_bodies(fake)[-1]
        self.assertIn("hotfix straight to main", issue_body)
        self.assertEqual(self.statuses(fake)[C]["state"], "failure")
        self.assertIn("nothing was reverted", issue_body)
        # A private repo named in the public list would be exposed.
        self.assertIn("Add its rule to this repo's own `.github/main-allowlist.json`", issue_body)
        self.assertIn("Never name a private repo in ci-shared's `policy/main-allowlist.json`", issue_body)
        self.assertIn("a list its git hook reads too", issue_body)

    def test_fail_on_alert_false_keeps_job_green(self):
        routes = {**self.compare(api_commit(C, "hotfix")), f"GET {R}/commits/{C}/pulls": [],
                  f"GET {R}/issues": [{"number": 4}], f"POST {R}/issues/4/comments": {}}
        code, summary, _, _ = self.run_main(routes, event(), {"fail-on-alert": "false"})
        self.assertEqual(code, 0)
        self.assertIn("commented on #4", summary)

    def test_issue_failure_fails_job_even_when_not_failing_on_alert(self):
        routes = {**self.compare(api_commit(C, "hotfix")), f"GET {R}/commits/{C}/pulls": [],
                  f"GET {R}/issues": gh.GitHubError("forbidden", 403)}
        code, summary, _, fake = self.run_main(routes, event(), {"fail-on-alert": "false"})
        self.assertEqual(code, 1)
        self.assertIn("FAILED to open the issue", summary)
        # Nobody was told, so the commit is not marked handled: it stays
        # pending and the scheduled re-check judges it again and retries.
        self.assertEqual(self.statuses(fake)[C]["state"], "pending")

    def test_allow_rules_input_is_refused(self):
        # The watched repo must not be able to allow its own pushes.
        routes = {**self.compare(api_commit(C, "release: v1.2.3")),
                  f"GET {R}/commits/{C}": {"files": [{"filename": "VERSION"}]},
                  f"GET {R}/issues": [], f"POST {R}/labels": {},
                  f"POST {R}/issues": {"number": 7}}
        code, summary, _, fake = self.run_main(
            routes, event(), {"allow-rules": json.dumps(
                [{"subject": r"^release: v\d+\.\d+\.\d+$", "paths": ["VERSION"]}])})
        self.assertEqual(code, 1, summary)
        self.assertIn("allow-rules was removed", summary)
        self.assertIn("Never name a private repo", summary)
        self.assertNotIn(C, self.statuses(fake))

    def test_ignore_every_check_is_refused_without_required_checks(self):
        for pattern in ("*", "**", "*,lint"):
            with self.subTest(pattern=pattern):
                code, summary, _, _ = self.run_main(
                    {}, event(), {"ignore-checks": pattern, "require-checks": "false"})
                self.assertEqual(code, 1, summary)
                self.assertIn("ignores every check", summary)
        routes = {**self.compare(api_commit(C, "Feature (#5)")),
                  f"GET {R}/commits/{C}/pulls": [merged_pr()], **green_checks()}
        code, summary, _, _ = self.run_main(
            routes, event(), {"ignore-checks": "*", "required-checks": "test"})
        self.assertEqual(code, 0, summary)
        code, summary, _, _ = self.run_main(routes, event(), {"ignore-checks": "lint*"})
        self.assertEqual(code, 0, summary)

    def test_ignore_globs_that_skip_every_check_are_not_green(self):
        # Probing a glob cannot catch every spelling ("*[a-z]*" ignores all
        # real checks), so judging also refuses a head with nothing left.
        routes = {**self.compare(api_commit(C, "Feature (#5)")),
                  f"GET {R}/commits/{C}/pulls": [merged_pr()], **green_checks(),
                  f"GET {R}/issues": [{"number": 4}], f"POST {R}/issues/4/comments": {}}
        code, summary, _, _ = self.run_main(
            routes, event(), {"ignore-checks": "*[a-z]*", "require-checks": "false"})
        self.assertEqual(code, 1, summary)
        self.assertIn("ignore-checks left none", summary)

    def test_release_page_not_listed_is_refused(self):
        # A neutral repo name and a file written here: the shared policy file
        # never names a private repo, so the rule shape is exercised on its own.
        rule = {"name": "release script", "branch": "main",
                "subject": r"^release: v\d+\.\d+\.\d+$",
                "paths": ["VERSION", "CHANGELOG.md",
                          "src/example_app/web/static/index.html",
                          "src/example_app/web/static/square.html"]}
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "allowlist.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"repos": {"drench44/example-app": [rule]}}, f)
        hc = "/repos/drench44/example-app"
        base = "src/example_app/web/static/"
        for page, want in (("square.html", 0), ("new.html", 1)):
            with self.subTest(page=page):
                routes = {f"GET {hc}/compare/{A}...{C}": {
                              "status": "ahead", "total_commits": 1,
                              "commits": [api_commit(C, "release: v1.4.1")]},
                          f"GET {hc}/commits/{C}": {"files": [
                              {"filename": "VERSION"}, {"filename": base + page}]},
                          f"GET {hc}/commits/{C}/pulls": [],
                          f"GET {hc}/issues": [], f"POST {hc}/labels": {},
                          f"POST {hc}/issues": {"number": 8}}
                code, summary, _, _ = self.run_main(routes, event(), {"allowlist-file": path},
                                                    repo="drench44/example-app")
                self.assertEqual(code, want, summary)

    def repo_rules_routes(self, **kw):
        """The push A..C (a direct "backup:" commit), judged with the repo's
        own rules file read at the old tip A. D is the commit that last
        changed that file, the merge of PR #9 (head F). Keyword arguments
        change one fact at a time."""
        import base64 as b64
        F = "f" * 40
        rules = kw.get("rules", [{"name": "bot", "subject": "^backup: "}])
        body = b64.b64encode(json.dumps({"rules": list(rules)}).encode()).decode()
        head_body = kw.get("head_body", body)

        def contents(params):
            ref = params.get("ref")
            if ref in (A, D):
                return {"encoding": "base64", "content": body}
            if ref == F:
                return {"encoding": "base64", "content": head_body}
            return gh.GitHubError("Not Found", 404)

        def mark(sha, run_id, state="success"):
            return [{"context": "ci-policy/main-watch", "state": state,
                     "creator": {"login": kw.get("creator", "github-actions[bot]"),
                                 "type": kw.get("creator_type", "Bot")},
                     "target_url": f"https://github.com/drench44/demo/actions/runs/{run_id}"}]

        def run(sha):
            r = {"repository": {"full_name": kw.get("run_repo", "drench44/demo")},
                 "path": ".github/workflows/main-watch.yml", "event": kw.get("run_event", "push"),
                 "head_branch": "main", "head_sha": sha, "status": "completed",
                 "conclusion": "success"}
            return r
        d_run = run(D)
        if "run_head" in kw:
            d_run["head_sha"] = kw["run_head"]
        pr = {"number": 9, "merged_at": "2026-09-21T00:00:00Z", "base": {"ref": "main"},
              "merge_commit_sha": D, "head": {"sha": F}}
        pr_by_number = dict(pr, merged=True)
        pr_by_number.update(kw.get("pr_change", {}))
        routes = {**self.compare(api_commit(C, "backup: nightly")),
                  f"GET {R}/commits/{C}": {"files": [{"filename": "notes/x.md"}]},
                  f"GET {R}/contents/.github/main-allowlist.json": contents,
                  f"GET {R}/commits/{A}/statuses": mark(A, 70, kw.get("tip_state", "success")),
                  f"GET {R}/actions/runs/70": run(A),
                  f"GET {R}/commits": [api_commit(D, "edit the rules")],
                  f"GET {R}/commits/{D}/statuses": mark(D, 71, kw.get("edit_state", "success")),
                  f"GET {R}/actions/runs/71": d_run,
                  f"GET {R}/commits/{D}/pulls": [pr] if kw.get("edit_merged", True) else [],
                  f"GET {R}/pulls/9": kw.get("pr_lookup", pr_by_number),
                  f"GET {R}/commits/{D}": {"parents": [{"sha": "1" * 40}] * kw.get("parents", 1)},
                  f"GET {R}/commits/{C}/pulls": [],
                  f"GET {R}/issues": [{"number": 3}], f"POST {R}/issues/3/comments": {}}
        return routes

    def test_a_private_repo_keeps_its_rules_in_its_own_file(self):
        # Read at the old tip; used only when main-watch passed that tip AND
        # the file's last change was a reviewed merge main-watch passed.
        code, summary, _, fake = self.run_main(self.repo_rules_routes(), event())
        self.assertEqual(code, 0, summary)
        self.assertIn("allowed by bot", summary)
        params = [c[2] for c in fake.calls if c[1] == f"{R}/commits"][0]
        self.assertEqual(params, {"path": ".github/main-allowlist.json", "sha": A,
                                  "per_page": 1})
        code, summary, _, fake = self.run_main(self.repo_rules_routes(rules=[{"name": "bad"}]),
                                               event())
        self.assertEqual(code, 1, summary)
        self.assertIn("was not used", summary)
        # The email says it too, beside its advice to add a rule to that file.
        self.assertIn("- .github/main-allowlist.json was not used: it is not a valid rules file",
                      self.issue_bodies(fake)[-1])
        self.assertRegex(self.issue_bodies(fake)[-1], r"(?m)^- .*was not used.*\n\n\| Commit \|")
        # The reason can quote the file: a huge one must not make GitHub refuse the issue.
        code, _, _, fake = self.run_main(
            self.repo_rules_routes(rules=[{"name": "bad", "subject": "x" * 70000 + "("}]), event())
        self.assertEqual(code, 1)
        self.assertIn("was not used", self.issue_bodies(fake)[-1])
        self.assertLess(len(self.issue_bodies(fake)[-1]), 5000)

    def test_repo_rules_need_every_fact_proven(self):
        cases = {
            # (a) the status and the run behind it
            "old tip flagged": dict(tip_state="failure"),
            "creator login is not the Actions bot": dict(creator="mallory"),
            "creator is not a Bot": dict(creator_type="User"),
            "run is a pull_request run": dict(run_event="pull_request"),
            "run is in another repo": dict(run_repo="drench44/other"),
            "run head is another commit": dict(run_head="2" * 40),
            "the edit was flagged": dict(edit_state="failure"),
            # (b) the PR, read by number
            "PR not merged by number": dict(pr_change={"merged": False}),
            "PR merged as another commit": dict(pr_change={"merge_commit_sha": "3" * 40}),
            "PR into another branch": dict(pr_change={"base": {"ref": "dev"}}),
            # (c) a lookup that fails
            "PR lookup fails": dict(pr_lookup=gh.GitHubError("down", 502)),
            # (d) a merge whose file did not come from the reviewed head
            "merge with a file from another parent": dict(parents=2, head_body="e30="),
        }
        for why, kw in cases.items():
            with self.subTest(why=why):
                code, summary, _, fake = self.run_main(self.repo_rules_routes(**kw), event())
                self.assertEqual(code, 1, summary)
                self.assertIn("was not used", summary)
                self.assertIn("was not used", self.issue_bodies(fake)[-1])
                self.assertNotIn("allowed by bot", summary)
        # A merge whose file is the reviewed head's is fine.
        code, summary, _, _ = self.run_main(self.repo_rules_routes(parents=2), event())
        self.assertEqual(code, 0, summary)

    def test_a_direct_rules_edit_never_goes_live_through_a_later_green_merge(self):
        # D edited the rules file directly (flagged when pushed). A, a green
        # unrelated merge, came later and passed. A direct push relying on
        # D's rule is still refused.
        code, summary, _, _ = self.run_main(
            self.repo_rules_routes(edit_state="failure", edit_merged=False), event())
        self.assertEqual(code, 1, summary)
        self.assertIn("did not land as the merge of a PR", summary)
        self.assertNotIn("allowed by bot", summary)
        # Even if D somehow has a green mark, a direct edit is not a merge.
        code, summary, _, _ = self.run_main(self.repo_rules_routes(edit_merged=False), event())
        self.assertEqual(code, 1, summary)

    def test_allowlist_rule_cannot_pass_a_workflow_change(self):
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "policy", "main-allowlist.json")
        fh = "/repos/drench44/family-hub"
        routes = {f"GET {fh}/compare/{A}...{C}": {"status": "ahead", "total_commits": 1,
                                                  "commits": [api_commit(C, "release: v1.4.1")]},
                  f"GET {fh}/commits/{C}": {"files": [
                      {"filename": "VERSION"}, {"filename": ".github/workflows/ci.yml"}]},
                  f"GET {fh}/commits/{C}/pulls": [],
                  f"GET {fh}/issues": [], f"POST {fh}/labels": {},
                  f"POST {fh}/issues": {"number": 8}}
        code, summary, _, _ = self.run_main(routes, event(), {"allowlist-file": path},
                                            repo="drench44/family-hub")
        self.assertEqual(code, 1, summary)
        self.assertIn("no merged PR", summary)

    def test_release_allowed_via_allowlist_file(self):
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "policy", "main-allowlist.json")
        fh = "/repos/drench44/family-hub"
        routes = {f"GET {fh}/compare/{A}...{C}": {"status": "ahead", "total_commits": 1,
                                                  "commits": [api_commit(C, "release: v1.4.1")]},
                  f"GET {fh}/commits/{C}": {"files": [
                      {"filename": "VERSION"}, {"filename": "CHANGELOG.md"},
                      {"filename": "src/family_hub/web/static/index.html"}]}}
        code, summary, _, _ = self.run_main(routes, event(), {"allowlist-file": path},
                                            repo="drench44/family-hub")
        self.assertEqual(code, 0, summary)
        self.assertIn("allowed by release script", summary)

    def test_odd_branch_input_or_event_sha_fails_loudly(self):
        code, summary, _, _ = self.run_main({}, event(), {"branch": "main?x=1"})
        self.assertEqual(code, 1, summary)
        code, summary, _, _ = self.run_main({}, event(before="1" * 20 + "/../../x"))
        self.assertEqual(code, 1, summary)
        self.assertIn("not a sha", summary)

    def test_other_branch_is_skipped(self):
        code, summary, _, fake = self.run_main({}, event(ref="refs/heads/feature"))
        self.assertEqual(code, 0)
        self.assertIn("skipped", summary)
        self.assertEqual(fake.calls, [])

    def test_branch_input_overrides_default(self):
        ev = event(ref="refs/heads/master")
        routes = {**self.compare(api_commit(C, "x")), f"GET {R}/commits/{C}/pulls": [
            merged_pr(base="master")], **green_checks()}
        code, summary, _, _ = self.run_main(routes, ev, {"branch": "master"})
        self.assertEqual(code, 0, summary)

    def test_api_failure_fails_loudly_and_opens_an_issue(self):
        routes = {f"GET {R}/compare/{A}...{C}": gh.GitHubError("down", 500),
                  f"GET {R}/issues": [], f"POST {R}/labels": {},
                  f"POST {R}/issues": {"number": 12}}
        code, summary, _, fake = self.run_main(routes, event())
        self.assertEqual(code, 1)
        self.assertIn("could not run", summary)
        issue = [b for p, b in fake.posts if p == f"{R}/issues"]
        self.assertEqual(len(issue), 1)
        self.assertIn("could not check a push", issue[0]["body"])

    def test_unexpected_error_is_loud_too(self):
        routes = {f"GET {R}/compare/{A}...{C}": {"status": "ahead", "total_commits": 1,
                                                  "commits": [api_commit(C, "x")]},
                  f"GET {R}/commits/{C}/pulls": lambda _: 1 / 0,
                  f"GET {R}/issues": [], f"POST {R}/labels": {},
                  f"POST {R}/issues": {"number": 3}}
        code, summary, _, _ = self.run_main(routes, event())
        self.assertEqual(code, 1)
        self.assertIn("ZeroDivisionError", summary)

    def test_push_to_other_protected_branch_is_an_error(self):
        # The caller watches main but main-watch was told another branch:
        # nothing was checked, so the run must not look green.
        with mock.patch.object(gh, "annotate") as annotate:
            code, _, _, _ = self.run_main({}, event(ref="refs/heads/master"))
        self.assertEqual(code, 1)
        self.assertEqual(annotate.call_args[0][0], "error")

    def test_rewind_marks_the_new_tip_failed(self):
        routes = {**self.compare(status="behind"),
                  f"GET {R}/issues": [], f"POST {R}/labels": {}, f"POST {R}/issues": {"number": 2}}
        code, _, _, fake = self.run_main(routes, event())
        self.assertEqual(code, 1)
        st = self.statuses(fake)[C]
        self.assertEqual(st["state"], "failure")
        self.assertIn("Force push", st["description"])

    def test_bad_allow_rules_fail_loudly(self):
        code, summary, _, _ = self.run_main({}, event(), {"allow-rules": "nope"})
        self.assertEqual(code, 1)
        self.assertIn("allow-rules", summary)

    def test_force_push_with_clean_commits_still_alerts(self):
        routes = {**self.compare(api_commit(C, "x"), status="diverged"),
                  f"GET {R}/commits/{C}/pulls": [merged_pr()], **green_checks(),
                  f"GET {R}/issues": [], f"POST {R}/labels": {}, f"POST {R}/issues": {"number": 1}}
        code, summary, _, fake = self.run_main(routes, event(forced=True))
        self.assertEqual(code, 1)
        self.assertIn("Force push", self.issue_bodies(fake)[-1])


    def test_checks_running_at_merge_wait_without_an_issue(self):
        routes = {**self.compare(api_commit(C, "Stats update (#5)")),
                  f"GET {R}/commits/{C}/pulls": [merged_pr()],
                  **green_checks(runs=[run("lint"), run("Vitest", status="queued")])}
        with mock.patch.object(main_watch, "utcnow", return_value=NOW):
            code, summary, out, fake = self.run_main(routes, event())
        self.assertEqual(code, 0, summary)
        self.assertIn("result=pending", out)
        self.assertIn("WAIT", summary)
        self.assertEqual(self.issue_bodies(fake), [])
        st = self.statuses(fake)[C]
        self.assertEqual(st["state"], "pending")
        self.assertTrue(st["description"].startswith("PR #5: waiting on head"), st)

    def test_status_write_failure_fails_the_job(self):
        routes = {**self.compare(api_commit(C, "Feature (#5)")),
                  f"GET {R}/commits/{C}/pulls": [merged_pr()], **green_checks(),
                  f"POST {R}/statuses/*": gh.GitHubError("Resource not accessible", 403)}
        with mock.patch.object(gh, "annotate") as annotate:
            code, summary, _, _ = self.run_main(routes, event())
        self.assertEqual(code, 1)
        self.assertIn("Could not set the ci-policy/main-watch status", summary)
        self.assertTrue(any("statuses: write" in c[0][1] for c in annotate.call_args_list))

    def test_set_status_false_writes_none(self):
        routes = {**self.compare(api_commit(C, "Feature (#5)")),
                  f"GET {R}/commits/{C}/pulls": [merged_pr()], **green_checks()}
        code, _, _, fake = self.run_main(routes, event(), {"set-status": "false"})
        self.assertEqual(code, 0)
        self.assertEqual(self.statuses(fake), {})

    def test_bad_timeout_input_fails_loudly(self):
        code, summary, _, _ = self.run_main({}, event(), {"pending-timeout-minutes": "-5"})
        self.assertEqual(code, 1)
        self.assertIn("pending-timeout-minutes", summary)

    def test_crash_writes_no_status(self):
        # The audit reads "no status" as "never judged"; a crash must leave it so.
        routes = {**self.compare(api_commit(C, "x")),
                  f"GET {R}/commits/{C}/pulls": lambda _: 1 / 0,
                  f"GET {R}/issues": [], f"POST {R}/labels": {}, f"POST {R}/issues": {"number": 3}}
        code, _, _, fake = self.run_main(routes, event())
        self.assertEqual(code, 1)
        self.assertEqual(self.statuses(fake), {})

    def test_branch_deletion_opens_issue_and_marks_nothing(self):
        routes = {f"GET {R}/issues": [], f"POST {R}/labels": {}, f"POST {R}/issues": {"number": 8}}
        code, _, out, fake = self.run_main(routes, event(after="0" * 40, deleted=True))
        self.assertEqual(code, 1)
        self.assertIn("result=alert", out)
        self.assertIn("was deleted", self.issue_bodies(fake)[-1])
        self.assertEqual(self.statuses(fake), {})

    def test_workflow_ref_feeds_auto_require(self):
        routes = {**self.compare(api_commit(C, "Feature (#5)")),
                  f"GET {R}/commits/{C}/pulls": [merged_pr()], **green_checks(runs=[]),
                  f"GET {R}/actions/workflows": {"workflows": [
                      {"path": ".github/workflows/main-watch.yml", "state": "active"}]}}
        code, summary, _, _ = self.run_main(
            routes, event(), extra={
                "GITHUB_WORKFLOW_REF":
                    "drench44/demo/.github/workflows/main-watch.yml@refs/heads/main"})
        self.assertEqual(code, 0, summary)
        self.assertIn("none are required", summary)


class RecheckTests(unittest.TestCase):
    """The scheduled run re-reads checks for commits a push left pending."""

    run_main = MainTests.run_main
    issue_bodies = staticmethod(MainTests.issue_bodies)
    statuses = staticmethod(MainTests.statuses)

    SCHEDULE = {"GITHUB_EVENT_NAME": "schedule"}

    def recheck(self, routes, now=NOW, inputs=None):
        ev = {"schedule": "17 * * * *", "repository": {"default_branch": "main"}}
        with mock.patch.object(main_watch, "utcnow", return_value=now):
            return self.run_main(routes, ev, inputs, extra=self.SCHEDULE)

    def base_routes(self, head_runs):
        return {
            f"GET {R}/commits": [api_commit(C, "Stats update (#5)"), api_commit(B, "older")],
            f"GET {R}/commits/{C}/status": {"statuses": [
                {"context": "ci-policy/main-watch", "state": "pending",
                 "description": "PR #5: waiting on head eeeeeee checks: Vitest is queued"}]},
            f"GET {R}/commits/{B}/status": {"statuses": [
                {"context": "ci-policy/main-watch", "state": "success"}]},
            f"GET {R}/pulls/5": merged_pr(merge_sha=C),
            **green_checks(runs=head_runs),
        }

    def test_pending_commit_turns_green(self):
        code, summary, out, fake = self.recheck(self.base_routes([run("lint"), run("Vitest")]))
        self.assertEqual(code, 0, summary)
        self.assertIn("result=pass", out)
        self.assertEqual(set(self.statuses(fake)), {C})
        self.assertEqual(self.statuses(fake)[C]["state"], "success")
        self.assertEqual(self.issue_bodies(fake), [])
        # By position, not date: a commit inside a merged PR keeps an old date.
        params = [c for c in fake.calls if c[1] == f"{R}/commits"][0][2]
        self.assertEqual(params, {"sha": "main", "per_page": 50})

    def test_still_running_stays_pending(self):
        code, _, out, fake = self.recheck(self.base_routes([run("Vitest", status="queued")]))
        self.assertEqual(code, 0)
        self.assertIn("result=pending", out)
        self.assertEqual(self.statuses(fake)[C]["state"], "pending")

    def test_timeout_flags_and_opens_an_issue(self):
        routes = {**self.base_routes([run("Vitest", status="queued")]),
                  f"GET {R}/issues": [], f"POST {R}/labels": {},
                  f"POST {R}/issues": {"number": 21}}
        code, summary, out, fake = self.recheck(routes, now=LATE)
        self.assertEqual(code, 1)
        self.assertIn("result=alert", out)
        self.assertEqual(self.statuses(fake)[C]["state"], "failure")
        body = self.issue_bodies(fake)[-1]
        self.assertIn("re-checked commits", body)
        self.assertIn("still not green 240 minutes after the merge", body)

    def test_late_failure_flags(self):
        routes = {**self.base_routes([run("Vitest", conclusion="failure")]),
                  f"GET {R}/issues": [{"number": 3}], f"POST {R}/issues/3/comments": {}}
        code, summary, _, fake = self.recheck(routes)
        self.assertEqual(code, 1)
        self.assertIn("commented on #3", summary)

    def test_nothing_pending_is_quiet(self):
        routes = {f"GET {R}/commits": [api_commit(B, "older")],
                  f"GET {R}/commits/{B}/status": {"statuses": []}}
        code, summary, out, fake = self.recheck(routes)
        self.assertEqual(code, 0)
        self.assertIn("result=pass", out)
        self.assertIn("is waiting on checks", summary)
        self.assertIn("None of the 1 newest commits", summary)
        self.assertEqual(fake.posts, [])

    def test_description_without_pr_falls_back_to_a_full_verdict(self):
        routes = {f"GET {R}/commits": [api_commit(C, "x")],
                  f"GET {R}/commits/{C}/status": {"statuses": [
                      {"context": "ci-policy/main-watch", "state": "pending",
                       "description": "something else"}]},
                  f"GET {R}/commits/{C}/pulls": [merged_pr()], **green_checks()}
        code, summary, _, fake = self.recheck(routes)
        self.assertEqual(code, 0, summary)
        self.assertEqual(self.statuses(fake)[C]["state"], "success")

    def test_schedule_payload_without_repository_uses_github_ref(self):
        routes = self.base_routes([run("lint"), run("Vitest")])
        with mock.patch.object(main_watch, "utcnow", return_value=NOW):
            code, summary, _, fake = self.run_main(
                routes, {"schedule": "41 * * * *"},
                extra={"GITHUB_EVENT_NAME": "schedule", "GITHUB_REF": "refs/heads/main"})
        self.assertEqual(code, 0, summary)
        self.assertEqual(self.statuses(fake)[C]["state"], "success")

    def test_workflow_dispatch_is_a_recheck(self):
        routes = self.base_routes([run("lint"), run("Vitest")])
        with mock.patch.object(main_watch, "utcnow", return_value=NOW):
            code, summary, _, fake = self.run_main(
                routes, {"repository": {"default_branch": "main"}},
                extra={"GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF": "refs/heads/main"})
        self.assertEqual(code, 0, summary)
        self.assertEqual(self.issue_bodies(fake), [])
        self.assertEqual(self.statuses(fake)[C]["state"], "success")

    def test_named_pr_not_merged_falls_back_to_a_full_verdict(self):
        routes = {**self.base_routes([run("Vitest")]),
                  f"GET {R}/pulls/5": dict(merged_pr(), merged_at=None),
                  f"GET {R}/commits/{C}/pulls": [],
                  f"GET {R}/issues": [{"number": 3}], f"POST {R}/issues/3/comments": {}}
        code, _, _, fake = self.recheck(routes)
        self.assertEqual(code, 1)
        self.assertEqual(self.statuses(fake)[C]["state"], "failure")
        self.assertIn("no merged PR", self.issue_bodies(fake)[-1])

    def test_named_pr_into_another_branch_is_not_trusted(self):
        routes = {**self.base_routes([run("Vitest")]),
                  f"GET {R}/pulls/5": merged_pr(merge_sha=C, base="release"),
                  f"GET {R}/commits/{C}/pulls": [],
                  f"GET {R}/issues": [{"number": 3}], f"POST {R}/issues/3/comments": {}}
        code, _, _, fake = self.recheck(routes)
        self.assertEqual(code, 1)
        self.assertEqual(self.statuses(fake)[C]["state"], "failure")
        self.assertIn("no merged PR", self.issue_bodies(fake)[-1])

    def test_named_pr_that_did_not_bring_the_commit_is_not_trusted(self):
        # A pending status naming some green PR must not vouch for a commit
        # that PR did not land (an older base commit, a direct push).
        routes = {**self.base_routes([run("Vitest")]),
                  f"GET {R}/pulls/5": merged_pr(merge_sha=D),
                  f"GET {R}/pulls/5/commits": [{"sha": HEAD}, {"sha": D}],
                  f"GET {R}/commits/{C}/pulls": [],
                  f"GET {R}/issues": [{"number": 3}], f"POST {R}/issues/3/comments": {}}
        code, _, _, fake = self.recheck(routes)
        self.assertEqual(code, 1)
        self.assertEqual(self.statuses(fake)[C]["state"], "failure")

    def test_named_pr_own_commit_is_trusted(self):
        routes = {**self.base_routes([run("lint"), run("Vitest")]),
                  f"GET {R}/pulls/5": merged_pr(merge_sha=D),
                  f"GET {R}/pulls/5/commits": [{"sha": C}, {"sha": HEAD}]}
        code, summary, _, fake = self.recheck(routes)
        self.assertEqual(code, 0, summary)
        self.assertEqual(self.statuses(fake)[C]["state"], "success")
        # Judged through PR #5 directly, not the commit's own PR lookup.
        self.assertNotIn(("GET", f"{R}/commits/{C}/pulls", None), fake.calls)

    def test_recheck_pages_while_pending_commits_remain(self):
        def page_of(params):
            n = params.get("page", 1)
            if n == 1:
                return [api_commit("%040x" % i, "x") for i in range(1, 51)]
            return [api_commit(C, "Stats update (#5)")]
        routes = self.base_routes([run("lint"), run("Vitest")])
        routes[f"GET {R}/commits"] = page_of
        pending = {"statuses": [{"context": "ci-policy/main-watch", "state": "pending",
                                 "description": "waiting"}]}
        routes[f"GET {R}/commits/{'%040x' % 1}/status"] = pending
        routes[f"GET {R}/commits/{'%040x' % 1}/pulls"] = [merged_pr(merge_sha="%040x" % 1)]
        for i in range(2, 51):
            routes[f"GET {R}/commits/{'%040x' % i}/status"] = {"statuses": []}
        code, summary, _, fake = self.recheck(routes)
        self.assertEqual(code, 0, summary)
        self.assertEqual(self.statuses(fake)[C]["state"], "success")

    def test_recheck_reports_pending_commits_beyond_its_bound(self):
        pending = {"statuses": [{"context": "ci-policy/main-watch", "state": "pending",
                                 "description": "PR #5: waiting"}]}
        routes = {f"GET {R}/commits": lambda params: [api_commit(C, "x")] * 50,
                  f"GET {R}/commits/{C}/status": pending,
                  f"GET {R}/pulls/5": merged_pr(merge_sha=C), **green_checks(),
                  f"GET {R}/issues": [{"number": 3}], f"POST {R}/issues/3/comments": {}}
        code, summary, _, _ = self.recheck(routes)
        self.assertEqual(code, 1, summary)
        self.assertIn("were not re-checked", summary)

    def test_recheck_keeps_paging_past_a_quiet_page_of_recent_commits(self):
        recent = "2026-09-21T23:00:00Z"            # within timeout + margin of NOW

        def page_of(params):
            if params.get("page", 1) == 1:
                return [dict(api_commit("%040x" % i, "x"),
                             commit={"message": "x", "committer": {"date": recent}})
                        for i in range(1, 51)]
            return [api_commit(C, "Stats update (#5)")]
        routes = self.base_routes([run("lint"), run("Vitest")])
        routes[f"GET {R}/commits"] = page_of
        for i in range(1, 51):
            routes[f"GET {R}/commits/{'%040x' % i}/status"] = {"statuses": []}
        code, summary, _, fake = self.recheck(routes)
        self.assertEqual(code, 0, summary)
        self.assertEqual(self.statuses(fake)[C]["state"], "success")

    def test_recheck_stops_at_a_quiet_page_of_old_commits(self):
        old = "2026-08-01T00:00:00Z"
        calls = []

        def page_of(params):
            calls.append(params.get("page", 1))
            return [dict(api_commit("%040x" % i, "x"),
                         commit={"message": "x", "committer": {"date": old}})
                    for i in range(1, 51)]
        routes = {f"GET {R}/commits": page_of}
        for i in range(1, 51):
            routes[f"GET {R}/commits/{'%040x' % i}/status"] = {"statuses": []}
        code, summary, _, _ = self.recheck(routes)
        self.assertEqual((code, calls), (0, [1]), summary)

    def test_heartbeat_flags_an_audit_that_has_not_succeeded(self):
        wf = f"GET {R}/actions/workflows/main-watch-audit.yml/runs"
        quiet = {f"GET {R}/commits": [api_commit(B, "older")],
                 f"GET {R}/commits/{B}/status": {"statuses": []},
                 f"GET {R}/issues": [{"number": 3}], f"POST {R}/issues/3/comments": {}}
        inputs = {"audit-workflow": "main-watch-audit.yml"}
        for why, runs, want in (
                ("fresh", [{"updated_at": "2026-09-21T12:00:00Z"}], 0),
                ("old", [{"updated_at": "2026-09-19T00:00:00Z"}], 1),
                ("never", [], 1)):
            with self.subTest(why=why):
                code, summary, _, _ = self.recheck(dict(quiet, **{wf: {"workflow_runs": runs}}),
                                                   inputs=inputs)
                self.assertEqual(code, want, summary)
                if want:
                    self.assertIn("main-watch-audit.yml", summary)
        code, summary, _, _ = self.recheck(quiet, inputs={"audit-workflow": "../x"})
        self.assertEqual(code, 1, summary)

    def test_recheck_api_failure_is_loud(self):
        routes = {f"GET {R}/commits": gh.GitHubError("down", 502),
                  f"GET {R}/issues": [], f"POST {R}/labels": {},
                  f"POST {R}/issues": {"number": 4}}
        code, summary, _, fake = self.recheck(routes)
        self.assertEqual(code, 1)
        self.assertIn("could not re-check pending commits", self.issue_bodies(fake)[0])

if __name__ == "__main__":
    unittest.main()
