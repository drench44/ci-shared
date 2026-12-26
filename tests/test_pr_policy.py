import base64
import unittest
from unittest import mock

from fakes import ActionsEnv, FakeGitHub
from ci_policy import gh, pr_policy
from ci_policy.pr_policy import (Config, FileChange, PullRequest, evaluate,
                                 gitattributes_globs, regression_claim)

BAND1 = "Review band: one agent (code-reviewer), ordinary code change.\n"


def find_band(body):
    """The count and the wording, as rule 1 reads them."""
    return pr_policy.read_band(body)[:2]


def pr(body=BAND1, title="Add a thing", files=None, author="drench44", bot=False, labels=None):
    return PullRequest(number=7, title=title, body=body, author=author, author_is_bot=bot,
                       files=files if files is not None else [FileChange("src/app.py", 10, 2)],
                       labels=labels or [])


def check(result, rule):
    return next(c for c in result.checks if c.rule == rule)


def outcome(result, rule):
    return check(result, rule).outcome


class AuthorTests(unittest.TestCase):
    def test_bot_passes_with_skip(self):
        r = evaluate(pr(body="", author="dependabot[bot]", bot=True), Config())
        self.assertTrue(r.passed)
        self.assertEqual([c.rule for c in r.checks], ["author"])
        self.assertIn("bot", r.checks[0].summary)

    def test_non_owner_passes_with_skip(self):
        r = evaluate(pr(body="", author="somecontrib"), Config())
        self.assertTrue(r.passed)
        self.assertIn("not an owner", r.checks[0].summary)

    def test_owner_match_ignores_case(self):
        r = evaluate(pr(body="", author="Drench44"), Config())
        self.assertFalse(r.passed)

    def test_custom_owners(self):
        r = evaluate(pr(body="", author="somecontrib"), Config(owners=["drench44", "somecontrib"]))
        self.assertFalse(r.passed)


class BandWordingTests(unittest.TestCase):
    """Phrasings copied from real drench44 PR bodies (2026-08 and 2026-09)."""

    REAL = [
        ("Review-band: 1 (scripts and tooling; code-reviewer, plus silent-failure-hunter)", 1),
        ("## Review band\n\nTHREE-agent band (the diff touches `deploy/box/ci.sh`)", 3),
        ("Band: ONE agent for ordinary code, raised by triggers", 1),
        ("Docs-only (Tier C, ZERO agents per the band: `.claude/**` only).", 0),
        ("Release-only change: VERSION, CHANGELOG. Review band: zero agents (no code change).", 0),
        ("## Review band\n\nThis is a high-risk change. All three review agents ran three times.", 3),
        ("- All three review agents ran. Their findings are fixed in the last commit.", 3),
        ("- Reviewed by the three review agents. Their findings are fixed in this branch.", 3),
        ("Three-agent review (code-reviewer, silent-failure-hunter, pr-test-analyzer), then more.", 3),
        ("Review band: three agents per this repo's CLAUDE.md.", 3),
        ("Review band: none beyond self-review. Test-only diff (4 files, fixtures only).", 0),
        ("- [x] Reviewed by the code-reviewer agent (band 1, CI/infra config change)", 1),
        ("Review: three-agent band (touches a boot unit on hardware).", 3),
        ("Review band: **zero agents**. One data row in a register, no logic.", 0),
        ("Review band: ONE agent (code-reviewer). It's a normal code change.", 1),
        ("- Review band: THREE agents (code-reviewer, silent-failure-hunter, pr-test-analyzer).", 3),
        ("**Review band: 3 agents (user-facing wall display plus the radar data path).**", 3),
        ("The band is one agent (code-reviewer), for ordinary code.", 1),
        ("Band: two agents on the board fix (code-reviewer and silent-failure-hunter)", 2),
        ("Band: **three agents** (code-reviewer, silent-failure-hunter, pr-test-analyzer)", 3),
        ("> **Review-band:** 0 (docs only)", 0),
    ]

    def test_real_phrasings_are_found(self):
        for text, want in self.REAL:
            with self.subTest(text=text):
                band, said = find_band(text)
                self.assertEqual(band, want, said)
                self.assertTrue(said)

    def test_no_band_statement(self):
        for text in ["", "Adds a thing.\n\n## Test plan\n- ran it",
                     "Holidays price with the weekend bands everywhere. Default none.",
                     "Band names and 5-9pm were hardcoded; now derived from tou.bands.",
                     "The price-band label went stale.",
                     "Fixes the band layout so no agents overlap.\nOne agent panel moved."]:
            with self.subTest(text=text):
                self.assertEqual(find_band(text), (None, ""))

    def test_band_line_wins_over_later_agent_mention(self):
        band, _ = find_band("Review band: one agent.\n\nLater three agents looked at docs.")
        self.assertEqual(band, 1)

    def test_band_in_html_comment_is_ignored(self):
        r = evaluate(pr(body="<!-- Review band: one agent -->\nNothing else."), Config())
        self.assertEqual(outcome(r, "band"), "fail")

    def test_missing_band_fails_with_example(self):
        r = evaluate(pr(body="Does a thing."), Config())
        self.assertFalse(r.passed)
        self.assertIn("Review band: one agent", check(r, "band").details[0])

    def test_present_band_passes(self):
        r = evaluate(pr(), Config())
        self.assertEqual(outcome(r, "band"), "pass")
        self.assertIn("1 review agent", check(r, "band").summary)


