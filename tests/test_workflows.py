"""Static checks on this repo's workflow files (stdlib only, no YAML parser)."""

import glob
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKFLOWS = sorted(glob.glob(os.path.join(ROOT, ".github", "workflows", "*.yml")))
EXAMPLES = sorted(glob.glob(os.path.join(ROOT, "examples", "*.yml")))
USES = re.compile(r"^\s*(?:-\s+)?uses:\s*(\S+)(.*)$")


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def uses_lines(path):
    for n, line in enumerate(read(path).splitlines(), 1):
        m = USES.match(line)
        if m:
            yield n, m.group(1), m.group(2).strip()


def permissions(text):
    """The top-level permissions block as {scope: level}."""
    m = re.search(r"^permissions:\n((?:  \S.*\n)+)", text, re.M)
    out = {}
    for line in (m.group(1) if m else "").splitlines():
        k, _, v = line.strip().partition(":")
        out[k.strip()] = v.split("#")[0].strip()
    return out


class PinTests(unittest.TestCase):
    def test_every_third_party_action_is_pinned_by_sha_with_a_version_comment(self):
        self.assertTrue(WORKFLOWS)
        for path in WORKFLOWS:
            for n, ref, rest in uses_lines(path):
                where = f"{os.path.basename(path)}:{n}"
                if ref.startswith("./"):
                    continue   # this repo's own reusable workflows
                with self.subTest(where=where, ref=ref):
                    if ref.startswith("docker://"):
                        self.assertRegex(ref, r"@sha256:[0-9a-f]{64}$")
                    else:
                        self.assertRegex(ref, r"@[0-9a-f]{40}$")
                    self.assertRegex(rest, r"^# v?\d+(\.\d+)*$",
                                     "needs a trailing comment naming the version")

    def test_examples_pin_ci_policy_by_sha_placeholder(self):
        for path in EXAMPLES:
            for n, ref, _ in uses_lines(path):
                with self.subTest(path=os.path.basename(path)):
                    self.assertNotRegex(ref, r"@(main|master)$")


# Every workflow here that other repos call.
REUSABLE = tuple(os.path.basename(p) for p in WORKFLOWS if re.search(r"(?m)^  workflow_call:", read(p)))


def pick_step(text):
    """The run block of the "Pick the ci-policy commit" step, dedented."""
    start = text.index("      - name: Pick the ci-policy commit\n")
    block = text[start:text.index("      - name: Check out ci-policy\n", start)]
    lines = block[block.index("        run: |\n") + len("        run: |\n"):].splitlines()
    return "\n".join(line[10:] for line in lines) + "\n"