class RegressionWordingTests(unittest.TestCase):
    def test_claim_inside_template_comment_is_ignored(self):
        r = evaluate(pr(body=BAND1 + "<!-- If this fixes a regression, add a test. -->"),
                     Config())
        self.assertEqual(check(r, "regression-test").outcome, "skip")

    def test_claims(self):
        for title, body in [("Fix regression in leak chart", ""),
                            ("Leak chart regressed", ""),
                            ("Leak chart", "Fixes a regression from #88."),
                            ("Leak chart", "This fixes the chart regression Jon saw."),
                            ("Leak chart", "The regression introduced by the parser change."),
                            ("Leak chart", "Broken in #1089, restored here."),
                            ("Leak chart", "It regressed after the refactor.")]:
            with self.subTest(title=title, body=body):
                self.assertIsNotNone(regression_claim(title, body))

    def test_not_claims(self):
        for title, body in [("Add a thing", ""),
                            ("Add regression tests for the parser", ""),
                            ("Leak chart", "No regressions in the full suite."),
                            ("Leak chart", "Regression risk: low."),
                            ("Leak chart", "Ran the regression suite and the regression rig."),
                            ("Leak chart", "Refactor without any regression."),
                            ("Leak chart", "See #88 for context."),
                            ("Progressive loading", "Uses progression bars."),
                            ("Leak chart", "Fixed the typo. A regression suite ran.")]:
            with self.subTest(title=title, body=body):
                self.assertIsNone(regression_claim(title, body))


class RegressionRuleTests(unittest.TestCase):
    def test_claim_without_test_fails(self):
        r = evaluate(pr(title="Fix regression in the leak chart"), Config())
        self.assertEqual(outcome(r, "regression-test"), "fail")
        self.assertFalse(r.passed)

    def test_claim_with_test_passes(self):
        for path in ["tests/test_leak.py", "src/leak.test.ts", "web/lib/jobs.test.ts",
                     "src/__tests__/leak.tsx", "e2e/data.spec.ts", "test_thing.py",
                     "pkg/leak_test.go", "tests/deploy/run-tests.sh", "t/hook.bats"]:
            with self.subTest(path=path):
                files = [FileChange("src/leak.ts", 5, 1), FileChange(path, 20, 0, "added")]
                r = evaluate(pr(title="Fix regression in the leak chart", files=files), Config())
                self.assertEqual(outcome(r, "regression-test"), "pass")

    def test_non_test_lookalikes_do_not_count(self):
        for path in ["src/latest.json", "docs/attestation.md", "src/contest.ts"]:
            with self.subTest(path=path):
                files = [FileChange("src/leak.ts", 5, 1), FileChange(path, 2, 0)]
                r = evaluate(pr(title="Fix regression", files=files), Config())
                self.assertEqual(outcome(r, "regression-test"), "fail")

    def test_deleting_a_test_does_not_count(self):
        files = [FileChange("src/leak.ts", 5, 1), FileChange("tests/test_leak.py", 0, 30, "removed")]
        r = evaluate(pr(title="Fix regression", files=files), Config())
        self.assertEqual(outcome(r, "regression-test"), "fail")

    def test_renamed_into_tests_counts(self):
        files = [FileChange("tests/test_new.py", 3, 0, "renamed", previous_path="old.py")]
        r = evaluate(pr(title="Fix regression", files=files), Config())
        self.assertEqual(outcome(r, "regression-test"), "pass")

    def test_regression_label_triggers_rule(self):
        r = evaluate(pr(labels=["regression"]), Config())
        self.assertEqual(outcome(r, "regression-test"), "fail")

    def test_escape_line_turns_fail_into_warn(self):
        body = BAND1 + "Regression-test: the bug was a typo in a config value.\n"
        r = evaluate(pr(title="Fix regression", body=body), Config())
        self.assertEqual(outcome(r, "regression-test"), "warn")
        self.assertTrue(r.passed)

    def test_empty_escape_line_does_not_count(self):
        r = evaluate(pr(title="Fix regression", body=BAND1 + "Regression-test:\n"), Config())
        self.assertEqual(outcome(r, "regression-test"), "fail")

    def test_escape_label(self):
        r = evaluate(pr(title="Fix regression", labels=["no-regression-test"]), Config())
        self.assertEqual(outcome(r, "regression-test"), "warn")

    def test_no_claim_skips(self):
        r = evaluate(pr(), Config())
        self.assertEqual(outcome(r, "regression-test"), "skip")