class OwnCommitTests(unittest.TestCase):
    """A reusable workflow runs the policy code of the commit it was called at."""

    def test_the_reusable_workflows_are_found(self):
        self.assertEqual(set(REUSABLE), {"pr-policy.yml", "main-watch.yml", "delivery-numbers.yml"})

    def test_the_pick_step_cannot_be_skipped_or_fail_quietly(self):
        # An `if:`, a continue-on-error or another id would leave the checkout an empty
        # ref, which checks out a branch. The step is exactly these lines, then its script.
        for name in REUSABLE:
            text = read(os.path.join(ROOT, ".github", "workflows", name))
            start = text.index("      - name: Pick the ci-policy commit\n")
            head = text[start:text.index("        run: |\n", start)]
            end = text.index("      - name: Check out ci-policy\n", start)
            with self.subTest(workflow=name):
                self.assertEqual(head, "      - name: Pick the ci-policy commit\n"
                                       "        id: policy\n"
                                       "        env:\n"
                                       "          GIVEN: ${{ inputs.ci-policy-ref }}\n"
                                       "          OWN: ${{ job.workflow_sha }}\n")
                # Nothing but the script between `run: |` and the next step.
                body = text[start + len(head) + len("        run: |\n"):end]
                self.assertTrue(all(line.startswith("          ") for line in body.splitlines()), body)
                self.assertNotIn("continue-on-error", text)

    def test_the_code_comes_from_the_workflows_own_commit(self):
        for name in REUSABLE:
            text = read(os.path.join(ROOT, ".github", "workflows", name))
            with self.subTest(workflow=name):
                # No default ref: an input left out means "the commit in uses:".
                self.assertRegex(text, r'(?m)^      ci-policy-ref:\n(?:        .*\n)+?        default: ""\n')
                self.assertNotRegex(text, r"(?m)^\s+default: (main|master)\s*$")
                self.assertIn("GIVEN: ${{ inputs.ci-policy-ref }}\n", text)
                self.assertIn("OWN: ${{ job.workflow_sha }}\n", text)
                # The checkout takes the picked commit and nothing else.
                refs = re.findall(r"(?m)^          ref: (.*)$", text)
                self.assertEqual(refs, ["${{ steps.policy.outputs.ref }}"])
                self.assertEqual(text.count("repository: drench44/ci-shared\n"), 1)
                self.assertLess(text.index("- name: Pick the ci-policy commit"),
                                text.index("- name: Check out ci-policy"))

    def run_pick(self, script, given, own):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "out")
            open(out, "w").close()
            env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "GIVEN": given, "OWN": own,
                   "GITHUB_OUTPUT": out}
            done = subprocess.run(["bash", "-e", "-c", script], env=env, capture_output=True, text=True)
            return done.returncode, done.stdout, read(out)

    def test_the_pick_step_as_bash(self):
        own, given = "a" * 40, "b" * 40
        for name in REUSABLE:
            script = pick_step(read(os.path.join(ROOT, ".github", "workflows", name)))
            with self.subTest(workflow=name):
                self.assertEqual(self.run_pick(script, "", own), (0, "", f"ref={own}\n"))
                # An override wins: this repo's own main watch runs the code from before a push.
                code, said, written = self.run_pick(script, given, own)
                self.assertEqual((code, written), (0, f"ref={given}\n"))
                # ... and the run says so, since the file and the code then differ.
                self.assertEqual(said, f"::notice::ci-policy-ref ({given}) is used in place of "
                                       f"this workflow's own commit ({own})\n")
                self.assertEqual(self.run_pick(script, given, ""), (0, "", f"ref={given}\n"))
                self.assertEqual(self.run_pick(script, own, own), (0, "", f"ref={own}\n"))
                # Spaces are not a commit: an override of only spaces is no override.
                self.assertEqual(self.run_pick(script, "  ", own), (0, "", f"ref={own}\n"))
                self.assertEqual(self.run_pick(script, " ", " ")[::2], (1, ""))
                # Neither known: stop, and write no ref (an empty ref would check out a branch).
                code, said, written = self.run_pick(script, "", "")
                self.assertEqual((code, written), (1, ""))
                self.assertIn("::error::no ci-policy commit to run", said)

    def test_the_three_workflows_share_one_pick_step(self):
        steps = {pick_step(read(os.path.join(ROOT, ".github", "workflows", n))) for n in REUSABLE}
        self.assertEqual(len(steps), 1)

    def test_examples_pin_in_one_place(self):
        for path in EXAMPLES:
            with self.subTest(path=os.path.basename(path)):
                self.assertNotIn("ci-policy-ref", read(path))

    def test_own_pr_policy_runs_as_a_caller_would(self):
        text = read(os.path.join(ROOT, ".github", "workflows", "policy.yml"))
        job = text[text.index("\n  pr-policy:"):text.index("\n  pin:")]
        self.assertIn("uses: ./.github/workflows/pr-policy.yml", job)
        self.assertNotIn("ci-policy-ref", job)

    def test_the_linter_is_told_to_skip_one_message_only(self):
        # actionlint does not know job.workflow_sha yet. Nothing else may be switched off.
        text = read(os.path.join(ROOT, ".github", "actionlint.yaml"))
        rules = [line.strip() for line in text.splitlines() if line.strip() and not line.startswith("#")]
        self.assertEqual(rules, ["paths:", ".github/workflows/*.yml:", "ignore:",
                                 "- 'property \"workflow_sha\" is not defined in object type'"])

    def test_the_dependabot_example_groups_the_ci_policy_pins_weekly(self):
        text = read(os.path.join(ROOT, "examples", "dependabot.yml"))
        self.assertIn("package-ecosystem: github-actions\n", text)
        self.assertIn("      interval: weekly\n", text)
        self.assertRegex(text, r'groups:\n      ci-policy:\n        patterns:\n          - "drench44/ci-shared\*"\n')