class SizeTests(unittest.TestCase):
    def sized(self, *changes, body=BAND1, labels=None, cfg=None):
        files = [FileChange(p, a, d) for p, a, d in changes]
        return evaluate(pr(files=files, body=body, labels=labels), cfg or Config())

    def test_small_passes(self):
        self.assertEqual(outcome(self.sized(("a.py", 100, 50)), "size"), "pass")

    def test_limits_are_exclusive(self):
        self.assertEqual(outcome(self.sized(("a.py", 800, 0)), "size"), "pass")
        self.assertEqual(outcome(self.sized(("a.py", 801, 0)), "size"), "warn")
        self.assertEqual(outcome(self.sized(("a.py", 2500, 0)), "size"), "warn")
        self.assertEqual(outcome(self.sized(("a.py", 2501, 0)), "size"), "fail")

    def test_deletions_count(self):
        self.assertEqual(outcome(self.sized(("a.py", 1300, 1300)), "size"), "fail")

    def test_label_override(self):
        r = self.sized(("a.py", 3000, 0), labels=["Size-Override"])
        self.assertEqual(outcome(r, "size"), "warn")
        self.assertIn("label", check(r, "size").summary)
        self.assertTrue(r.passed)

    def test_body_line_override(self):
        r = self.sized(("a.py", 3000, 0), body=BAND1 + "Size-override: one generated migration\n")
        self.assertEqual(outcome(r, "size"), "warn")
        self.assertIn("one generated migration", check(r, "size").summary)

    def test_empty_override_line_does_not_count(self):
        r = self.sized(("a.py", 3000, 0), body=BAND1 + "Size-override:\n")
        self.assertEqual(outcome(r, "size"), "fail")

    def test_override_in_comment_does_not_count(self):
        r = self.sized(("a.py", 3000, 0), body=BAND1 + "<!-- Size-override: x -->\n")
        self.assertEqual(outcome(r, "size"), "fail")

    def test_lockfiles_and_generated_not_counted(self):
        r = self.sized(("src/a.ts", 100, 0), ("package-lock.json", 9000, 4000),
                       ("web/pnpm-lock.yaml", 5000, 0), ("uv.lock", 3000, 0),
                       ("src/api/generated/client.ts", 4000, 0), ("app.min.js", 3000, 0),
                       ("src/__snapshots__/x.snap", 3000, 0), ("tests/fixtures/night.json", 8000, 0))
        self.assertEqual(outcome(r, "size"), "pass")
        self.assertIn("100 changed lines", check(r, "size").summary)
        self.assertIn("not counted", check(r, "size").summary)

    def test_rename_out_of_vendor_is_not_counted(self):
        r = evaluate(pr(files=[FileChange("src/big.ts", 3000, 0, "renamed",
                                          previous_path="vendor/big.ts")]), Config())
        # Either path being ignored is enough to skip it: moving vendored code is not authored.
        self.assertEqual(outcome(r, "size"), "pass")

    def test_custom_limits(self):
        r = self.sized(("a.py", 60, 0), cfg=Config(size_warn=10, size_fail=50))
        self.assertEqual(outcome(r, "size"), "fail")

    def test_biggest_files_listed(self):
        r = self.sized(("a.py", 2000, 0), ("b.py", 900, 0))
        self.assertIn("`a.py` 2000", check(r, "size").details)


BAND0 = "Review band: 0, no review agents (docs only).\n"


class BandFloorTests(unittest.TestCase):
    def floor(self, *paths, body=BAND0, cfg=None, **kw):
        files = [p if isinstance(p, FileChange) else FileChange(p, 1, 1) for p in paths]
        return check(evaluate(pr(body=body, files=files, **kw), cfg or Config()), "band-floor")

    def test_band_zero_on_plain_docs_passes(self):
        c = self.floor("README.md", "docs/guide.md", "src/app.py")
        self.assertEqual(c.outcome, "pass")
        self.assertIn("no rules file", c.summary)

    def test_band_zero_on_each_default_rules_path_fails(self):
        for path in ("CLAUDE.md", "apps/web/CLAUDE.md", "AGENTS.md", "apps/web/AGENTS.md",
                     "CLAUDE.local.md", "apps/web/CLAUDE.local.md",
                     ".claude", "apps/web/.claude",       # a symlink or a submodule
                     ".github", ".githooks",
                     "web.service.d/override.conf", "deploy/units/web.service.d/env.conf",
                     "deploy/backup.timer.d/when.conf",
                     ".githooks/pre-push",
                     ".claude/settings.json",
                     "apps/web/.claude/skills/x/SKILL.md", "skills/release/SKILL.md",
                     "hooks/guard.py", ".github/workflows/ci.yml", ".github/dependabot.yml",
                     "deploy/box/audit.timer", "audit.service"):
            with self.subTest(path=path):
                c = self.floor(path)
                self.assertEqual(c.outcome, "fail")
                self.assertIn(f"`{path}`", c.summary)

    def test_lookalikes_are_not_rules_files(self):
        for path in ("docs/CLAUDE.md.bak", "src/hooks/useThing.ts", "docs/skills/list.md",
                     "notes/claude/x.md", "docs/timer.md", "github/x.yml"):
            with self.subTest(path=path):
                self.assertEqual(self.floor(path).outcome, "pass")

    def test_a_deleted_rules_file_counts(self):
        c = self.floor(FileChange("hooks/guard.py", 0, 40, status="removed"))
        self.assertEqual(c.outcome, "fail")

    def test_a_rename_out_of_a_rules_path_counts(self):
        c = self.floor(FileChange("docs/old-guard.py", 0, 0, status="renamed",
                                  previous_path="hooks/guard.py"))
        self.assertEqual(c.outcome, "fail")
        # Named by the path that makes it a rules file, then where it went.
        self.assertIn("`hooks/guard.py -> docs/old-guard.py`", c.summary)

    def test_a_rename_into_a_rules_path_is_named_by_its_new_path(self):
        c = self.floor(FileChange("hooks/guard.py", 0, 0, status="renamed",
                                  previous_path="docs/guard.py"))
        self.assertEqual(c.outcome, "fail")
        self.assertIn("`hooks/guard.py`", c.summary)
        self.assertNotIn("->", c.summary)

    def test_any_band_above_zero_passes_with_rules_files(self):
        for body in (BAND1, "Review band: three agents (all three).\n"):
            with self.subTest(body=body):
                c = self.floor("CLAUDE.md", "hooks/guard.py", body=body)
                self.assertEqual(c.outcome, "pass")
                self.assertIn("2 rules file(s)", c.summary)

    def test_no_band_is_a_skip_and_the_band_rule_still_fails(self):
        r = evaluate(pr(body="nothing here", files=[FileChange("CLAUDE.md", 1, 1)]), Config())
        self.assertEqual(outcome(r, "band-floor"), "skip")
        self.assertEqual(outcome(r, "band"), "fail")
        self.assertFalse(r.passed)

    def test_the_failure_fails_the_whole_result(self):
        r = evaluate(pr(body=BAND0, files=[FileChange("CLAUDE.md", 1, 1)]), Config())
        self.assertFalse(r.passed)
        self.assertEqual(outcome(r, "band"), "pass")

    def test_extra_globs_add_to_the_defaults(self):
        cfg = Config(rules=pr_policy.GlobSet(pr_policy.DEFAULT_RULES_GLOBS + ["deploy/**"]))
        self.assertEqual(self.floor("deploy/notes.md", cfg=cfg).outcome, "fail")
        self.assertEqual(self.floor("CLAUDE.md", cfg=cfg).outcome, "fail")
        self.assertEqual(self.floor("deploy/notes.md").outcome, "pass")

    def test_many_rules_files_are_listed_up_to_five(self):
        c = self.floor(*[f"hooks/h{i}.py" for i in range(8)])
        self.assertIn("8 rules file(s)", c.summary)
        self.assertIn("... and 3 more", c.summary)

    UNCLEAR = (
        "Review band: skipped (one-line docs change)",
        "Review band: code-reviewer ran, no findings",
        "Review band: 2 of 3 agents ran",
        "Review band: docs only, one line in a rule file, no agents",
        # A count beside "agent" that is not a review that ran.
        "Review band: docs only, no review needed; one agent would be too many",
        "Review band: skipped, one agent would be overkill",
        "Review band: one agent would be overkill, skipped",
        "Review band: not one agent ran (docs only)",
        "Review band: docs only, zero reviewers. Rules files need at least one agent",
        # A count directly after "band" that is not a count of agents.
        "Review band: one-line docs change, skipped",
        "Review band: 1 file, docs only, not reviewed",
        # A later "band N" on the line, or in passing.
        "Review band: skipped. Rules files are band 1",
        "Review band: docs only (a rules file would be band one)",
        "No review ran. The brief asks for one agent on a rules file",
        "Reviewed by hand. Rules files are band 1, this is docs",
        "The review band 3 rule is explained in the README",
        "All three review agents ran",
        # The first count is more than 60 characters into the line.
        "Review band: a docs change to the long guide that explains the "
        "release steps, normally one agent, here zero agents",
    )

    STRICT = (
        ("Review band: 0 (one-line fix)", 0),
        ("Review band: 0 (three agents would be too many)", 0),
        ("Review band: no agents (docs only)", 0),
        ("Review-band: 0 (docs only)", 0),
        ("Review band: one agent (code-reviewer), no findings in three files", 1),
        ("Review band: three agents (x), no agent found a problem", 3),
        ("Review band: 3, all three review agents ran", 3),
        ("Review band: 1", 1),
        ("> Band: 3", 3),
        # Every documented part of the form.
        ("Review band = 3 (all of them)", 3),
        ("Review band: 3; all of them", 3),
        ("Review band: 1: code-reviewer", 1),
        ("Review band: 3 review agents (x)", 3),
        ("Review band: three review-agents.", 3),
        ("## Review band: 3", 3),
        ("- Review band: 3", 3),
        ("+ Review band: 3", 3),
        ("1. Review band: 3", 3),
        ("`Review band: 3`", 3),
        ("**Review band: three agents**", 3),
        ("Review band: **one agent** (code-reviewer)", 1),
        ("**Review band**: one agent (code-reviewer)", 1),
        ("**Review band:** one agent (code-reviewer)", 1),
        ("- [x] Review band: 3", 3),
        ("- [ ] Review band: one agent", 1),
        ("| Review band: 3 |", 3),
        # Every way to write a count.
        ("Review band: all three review agents (x)", 3),
        ("Review band: all three", 3),
        ("Review band: zero (docs only)", 0),
        ("Band: none", 0),
        ("Review band: single agent (code-reviewer)", 1),
        ("Review band: 2", 2),
        ("Review band: two agents (x, y)", 2),
        # Forms the loose reader of rule 1 does not know; the strict reader runs first.
        ("_Review band: one agent_", 1),
        ("1. Band: two agents", 2),
    )

    def test_the_strict_band_line_is_plain(self):
        for line, want in self.STRICT:
            for end in ("\n", "\r\n"):
                with self.subTest(line=line, end=end):
                    value, _, plain = pr_policy.read_band(line + end)
                    self.assertEqual((value, plain), (want, True))
                    c = self.floor("CLAUDE.md", body="Intro." + end + end + line + end + end + "More." + end)
                    self.assertEqual(c.outcome, "fail" if want == 0 else "pass")

    def test_an_unclear_band_line_fails_when_a_rules_file_changed(self):
        for line in self.UNCLEAR:
            with self.subTest(line=line):
                self.assertFalse(pr_policy.read_band(line + ".\n")[2])
                c = self.floor("hooks/guard.py", body=line + ".\n")
                self.assertEqual(c.outcome, "fail")
                self.assertIn("plainly", c.summary)

    def test_an_unclear_band_line_still_passes_without_rules_files(self):
        # Rule 1 took every one of these before; none may start failing on a docs PR.
        for line in self.UNCLEAR:
            with self.subTest(line=line):
                r = evaluate(pr(body=line + ".\n", files=[FileChange("README.md", 1, 1)]),
                             Config())
                self.assertTrue(r.passed)
                self.assertEqual(outcome(r, "band"), "pass")
                self.assertEqual(outcome(r, "band-floor"), "pass")

    def test_two_strict_band_lines_that_disagree_are_not_plain(self):
        body = "Review band: 3\n\nReview band: 0, no review agents (docs only).\n"
        self.assertFalse(pr_policy.read_band(body)[2])
        self.assertEqual(self.floor("CLAUDE.md", body=body).outcome, "fail")
        agree = "Review band: 3\n\nReview band: three agents (all of them).\n"
        self.assertEqual(pr_policy.read_band(agree)[::2], (3, True))

    def test_every_line_that_starts_with_the_label_must_be_strict_and_agree(self):
        sample = "Review band: one agent (code-reviewer)\n"
        for name, body, plain in (
                # A loose real line is not rescued by a strict sample, fenced or not.
                ("loose then fenced sample", "Review band: skipped.\n\n```\n" + sample + "```\n", False),
                ("loose then list fence", "Review band: skipped.\n\n- ```\n  " + sample + "  ```\n", False),
                ("loose then indented sample", "Review band: skipped.\n\n    " + sample, False),
                ("loose then quoted sample", "Review band: skipped.\n\n> " + sample, False),
                # A loose line after the strict one is not ignored either.
                ("strict then loose", "Review band: 3\n\nReview band: skipped\n", False),
                ("strict then not run", "Review band: 3\n\nBand: not run\n", False),
                # A sample that says another count makes it unclear, in a fence too.
                ("sample disagrees", "Review band: 3\n\n```\nReview band: 0 (docs only)\n```\n", False),
                # A sample that agrees changes nothing.
                ("sample agrees", "Review band: 3\n\n```\nReview band: three agents\n```\n", True),
                # A line that starts with the label and has no colon counts too.
                ("zero with no colon", "Review band 0 (docs only).\n\n" + sample, False),
                ("bold zero", "**Band 0**, docs only\n\nReview band: 3\n", False),
                ("words before the colon", "Review band (final): 0\n\nReview band: 3\n", False),
                ("a sentence that starts with the label",
                 "Review band: 3\n\nBand 1 would have been enough.\n", False),
                # A hyphen and a count is the label too.
                ("hyphen zero", "Review band-0 (docs)\n\nReview band: 3\n", False),
                ("short hyphen zero", "Band-0 docs\n\nReview band: 1\n", False),
                # So is a checkbox item and a table row.
                ("checkbox zero", "- [x] Review band: 0\n\nReview band: 3\n", False),
                ("table zero", "| Review band: 0 |\n\nReview band: 3\n", False),
                ("table cells", "| Review band | 0 |\n\nReview band: 3\n", False),
                # Other words that only start the same way do not.
                ("the rule's own name", "Review band: 3\n\nBand-floor is the new rule.\n"
                 "Bands are explained in the README.\n", True),
                # Text that only mentions the label inside a line is no band line.
                ("mention in a sentence", "Review band: 3\n\nThe line `Review band: 0` is refused.\n", True)):
            with self.subTest(name=name):
                self.assertEqual(pr_policy.read_band(body)[2], plain)
                self.assertEqual(self.floor("CLAUDE.md", body=body).outcome,
                                 "pass" if plain else "fail")

    def test_an_unclear_band_failure_says_every_band_line_counts(self):
        c = self.floor("CLAUDE.md", body="Review band: 3\n\n```\nReview band: 0 (docs only)\n```\n")
        self.assertEqual(c.outcome, "fail")
        self.assertTrue(any("in a quote or a code block too" in d for d in c.details))

    def test_an_unclear_band_failure_names_the_line_at_fault_and_the_form(self):
        form = "Use one line such as `Review band: one agent (code-reviewer), <why>`."
        for body, want in (
                ("Review band: 3\n\n```\nReview band: 0 (docs only)\n```\n",
                 "the band lines state different counts (0 and 3)"),
                ("Review band: one agent (code-reviewer)\n\nBand of colors changed on the wall.\n",
                 'is not in the strict form: "Band of colors changed on the wall."'),
                ("Review band: one agent - code-reviewer\n",
                 'is not in the strict form: "Review band: one agent - code-reviewer"'),
                ("All three review agents ran.\n",
                 "no line starts with `Review band:` or `Band:` and then a count")):
            with self.subTest(body=body):
                c = self.floor("CLAUDE.md", body=body)
                self.assertEqual(c.outcome, "fail")
                self.assertIn(want, c.summary)
                self.assertIn(form, c.summary)

    def test_a_bare_band_heading_states_nothing(self):
        for body, plain, floor in (
                ("## Review band\n\nReview band: 3\n", True, "pass"),
                ("**Review band:**\n\nReview band: one agent (code-reviewer)\n", True, "pass"),
                ("## Review band\n\nAll three review agents ran.\n", False, "fail"),
                # No band at all: rule 1 fails the PR, and there is nothing to hold.
                ("## Review band\n\nBand: skipped\n", False, "skip")):
            for end in ("\n", "\r\n"):
                with self.subTest(body=body, end=end):
                    text = body.replace("\n", end)
                    self.assertEqual(pr_policy.read_band(text)[2], plain)
                    r = evaluate(pr(body=text, files=[FileChange("CLAUDE.md", 1, 1)]), Config())
                    self.assertEqual(outcome(r, "band-floor"), floor)
                    self.assertEqual(r.passed, floor == "pass")

    def test_a_long_run_of_marks_is_read_in_one_pass(self):
        import time
        for mark in (" ", "*", "`", "- ", "1. ", "> "):
            body = "Review band: 3\n" + mark * 60000 + "x\n"
            started = time.monotonic()
            self.assertEqual(pr_policy.read_band(body)[::2], (3, True))
            self.assertLess(time.monotonic() - started, 2.0, repr(mark))

    def test_rule_one_accepts_every_strict_line(self):
        # The loose reader misses a few strict shapes; the strict reader runs first.
        for line, want in self.STRICT:
            with self.subTest(line=line):
                r = evaluate(pr(body=line + "\n", files=[FileChange("README.md", 1, 1)]), Config())
                self.assertEqual(outcome(r, "band"), "pass")
                self.assertTrue(r.passed)

    def test_an_earlier_mention_does_not_hide_the_real_band_line(self):
        body = ("The review band 3 rule is explained in the README.\n\n"
                "Review band: 0, no review agents (docs only).\n")
        self.assertEqual(pr_policy.read_band(body)[::2], (0, True))
        c = self.floor("CLAUDE.md", body=body)
        self.assertEqual(c.outcome, "fail")
        self.assertIn("Band zero", c.summary)

    def test_an_unclear_band_line_fails_on_a_partial_file_list(self):
        p = pr(body="Review band: skipped (one-line docs change).\n",
               files=[FileChange("README.md", 1, 1)], labels=["size-override"])
        p.files_complete = False
        r = evaluate(p, Config())
        self.assertEqual(outcome(r, "band-floor"), "fail")
        self.assertIn("only part of the changed files", check(r, "band-floor").summary)
        self.assertFalse(r.passed)

    def test_a_band_zero_pass_lists_the_rules_paths_it_checked(self):
        cfg = Config(rules=pr_policy.GlobSet(pr_policy.DEFAULT_RULES_GLOBS + ["deploy"]))
        c = self.floor("deploy/notes.md", cfg=cfg)
        self.assertEqual(c.outcome, "pass")
        self.assertTrue(any("`deploy`" in d and "`CLAUDE.md`" in d for d in c.details))

    def test_the_lines_the_pr_tool_writes_are_plain(self):
        for line, want in (
                ("Review band: 0, no review agents (docs only).", 0),
                ("Review band: one agent (code-reviewer) (ordinary code).", 1),
                ("Review band: three agents (code-reviewer, silent-failure-hunter, "
                 "pr-test-analyzer) (a CI gate).", 3)):
            with self.subTest(line=line):
                self.assertEqual(pr_policy.read_band(line + "\n")[::2], (want, True))

    def test_band_zero_with_a_partial_file_list_fails(self):
        p = pr(body=BAND0, files=[FileChange("README.md", 1, 1)])
        p.files_complete = False
        c = check(evaluate(p, Config()), "band-floor")
        self.assertEqual(c.outcome, "fail")
        self.assertIn("only part of the changed files", c.summary)

    def test_a_partial_file_list_above_band_zero_passes_the_floor(self):
        p = pr(body=BAND1, files=[FileChange("README.md", 1, 1)])
        p.files_complete = False
        c = check(evaluate(p, Config()), "band-floor")
        self.assertEqual(c.outcome, "pass")
        # Whether a rules file changed is unknown here, so it must not say none did.
        self.assertNotIn("No rules file changed", c.summary)
        self.assertIn("only part of the changed files", c.summary)

    def test_bots_are_not_held_to_it(self):
        r = evaluate(pr(body="", files=[FileChange(".github/dependabot.yml", 1, 1)],
                        author="dependabot[bot]", bot=True), Config())
        self.assertTrue(r.passed)
        self.assertEqual([c.rule for c in r.checks], ["author"])