class PrPolicyWiringTests(unittest.TestCase):
    def setUp(self):
        self.text = read(os.path.join(ROOT, ".github", "workflows", "pr-policy.yml"))

    def test_every_input_reaches_the_script(self):
        # An input the job never hands to the script changes nothing, silently.
        inputs = re.findall(r"^      ([a-z-]+):\n", self.text, re.M)
        self.assertIn("rules-globs-extra", inputs)
        for name in inputs:
            if name in ("runs-on", "ci-policy-ref"):
                continue
            env = "INPUT_" + name.upper().replace("-", "_")
            with self.subTest(input=name):
                self.assertIn(f"{env}: ${{{{ inputs.{name} }}}}", self.text)

    def test_this_repos_own_caller_names_its_rules_paths(self):
        own = read(os.path.join(ROOT, ".github", "workflows", "policy.yml"))
        block = re.search(r"rules-globs-extra: \|\n((?:        \S.*\n)+)", own)
        self.assertIsNotNone(block, "policy.yml passes no rules-globs-extra")
        paths = block.group(1).split()
        for needed in ("lib/**", "policy/**", "git-hooks/**", "install/**", "deploy/**"):
            self.assertIn(needed, paths)


class MainWatchWiringTests(unittest.TestCase):
    def setUp(self):
        self.text = read(os.path.join(ROOT, ".github", "workflows", "main-watch.yml"))

    def test_every_input_reaches_the_script(self):
        inputs = re.findall(r"^      ([a-z-]+):\n", self.text, re.M)
        self.assertIn("required-checks", inputs)
        for name in inputs:
            if name in ("runs-on", "ci-policy-ref"):
                continue
            env = "INPUT_" + name.upper().replace("-", "_")
            with self.subTest(input=name):
                self.assertIn(f"{env}: ${{{{ inputs.{name} }}}}", self.text)

    def test_callers_grant_what_the_reusable_workflow_asks_for(self):
        # A called workflow asking for more than its caller grants fails to start.
        wanted = permissions(self.text)
        self.assertEqual(wanted.get("statuses"), "write")
        self.assertEqual(wanted.get("actions"), "read")
        for caller in [os.path.join(ROOT, "examples", "main-watch.yml"),
                       os.path.join(ROOT, ".github", "workflows", "policy.yml")]:
            granted = permissions(read(caller))
            for scope, level in wanted.items():
                with self.subTest(caller=os.path.basename(caller), scope=scope):
                    self.assertIn(granted.get(scope), (level, "write"))

    def test_no_caller_allow_rules_input(self):
        # Rules a watched repo passed in would let a push allow itself.
        self.assertNotRegex(self.text, r"(?m)^      allow-rules:")
        self.assertNotIn("INPUT_ALLOW_RULES", self.text)
        for path in EXAMPLES + WORKFLOWS:
            with self.subTest(path=os.path.basename(path)):
                self.assertNotIn("allow-rules:", read(path))

    def test_own_main_watch_runs_the_code_from_before_the_push(self):
        text = read(os.path.join(ROOT, ".github", "workflows", "policy.yml"))
        job = text[text.index("\n  main-watch:"):]
        self.assertIn("ci-policy-ref: ${{ needs.pin.outputs.ref }}", job)
        self.assertIn("needs: pin", job)
        self.assertNotIn("github.sha }}\n", job)
        pin = text[text.index("\n  pin:"):text.index("\n  main-watch:")]
        self.assertIn("BEFORE: ${{ github.event.before }}", pin)
        self.assertIn(".parents[0].sha", pin)

    def run_pin(self, event, before, parents_json, gh_fails=False):
        """Run the pin step's script under bash with a fake gh on PATH."""
        text = read(os.path.join(ROOT, ".github", "workflows", "policy.yml"))
        pin = text[text.index("\n  pin:"):text.index("\n  main-watch:")]
        body = pin[pin.index("        run: |\n") + len("        run: |\n"):]
        script = "\n".join(l[10:] for l in body.splitlines())
        with tempfile.TemporaryDirectory() as tmp:
            gh = os.path.join(tmp, "gh")
            with open(gh, "w") as f:
                if gh_fails:
                    f.write("#!/bin/sh\necho 'HTTP 502' >&2\nexit 1\n")
                else:
                    # Applies the step's own --jq to the canned commit with jq.
                    f.write("#!/bin/sh\nwhile [ $# -gt 0 ]; do\n"
                            "  [ \"$1\" = --jq ] && { shift; q=\"$1\"; }; shift\ndone\n"
                            f"printf '%s' '{parents_json}' | jq -r \"$q\"\n")
            os.chmod(gh, 0o755)
            out = os.path.join(tmp, "out")
            open(out, "w").close()
            env = dict(os.environ, PATH=tmp + os.pathsep + os.environ["PATH"],
                       REPO="o/r", EVENT=event, BEFORE=before, SHA="c" * 40,
                       GITHUB_OUTPUT=out)
            p = subprocess.run(["bash", "-e", "-c", script], env=env,
                               capture_output=True, text=True)
            return p.returncode, read(out), p.stdout

    @unittest.skipUnless(shutil.which("jq") and shutil.which("bash"), "needs jq and bash")
    def test_pin_picks_the_right_ref(self):
        a, b, c = "a" * 40, "b" * 40, "c" * 40
        one_parent = json.dumps({"parents": [{"sha": b}]})
        root = json.dumps({"parents": []})
        with self.subTest("push uses the old tip"):
            self.assertEqual(self.run_pin("push", a, root)[:2], (0, f"ref={a}\n"))
        with self.subTest("schedule uses the first parent"):
            self.assertEqual(self.run_pin("schedule", "", one_parent)[:2], (0, f"ref={b}\n"))
        with self.subTest("schedule on a first commit uses that commit"):
            code, out, stdout = self.run_pin("schedule", "", root)
            self.assertEqual((code, out), (0, f"ref={c}\n"))
            self.assertIn("::notice::", stdout)
        with self.subTest("a new branch push falls back to the parent"):
            self.assertEqual(self.run_pin("push", "0" * 40, one_parent)[:2], (0, f"ref={b}\n"))
        with self.subTest("a failed lookup fails the job, never pins itself"):
            code, out, _ = self.run_pin("schedule", "", root, gh_fails=True)
            self.assertNotEqual(code, 0)
            self.assertEqual(out, "")

    def test_callers_schedule_the_recheck(self):
        for caller in [os.path.join(ROOT, "examples", "main-watch.yml"),
                       os.path.join(ROOT, ".github", "workflows", "policy.yml")]:
            with self.subTest(caller=os.path.basename(caller)):
                self.assertRegex(read(caller), r"schedule:\n\s+- cron: ")

    def test_example_callers_carry_their_concurrency_group(self):
        """A caller on a self-hosted runner with a few slots must not pile up
        repeat runs. pr-policy: one group per PR, the superseded run cancelled
        (only the newest run of a check counts). main-watch: re-checks share
        one group and never cancel a running one, while each push run has a
        group of its own, since a cancelled push run leaves its commits
        unjudged (the re-check reads only commits already marked pending)."""
        pr = read(os.path.join(ROOT, "examples", "pr-policy.yml"))
        self.assertRegex(pr, r"\nconcurrency:\n  group: pr-policy-\$\{\{ github\.event\.pull_request\.number \}\}\n"
                             r"  cancel-in-progress: true\n")
        mw = read(os.path.join(ROOT, "examples", "main-watch.yml"))
        self.assertRegex(mw, r"\nconcurrency:\n  group: main-watch-\$\{\{ github\.event_name == 'push' && github\.run_id \|\| 'recheck' \}\}\n"
                             r"  cancel-in-progress: false\n")


if __name__ == "__main__":
    unittest.main()