class GitattributesTests(unittest.TestCase):
    def test_generated_and_vendored(self):
        text = ("# comment\n*.png binary\nsrc/gen/** linguist-generated\n"
                "board/*.html linguist-vendored=true\nkeep.ts linguist-generated=false\n"
                "api.ts -diff linguist-generated=true\n")
        self.assertEqual(gitattributes_globs(text), ["src/gen/**", "board/*.html", "api.ts"])

    def test_empty(self):
        self.assertEqual(gitattributes_globs(""), [])


class SummaryTests(unittest.TestCase):
    def test_summary_explains_every_rule(self):
        r = evaluate(pr(title="Fix regression", body="nothing"), Config())
        text = pr_policy.render_summary(pr(), r)
        self.assertIn("pr-policy FAILED for #7", text)
        for rule in ("band", "regression-test", "size", "band-floor"):
            self.assertIn(f"| {rule} |", text)

    def test_pipes_escaped(self):
        r = evaluate(pr(body="Review band | one agent"), Config())
        self.assertIn("\\|", pr_policy.render_summary(pr(), r))


def gh_routes(body=BAND1, files=None, login="drench44", user_type="User", changed_files=None,
              labels=None, gitattributes=None):
    files = files if files is not None else [{"filename": "a.py", "additions": 4,
                                              "deletions": 2}]
    pull = {"number": 7, "title": "Add a thing", "body": body,
            "user": {"login": login, "type": user_type},
            "labels": [{"name": n} for n in labels or []],
            "base": {"sha": "b" * 40}}
    # GitHub always sends the count; "missing" is how a test leaves it out.
    if changed_files != "missing":
        pull["changed_files"] = len(files) if changed_files is None else changed_files
    routes = {"GET /repos/drench44/demo/pulls/7": pull,
              "GET /repos/drench44/demo/pulls/7/files": files}
    if gitattributes is not None:
        routes["GET /repos/drench44/demo/contents/.gitattributes"] = {
            "encoding": "base64", "content": base64.b64encode(gitattributes.encode()).decode()}
    return routes


class MainTests(unittest.TestCase):
    def run_main(self, routes, event=None, inputs=None):
        event = event if event is not None else {"pull_request": {"number": 7, "body": "stale"}}
        fake = FakeGitHub(routes)
        with ActionsEnv(event, inputs) as env, \
                mock.patch.object(gh, "GitHub", return_value=fake), \
                mock.patch("builtins.print"):
            code = pr_policy.main()
            return code, env.summary(), env.outputs()

    def test_passes_end_to_end(self):
        code, summary, out = self.run_main(gh_routes())
        self.assertEqual(code, 0)
        self.assertIn("pr-policy passed", summary)
        self.assertIn("result=pass", out)

    def test_reads_body_fresh_not_from_event(self):
        # The event body says "stale"; the API body has the band, so it passes.
        code, _, _ = self.run_main(gh_routes(body=BAND1))
        self.assertEqual(code, 0)

    def test_fails_end_to_end(self):
        code, summary, out = self.run_main(gh_routes(body="no band here"))
        self.assertEqual(code, 1)
        self.assertIn("FAILED", summary)
        self.assertIn("result=fail", out)

    def test_bot_user_type(self):
        code, summary, _ = self.run_main(gh_routes(body="", login="renovate", user_type="Bot"))
        self.assertEqual(code, 0)
        self.assertIn("bot", summary)

    def test_not_a_pull_request_event(self):
        code, _, _ = self.run_main(gh_routes(), event={"ref": "refs/heads/main"})
        self.assertEqual(code, 1)

    def test_api_error_fails_closed(self):
        routes = gh_routes()
        routes["GET /repos/drench44/demo/pulls/7/files"] = gh.GitHubError("boom", 500)
        code, summary, _ = self.run_main(routes)
        self.assertEqual(code, 1)
        self.assertIn("could not run", summary)

    def test_gitattributes_server_error_fails_closed(self):
        routes = gh_routes()
        routes["GET /repos/drench44/demo/contents/.gitattributes"] = gh.GitHubError("x", 502)
        code, _, _ = self.run_main(routes)
        self.assertEqual(code, 1)

    def test_bad_input_fails_closed(self):
        code, summary, _ = self.run_main(gh_routes(), inputs={"size-warn": "lots"})
        self.assertEqual(code, 1)
        self.assertIn("size-warn", summary)

    def test_inputs_reach_config(self):
        code, _, _ = self.run_main(gh_routes(), inputs={"size-warn": "1", "size-fail": "3"})
        self.assertEqual(code, 1)  # 6 changed lines > 3

    def test_label_from_api_overrides_size(self):
        code, _, _ = self.run_main(gh_routes(labels=["big-ok"]),
                                   inputs={"size-fail": "3", "size-override-label": "big-ok"})
        self.assertEqual(code, 0)

    def test_gitattributes_generated_not_counted(self):
        files = [{"filename": "src/gen/api.ts", "additions": 5000, "deletions": 0}]
        code, _, _ = self.run_main(gh_routes(files=files))
        self.assertEqual(code, 1)
        code, summary, _ = self.run_main(gh_routes(files=files,
                                                   gitattributes="src/gen/** linguist-generated\n"))
        self.assertEqual(code, 0, summary)

    def test_extra_ignore_glob_input(self):
        files = [{"filename": "board/index.html", "additions": 5000, "deletions": 0}]
        code, _, _ = self.run_main(gh_routes(files=files),
                                   inputs={"size-ignore-globs-extra": "board/**"})
        self.assertEqual(code, 0)

    def test_band_zero_on_a_rules_file_fails_end_to_end(self):
        files = [{"filename": "CLAUDE.md", "additions": 1, "deletions": 1}]
        code, summary, out = self.run_main(gh_routes(body=BAND0, files=files))
        self.assertEqual(code, 1)
        self.assertIn("| band-floor | FAIL |", summary)
        self.assertIn("result=fail", out)

    def test_rules_globs_extra_input_adds_a_path(self):
        files = [{"filename": "deploy/notes.md", "additions": 1, "deletions": 1}]
        code, _, _ = self.run_main(gh_routes(body=BAND0, files=files))
        self.assertEqual(code, 0)
        code, summary, _ = self.run_main(gh_routes(body=BAND0, files=files),
                                         inputs={"rules-globs-extra": "deploy/**\nrunbook.md"})
        self.assertEqual(code, 1)
        self.assertIn("deploy/notes.md", summary)

    def test_a_rules_glob_that_could_match_nothing_stops_the_check(self):
        files = [{"filename": "deploy/notes.md", "additions": 1, "deletions": 1}]
        for bad in ("./deploy/**", "!deploy/**", "deploy/** # the deploy script",
                    '"deploy/**"', "'deploy/**'", "`deploy/**`", "../deploy/**",
                    "deploy//**", "//deploy/**", "deploy/./**",
                    "deploy\\**", "deploy/**#c", "deploy/**;x", "docs/my runbook.md",
                    "deploy/{a,b", "deploy/[]x", "deploy/[ab/**", "deploy/[ab", "[deploy/**",
                    "deploy/a]b", "deploy/}a{/**", "src/app/[slug]/**", "deploy/[ab]/**",
                    "{}", "{,}"):
            with self.subTest(bad=bad):
                code, summary, _ = self.run_main(gh_routes(body=BAND0, files=files),
                                                 inputs={"rules-globs-extra": bad})
                self.assertEqual(code, 1)
                self.assertIn("could not run", summary)
                self.assertIn("rules-globs-extra", summary)

    def test_a_leading_slash_a_trailing_slash_braces_and_a_wildcard_are_fine_extra_paths(self):
        for good, path in (("/deploy/**", "deploy/notes.md"), ("deploy/", "deploy/notes.md"),
                           ("/deploy/", "deploy/notes.md"),
                           ("deploy/{notes,other}.md", "deploy/notes.md"),
                           ("src/app/?slug?/**", "src/app/[slug]/page.tsx")):
            with self.subTest(good=good):
                files = [{"filename": path, "additions": 1, "deletions": 1}]
                code, summary, _ = self.run_main(gh_routes(body=BAND0, files=files),
                                                 inputs={"rules-globs-extra": good})
                self.assertEqual(code, 1)
                self.assertIn("Band zero, but the PR changes 1 rules file(s)", summary)

    def test_a_comment_line_in_the_rules_globs_is_fine(self):
        files = [{"filename": "deploy/notes.md", "additions": 1, "deletions": 1}]
        code, summary, _ = self.run_main(
            gh_routes(body=BAND0, files=files),
            inputs={"rules-globs-extra": "# the deploy script\ndeploy/**"})
        self.assertEqual(code, 1)
        self.assertIn("| band-floor | FAIL |", summary)

    def test_no_input_takes_a_default_rules_path_away(self):
        files = [{"filename": "CLAUDE.md", "additions": 1, "deletions": 1}]
        code, _, _ = self.run_main(gh_routes(body=BAND0, files=files),
                                   inputs={"rules-globs": "nothing/**",
                                           "rules-globs-extra": "other/**"})
        self.assertEqual(code, 1)

    def test_owners_input(self):
        code, _, _ = self.run_main(gh_routes(body="", login="somecontrib"),
                                   inputs={"owners": "drench44, somecontrib"})
        self.assertEqual(code, 1)

    def test_truncated_file_list_fails_size_unless_overridden(self):
        with mock.patch.object(gh, "annotate") as annotate:
            code, summary, _ = self.run_main(gh_routes(changed_files=5000))
        self.assertTrue(any("5000" in str(c) for c in annotate.call_args_list))
        self.assertEqual(code, 1)
        self.assertIn("only part of the changed files", summary)
        code, summary, _ = self.run_main(gh_routes(changed_files=5000, labels=["size-override"]))
        self.assertEqual(code, 0)
        self.assertIn("At least 6 changed lines, allowed by the `size-override` label", summary)
        self.assertNotIn("over the 2500 limit", summary)

    def test_a_rename_out_of_a_rules_path_is_read_from_github(self):
        # The old path comes from GitHub's previous_filename; without it a rules file
        # moved into docs/ would pass band zero as "no rules file changed".
        files = [{"filename": "docs/old-guard.py", "previous_filename": "hooks/guard.py",
                  "status": "renamed", "additions": 0, "deletions": 0}]
        code, summary, _ = self.run_main(gh_routes(body=BAND0, files=files))
        self.assertEqual(code, 1)
        self.assertIn("hooks/guard.py -> docs/old-guard.py", summary)
        files[0].pop("previous_filename")
        code, summary, _ = self.run_main(gh_routes(body=BAND0, files=files))
        self.assertEqual(code, 0)

    def test_a_file_list_one_short_of_the_count_is_partial(self):
        files = [{"filename": "a.py", "additions": 4, "deletions": 2},
                 {"filename": "b.py", "additions": 1, "deletions": 0}]
        code, summary, _ = self.run_main(gh_routes(files=files, changed_files=3))
        self.assertEqual(code, 1)
        self.assertIn("only part of the changed files", summary)
        code, summary, _ = self.run_main(gh_routes(files=files, changed_files=2))
        self.assertEqual(code, 0)
        self.assertNotIn("only part of the changed files", summary)

    def test_a_pull_with_no_file_count_is_not_a_complete_list(self):
        # GitHub always sends changed_files. Without it nothing says the list is whole,
        # so the size rule and band-floor treat it as partial instead of trusting it.
        for count in ("missing", "12", True):
            with self.subTest(count=count):
                with mock.patch.object(gh, "annotate") as annotate:
                    code, summary, _ = self.run_main(gh_routes(changed_files=count))
                self.assertTrue(any("unknown number" in str(c) for c in annotate.call_args_list))
                self.assertEqual(code, 1)
                self.assertIn("only part of the changed files", summary)
        code, summary, _ = self.run_main(gh_routes(body=BAND0, changed_files="missing",
                                                   labels=["size-override"]))
        self.assertEqual(code, 1)
        self.assertIn("whether a rules file changed is unknown", summary)

    def test_gitattributes_read_from_the_base_commit(self):
        fake = FakeGitHub(gh_routes(gitattributes=""))
        with ActionsEnv({"pull_request": {"number": 7}}) as env, \
                mock.patch.object(gh, "GitHub", return_value=fake), mock.patch("builtins.print"):
            pr_policy.main()
        call = [c for c in fake.calls if c[1].endswith("/contents/.gitattributes")][0]
        self.assertEqual(call[2], {"ref": "b" * 40})


if __name__ == "__main__":
    unittest.main()
