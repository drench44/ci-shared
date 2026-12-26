"""pr-policy: the pull request rules every drench44 repo shares.

Four rules, kept light on purpose. None of them asks for new paperwork beyond
what the PR-creation hook already has Claude write.

1. band        The body must say which review band ran: zero, one, two, or
               three review agents. Free wording is fine ("Review band: one
               agent (code-reviewer)", "All three review agents ran",
               "Review-band: 0 (docs only)").
2. regression  A PR whose title or body says it fixes a regression must add or
               change a test file. Escape hatch for the rare real exception:
               a `Regression-test: <why none>` line or the `no-regression-test`
               label.
3. size        Changed lines, not counting lockfiles and generated files. Over
               800: warning. Over 2,500: fails, unless the `size-override` label
               is on the PR or the body has a `Size-override: <reason>` line.
4. band-floor  A PR that changes a rules file is never band zero. A rules file
               tells an agent or a machine what to do: agent instructions,
               skills, hooks, workflows, service and timer units, plus the
               paths a repo adds with `rules-globs-extra`. On such a PR the
               band must be on one strict line ("Review band: one agent
               (code-reviewer), why", "Band: 3"), and every line that
               starts that way must agree; free wording is not trusted
               for the number. There is no escape line: the fix is
               to run one reviewer and say so.

PRs by people other than the owners, and bot PRs, pass with a notice.

``evaluate`` is pure (no I/O) so the rules are unit tested directly; ``main``
does the GitHub plumbing.
"""

from __future__ import annotations

import base64
import os
import re
import sys
from dataclasses import dataclass, field
from typing import List, Optional, Sequence, Tuple

from ci_policy import gh
from ci_policy.globs import GlobSet, compile_glob, merge, split_list

DEFAULT_OWNERS = ["drench44"]

DEFAULT_TEST_GLOBS = [
    "test_*", "*_test.*", "*.test.*", "*.spec.*", "*_spec.*", "*-test.*",
    "conftest.py", "*.bats",
    "**/test/**", "**/tests/**", "**/__tests__/**", "**/spec/**", "**/e2e/**",
]

DEFAULT_SIZE_IGNORE_GLOBS = [
    # lockfiles
    "package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml", "yarn.lock",
    "bun.lockb", "bun.lock", "poetry.lock", "uv.lock", "Pipfile.lock", "Cargo.lock",
    "go.sum", "Gemfile.lock", "composer.lock", "flake.lock", "*.lock",
    # generated
    "**/generated/**", "*.generated.*", "*.gen.*", "*.min.js", "*.min.css",
    "*.map", "*_pb2.py", "*.pb.go", "dist/**", "build/**", "**/__snapshots__/**",
    "*.snap",
    # vendored and captured data
    "vendor/**", "**/vendor/**", "third_party/**", "**/third_party/**",
    "**/node_modules/**", "**/fixtures/**", "**/__fixtures__/**", "**/testdata/**",
]

# Files that tell an agent or a machine what to do. A change to one is a rules
# change, not a docs change, however small the diff. A repo adds its own paths
# with `rules-globs-extra`; there is no input that takes paths away.
DEFAULT_RULES_GLOBS = [
    "CLAUDE.md", "CLAUDE.local.md", "AGENTS.md", "**/.claude/**", ".claude", "skills/**",
    "hooks/**", ".githooks/**", ".githooks", ".github/**", ".github", "*.service", "*.timer",
    "**/*.service.d/**", "**/*.timer.d/**",
]

DEFAULT_SIZE_WARN = 800
DEFAULT_SIZE_FAIL = 2500
DEFAULT_SIZE_LABEL = "size-override"
DEFAULT_NO_TEST_LABEL = "no-regression-test"

_HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)

# --------------------------------------------------------------- band wording

_COUNT = r"(zero|none|no|0|one|single|1|two|2|three|all\s+three|3)"
_COUNT_VALUE = {"zero": 0, "none": 0, "no": 0, "0": 0, "one": 1, "single": 1, "1": 1,
                "two": 2, "2": 2, "three": 3, "3": 3}

# Ordered: the explicit "band" forms win over a bare "N agents" mention.
_BAND_PATTERNS = [
    # "Review-band: 1", "Review band: three agents", "review band is none"
    re.compile(r"\breview[\s-]*band\b[^\n]{0,60}?\b" + _COUNT + r"\b", re.I),
    # "Band: ONE agent", "**Band: three agents**" at the start of a line
    re.compile(r"^[\s>*_#`-]*band\b[^\n]{0,60}?\b" + _COUNT + r"\b", re.I | re.M),
    # "(band 1, CI change)", "band: 3"
    re.compile(r"\bband\s*[:=]?\s*[*_`]*\s*([0-3])\b", re.I),
    # "three-agent band", "All three review agents ran", "ZERO agents per the band".
    # Only counts on a line that also talks about review or the band, so "no
    # agents overlap" in a layout fix is not read as a band statement.
    re.compile(r"\b" + _COUNT + r"[\s-]+(?:review[\s-]+)?agents?\b", re.I),
]
_REVIEW_CONTEXT = re.compile(r"review", re.I)
_BAND_AFTER = re.compile(r"[\s*_`]*(?:(?:per|in|for)\s+(?:the|this)\s+)?band\b", re.I)


def strip_comments(text: str) -> str:
    """Drop HTML comments so PR template hints never count as answers."""
    return _HTML_COMMENT.sub("", text or "")


# A line that starts with the band label, "Review band" or "Band", after any
# quote, list, checkbox, table, heading or emphasis marks, with or without a
# colon after it. ("Bands", "bandwidth" and "band-floor" are other words;
# "band-0" is the label and a count.)
# The marks are read one at a time, each in one way only, so a long run of
# them costs one pass.
_BAND_LABEL = (r"^(?:[ \t>*_#`+|-]|\d{1,3}[.)][ \t]|\[[ xX]\])*"
               r"(?:review[ \t-]*)?band(?!\w|-(?!\d))")
_BAND_LINE = re.compile(_BAND_LABEL, re.I | re.M)
# The one form band-floor trusts: the label, a colon or an equals sign, the
# count, then nothing but an optional "agent(s)" or "review agent(s)" before a
# bracket, a comma, a full stop, a semicolon, a colon, a table bar or the end
# of the line.
_STRICT_BAND = re.compile(
    _BAND_LABEL + r"[*_`]*[ \t]*[:=][ \t*_`]*" + _COUNT +
    r"(?:[ \t-]+(?:review[ \t-]+)?agents?)?[*_`]*(?=[ \t\r]*(?:[(,.;:|]|$))",
    re.I | re.M)


def _count_value(word: str) -> int:
    word = re.sub(r"\s+", " ", word.lower())
    return 3 if word == "all three" else _COUNT_VALUE[word]


def _first_band(body: str) -> Tuple[Optional[int], str]:
    """The first band wording in the body, read loosely (rule 1's reader)."""
    for index, pattern in enumerate(_BAND_PATTERNS):
        for m in pattern.finditer(body):
            if index == len(_BAND_PATTERNS) - 1:
                start = body.rfind("\n", 0, m.start()) + 1
                end = body.find("\n", m.end())
                line = body[start:end if end != -1 else len(body)]
                after = body[m.end():m.end() + 20]
                if not (_REVIEW_CONTEXT.search(line) or _BAND_AFTER.match(after)):
                    continue
            return _count_value(m.group(1)), m.group(0).strip(" \t*_#>`-")
    return None, ""


def _band_lines(body: str):
    """(the line, its strict match or None) for each line that starts with the label.

    A line that holds the label and nothing else, such as a "## Review band"
    heading, states nothing and is left out.
    """
    found = []
    for m in _BAND_LINE.finditer(body):
        end = body.find("\n", m.start())
        end = len(body) if end == -1 else end
        if body[m.end():end].strip(" \t\r*_`#:="):
            found.append((body[m.start():end].strip(), _STRICT_BAND.match(body, m.start())))
    return found


def band_problem(body: str) -> str:
    """Why the band is not plain, naming the line or the counts at fault."""
    lines = _band_lines(body)
    loose = [line for line, strict in lines if not strict]
    if loose:
        return ("this line starts with the band label and is not in the strict form: "
                f"\"{loose[0][:100]}\"")
    counts = sorted({_count_value(strict.group(1)) for _, strict in lines})
    if len(counts) > 1:
        return "the band lines state different counts (" + " and ".join(map(str, counts)) + ")"
    return "no line starts with `Review band:` or `Band:` and then a count"


def read_band(body: str) -> Tuple[Optional[int], str, bool]:
    """Return (number of review agents, the matching text, is the count plain).

    Rule 1 takes free wording, and free wording cannot be trusted for a
    number: "Review band: docs only, one line, no agents" starts with "one",
    "Review band: skipped, one agent would be too many" has a count beside
    "agent" for a review that never ran, and a sentence about "the review
    band 3 rule" is not a band at all. So the count is plain only when:

    * the body has a line that starts with the band label ("Review band" or
      "Band", with or without a colon), and
    * every such line is in the one strict form (see _STRICT_BAND), such as
      "Review band: one agent (code-reviewer), why" or "Band: 3", and
    * they all give the same count.

    Every line that starts with the label and says something counts,
    wherever it is: in a quote, a list or a code block too. Markdown is not
    parsed, so a sample line or a sentence that starts that way and says
    something else makes the band unclear instead of being guessed at.

    Otherwise the first loose wording is returned as before, marked not
    plain: rule 1 still passes on it, and band-floor does not trust it.
    """
    lines = _band_lines(body)
    if lines and all(strict for _, strict in lines):
        stated = {_count_value(strict.group(1)) for _, strict in lines}
        if len(stated) == 1:
            return stated.pop(), lines[0][1].group(0).strip(" \t*_#>`+-"), True
    value, said = _first_band(body)
    if value is None:
        return None, "", False
    return value, said, False


# --------------------------------------------------------- regression wording

# Phrases that mention regressions without claiming to fix one.
_NOT_A_CLAIM = re.compile(
    r"\bno\s+regressions?\b|\bwithout\s+(?:any\s+)?regressions?\b|\bregression[\s-]+(?:risk|free)\b"
    r"|\bregression[\s-]+(?:suite|tests?|rig)\b",
    re.I)
_TITLE_CLAIM = re.compile(r"\bregress(?:ion|ions|ed|es)?\b", re.I)
_BODY_CLAIMS = [
    re.compile(r"\bfix(?:es|ed|ing)?\b[^\n.]{0,60}?\bregress(?:ion|ions|ed)\b", re.I),
    re.compile(r"\bregressions?\s+(?:fix|from|introduced|caused)\b", re.I),
    re.compile(r"\bregressed\b", re.I),
    re.compile(r"\b(?:introduced|caused|broken|broke)\s+(?:in|by)\s+#\d+", re.I),
]
_NO_TEST_LINE = re.compile(r"^[ \t>*_\-]*regression-test[ \t*_]*:[ \t*_]*(\S.*)$", re.I | re.M)
_OVERRIDE_LINE = re.compile(r"^[ \t>*_\-]*size-override[ \t*_]*:[ \t*_]*(\S.*)$", re.I | re.M)


def regression_claim(title: str, body: str) -> Optional[str]:
    """Return the wording that claims a regression fix, or None."""
    t = _NOT_A_CLAIM.sub(" ", title or "")
    m = _TITLE_CLAIM.search(t)
    if m:
        return m.group(0)
    b = _NOT_A_CLAIM.sub(" ", body or "")
    for pattern in _BODY_CLAIMS:
        m = pattern.search(b)
        if m:
            return m.group(0)
    return None


def _line_value(pattern: re.Pattern, body: str) -> Optional[str]:
    for value in pattern.findall(body):
        value = value.strip(" \t*_")
        if value:
            return value
    return None


# ---------------------------------------------------------------------- model

@dataclass
class FileChange:
    path: str
    additions: int = 0
    deletions: int = 0
    status: str = "modified"
    previous_path: Optional[str] = None

    @property
    def changes(self) -> int:
        return self.additions + self.deletions

    def paths(self) -> List[str]:
        return [p for p in (self.path, self.previous_path) if p]


@dataclass
class PullRequest:
    number: int
    title: str
    body: str
    author: str
    author_is_bot: bool
    files: List[FileChange] = field(default_factory=list)
    labels: List[str] = field(default_factory=list)
    files_complete: bool = True


@dataclass
class Config:
    owners: Sequence[str] = tuple(DEFAULT_OWNERS)
    tests: GlobSet = field(default_factory=lambda: GlobSet(DEFAULT_TEST_GLOBS))
    size_ignore: GlobSet = field(default_factory=lambda: GlobSet(DEFAULT_SIZE_IGNORE_GLOBS))
    size_warn: int = DEFAULT_SIZE_WARN
    size_fail: int = DEFAULT_SIZE_FAIL
    size_label: str = DEFAULT_SIZE_LABEL
    no_test_label: str = DEFAULT_NO_TEST_LABEL
    rules: GlobSet = field(default_factory=lambda: GlobSet(DEFAULT_RULES_GLOBS))


@dataclass
class Check:
    rule: str
    outcome: str  # pass, fail, warn, skip
    summary: str
    details: List[str] = field(default_factory=list)


@dataclass
class Result:
    checks: List[Check]

    @property
    def passed(self) -> bool:
        return all(c.outcome != "fail" for c in self.checks)


def _list(paths: Sequence[str], limit: int = 20) -> List[str]:
    shown = [f"`{p}`" for p in paths[:limit]]
    if len(paths) > limit:
        shown.append(f"... and {len(paths) - limit} more")
    return shown


def _has_label(pr: PullRequest, name: str) -> bool:
    return bool(name) and name.lower() in {label.lower() for label in pr.labels}


def evaluate(pr: PullRequest, cfg: Config) -> Result:
    checks: List[Check] = []
    owners = {o.lower() for o in cfg.owners}

    if pr.author_is_bot:
        return Result([Check("author", "skip",
                             f"@{pr.author} is a bot, so the policy does not apply.")])
    if pr.author.lower() not in owners:
        return Result([Check("author", "skip",
                             f"@{pr.author} is not an owner ({', '.join(sorted(cfg.owners))}), "
                             "so the policy does not apply.")])

    body = strip_comments(pr.body)
    title = pr.title or ""

    # 1. Review band.
    band, said, band_plain = read_band(body)
    if band is None:
        checks.append(Check("band", "fail", "The PR body does not say which review band ran.",
                            ["Add one line, for example `Review band: one agent "
                             "(code-reviewer), ordinary code change`. Zero agents is fine "
                             "for a docs-only change that touches no rules file; say "
                             "so."]))
    else:
        checks.append(Check("band", "pass", f"{band} review agent(s): \"{said}\"."))

    # 2. A regression fix needs a test.
    claim = regression_claim(title, body) or (
        "the `regression` label" if _has_label(pr, "regression") else None)
    if claim:
        tests = [f.path for f in pr.files
                 if f.status != "removed" and any(cfg.tests.matches(p) for p in f.paths())]
        reason = _line_value(_NO_TEST_LINE, body)
        if tests:
            checks.append(Check("regression-test", "pass",
                                f"Says \"{claim}\" and adds or changes {len(tests)} test "
                                "file(s).", _list(tests, 5)))
        elif reason or _has_label(pr, cfg.no_test_label):
            why = f"`Regression-test: {reason}`" if reason else f"the `{cfg.no_test_label}` label"
            checks.append(Check("regression-test", "warn",
                                f"Says \"{claim}\" with no test change, allowed by {why}."))
        else:
            checks.append(Check("regression-test", "fail",
                                f"Says \"{claim}\" but adds or changes no test file.",
                                ["A regression fix needs a test that fails without the fix. "
                                 "If a test truly cannot exist, add a line "
                                 "`Regression-test: <why>` to the body.",
                                 "Test files match: " + ", ".join(
                                     f"`{g}`" for g in cfg.tests.patterns) + "."]))
    else:
        checks.append(Check("regression-test", "skip",
                            "Does not claim a regression fix, so no test is required."))

    # 3. Size.
    counted = [f for f in pr.files if not any(cfg.size_ignore.matches(p) for p in f.paths())]
    ignored = [f for f in pr.files if f not in counted]
    size = sum(f.changes for f in counted)
    ignored_size = sum(f.changes for f in ignored)
    note = (f" ({ignored_size} more lines in {len(ignored)} lockfile, generated or vendored "
            "file(s) not counted)" if ignored else "")
    biggest = [f"`{f.path}` {f.changes}" for f in sorted(counted, key=lambda f: -f.changes)[:5]]
    if not pr.files_complete:
        note += ("; GitHub listed only part of the changed files, or sent no count to hold "
                 "the list against, so the real size may be larger")
    if size > cfg.size_fail or not pr.files_complete:
        reason = _line_value(_OVERRIDE_LINE, body)
        # A short list is over the limit only as far as anyone can tell.
        over = (f"{size} changed lines, over the {cfg.size_fail} limit" if size > cfg.size_fail
                else f"At least {size} changed lines")
        if _has_label(pr, cfg.size_label):
            checks.append(Check("size", "warn",
                                f"{over}, allowed by the `{cfg.size_label}` label{note}.",
                                biggest))
        elif reason:
            checks.append(Check("size", "warn",
                                f"{over}, allowed by `Size-override: {reason}`{note}.",
                                biggest))
        else:
            checks.append(Check("size", "fail",
                                (f"{size} changed lines is over the {cfg.size_fail} limit{note}."
                                 if pr.files_complete else
                                 f"at least {size} changed lines{note}."),
                                [f"Split the PR, or add the `{cfg.size_label}` label, or add a "
                                 "`Size-override: <reason>` line to the body."] + biggest))
    elif size > cfg.size_warn:
        checks.append(Check("size", "warn",
                            f"{size} changed lines is over {cfg.size_warn}; consider splitting"
                            f"{note}.", biggest))
    else:
        checks.append(Check("size", "pass", f"{size} changed lines{note}."))

    # 4. Band floor: a rules file is never band zero.
    rules = []
    for f in pr.files:
        if cfg.rules.matches(f.path):
            rules.append(f.path)
        elif f.previous_path and cfg.rules.matches(f.previous_path):
            rules.append(f"{f.previous_path} -> {f.path}")   # moved out of a rules path
    if band is None:
        checks.append(Check("band-floor", "skip",
                            "No band stated, so there is no band to hold against the files."))
    elif not band_plain and (rules or not pr.files_complete):
        what = (f"The PR changes {len(rules)} rules file(s) ({', '.join(_list(rules, 5))})"
                if rules else
                "GitHub listed only part of the changed files, or sent no count to hold the "
                "list against, so whether a rules file changed is unknown")
        checks.append(Check("band-floor", "fail",
                            f"{what}, and the body does not state the number of review "
                            f"agents plainly: {band_problem(body)}. Use one line such as "
                            "`Review band: one agent (code-reviewer), <why>`.",
                            ["Use one line in this form, with the count directly after the "
                             "word band and nothing between the count and a bracket, comma "
                             "or full stop but the word agent(s): `Review band: one agent "
                             "(code-reviewer), <why>` or `Review band: three agents`.",
                             "Every line that starts with `Review band` or `Band` counts, "
                             "with or without a colon, in a quote or a code block too. Each "
                             "must be in this form, and they must agree; start any other "
                             "sentence with another word. Rules files need at least one "
                             "agent."]))
    elif band > 0:
        checks.append(Check("band-floor", "pass",
                            (f"{len(rules)} rules file(s) changed, and the band is not zero."
                             if rules else
                             "No rules file changed." if pr.files_complete else
                             "The band is not zero (GitHub listed only part of the changed "
                             "files).")))
    elif rules:
        checks.append(Check("band-floor", "fail",
                            f"Band zero, but the PR changes {len(rules)} rules file(s): "
                            f"{', '.join(_list(rules, 5))}. Rules files need a reviewer.",
                            ["A rules file tells an agent or a machine what to do, so a change "
                             "to one is never docs-only. Run at least one review agent on this "
                             "PR and state that band.",
                             "Rules files match: " + ", ".join(
                                 f"`{g}`" for g in cfg.rules.patterns) + "."]))
    elif not pr.files_complete:
        checks.append(Check("band-floor", "fail",
                            "Band zero, but GitHub listed only part of the changed files, or "
                            "sent no count to hold the list against, so whether a rules file "
                            "changed is unknown.",
                            ["Split the PR, or run at least one review agent and state that "
                             "band."]))
    else:
        checks.append(Check("band-floor", "pass", "Band zero and no rules file changed.",
                            ["Rules files match: " + ", ".join(
                                f"`{g}`" for g in cfg.rules.patterns) + "."]))

    return Result(checks)


_ICON = {"pass": "PASS", "fail": "FAIL", "warn": "WARN", "skip": "SKIP"}


def render_summary(pr: PullRequest, result: Result) -> str:
    verdict = "passed" if result.passed else "FAILED"
    lines = [f"## pr-policy {verdict} for #{pr.number}", "",
             "| Rule | Result | What it found |", "| --- | --- | --- |"]
    for c in result.checks:
        lines.append(f"| {c.rule} | {_ICON[c.outcome]} | {gh.md_escape(c.summary)} |")
    detailed = [c for c in result.checks if c.details]
    if detailed:
        lines.append("")
        for c in detailed:
            lines.append(f"**{c.rule}**")
            lines.extend(f"- {d}" for d in c.details)
            lines.append("")
    return "\n".join(lines)


# ------------------------------------------------------------------ plumbing

def gitattributes_globs(text: str) -> List[str]:
    """Patterns a .gitattributes marks generated or vendored (GitHub's linguist)."""
    globs: List[str] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        pattern, attrs = parts[0], parts[1:]
        for attr in attrs:
            name, _, value = attr.partition("=")
            if name in ("linguist-generated", "linguist-vendored") and value in ("", "true"):
                globs.append(pattern)
                break
    return globs


def load_config() -> Config:
    return Config(
        owners=merge(DEFAULT_OWNERS, gh.env_input("owners"), None),
        tests=GlobSet(merge(DEFAULT_TEST_GLOBS, gh.env_input("test-globs"),
                            gh.env_input("test-globs-extra"))),
        size_ignore=GlobSet(merge(DEFAULT_SIZE_IGNORE_GLOBS, gh.env_input("size-ignore-globs"),
                                  gh.env_input("size-ignore-globs-extra"))),
        size_warn=gh.env_int("size-warn", DEFAULT_SIZE_WARN),
        size_fail=gh.env_int("size-fail", DEFAULT_SIZE_FAIL),
        size_label=gh.env_input("size-override-label", DEFAULT_SIZE_LABEL),
        # Add only: a caller cannot take a default rules path away.
        rules=GlobSet(merge(DEFAULT_RULES_GLOBS, None, _rules_extra())),
    )


def _balanced(glob: str) -> bool:
    """Every { has its } after it: an open brace is read as a plain character."""
    depth = 0
    for ch in glob:
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0


def _rules_extra() -> str:
    """The rules-globs-extra input, refused when an entry cannot match what it means.

    A glob that matches nothing protects nothing and says nothing, so the
    shapes that do that by mistake stop the check instead: a leading ./ or !,
    an empty, "." or ".." path part (a doubled slash), a space, a quote, a
    backtick, a backslash, a # or a ;, a square bracket (a folder named
    [slug] would be read as a set of letters), a brace with no partner, and
    a pattern that compiles to nothing or not at all. A real path that holds
    one of those characters is written with ? in its place, and a choice
    with braces: deploy/{a,b}/**. One leading slash is fine: it means the
    repo root, as in a .gitignore.
    """
    raw = gh.env_input("rules-globs-extra")
    for item in split_list(raw):
        core = item[1:] if item.startswith("/") else item
        parts = (core[:-1] if core.endswith("/") else core).split("/")
        bad = (item.startswith("!") or any(c.isspace() for c in item)
               or any(c in item for c in "\"'`\\#;[]")
               or any(part in ("", ".", "..") for part in parts)
               or not _balanced(item))
        if not bad:
            try:
                bad = not compile_glob(item)
            except re.error:
                bad = True
        if bad:
            raise ValueError(
                f"input rules-globs-extra: {item!r} is not accepted, because a path written "
                "this way usually matches nothing. Write it from the repo root, such as "
                "deploy/**, with no leading ./ or !, no doubled slash, no [ or ], no "
                "brace without its partner, and no space, quote, backtick, backslash, # "
                "or ; (use ? in place of such a character in a real path; a comment goes "
                "on its own line, starting with #).")
    return raw


def fetch_gitattributes(api: gh.GitHub, repo: str, ref: str) -> str:
    try:
        data = api.get(f"/repos/{repo}/contents/.gitattributes", {"ref": ref})
    except gh.GitHubError as e:
        if e.status == 404:
            return ""
        raise
    if not isinstance(data, dict) or data.get("encoding") != "base64":
        return ""
    return base64.b64decode(data.get("content") or "").decode("utf-8", errors="replace")


def fetch_pull_request(api: gh.GitHub, repo: str, number: int) -> Tuple[PullRequest, str]:
    """Return the PR and its base commit sha."""
    # Read the PR fresh: a re-run replays the original event payload, which
    # would hide a body or label edited since.
    pr = api.get(f"/repos/{repo}/pulls/{number}")
    files = api.paginate(f"/repos/{repo}/pulls/{number}/files")
    changed_files = pr.get("changed_files")
    # bool is an int in Python; True is not a count.
    counted = isinstance(changed_files, int) and not isinstance(changed_files, bool)
    complete = counted and len(files) >= changed_files
    if not complete:
        # The files API stops at 3000 files. The size cannot be trusted, so the
        # size rule treats the PR as over the limit (see evaluate), and band-floor
        # does not say "no rules file changed". With no count from GitHub at all
        # there is nothing to hold the list against, so that is not complete either.
        gh.annotate("warning", f"GitHub listed {len(files)} of "
                    f"{changed_files if counted else 'an unknown number of'} changed files; "
                    "treating the PR as over the size limit.", "pr-policy")
    user = pr.get("user") or {}
    login = user.get("login") or ""
    return PullRequest(
        number=number,
        title=pr.get("title") or "",
        body=pr.get("body") or "",
        author=login,
        author_is_bot=user.get("type") == "Bot" or login.endswith("[bot]"),
        files=[FileChange(path=f["filename"], additions=int(f.get("additions", 0)),
                          deletions=int(f.get("deletions", 0)),
                          status=f.get("status", "modified"),
                          previous_path=f.get("previous_filename")) for f in files],
        labels=[label.get("name", "") for label in pr.get("labels") or []],
        files_complete=complete,
    ), ((pr.get("base") or {}).get("sha") or "")


def main() -> int:
    try:
        cfg = load_config()
        event = gh.load_event()
        pr_payload = event.get("pull_request")
        if not pr_payload:
            gh.annotate("error", "pr-policy must run on a pull_request event "
                        f"(got {os.environ.get('GITHUB_EVENT_NAME', 'unknown')}).",
                        "pr-policy")
            return 1
        repo = os.environ.get("GITHUB_REPOSITORY", "")
        api = gh.GitHub(gh.env_input("token"), os.environ.get("GITHUB_API_URL",
                                                                 "https://api.github.com"))
        pr, base_sha = fetch_pull_request(api, repo, int(pr_payload["number"]))
        extra = gitattributes_globs(fetch_gitattributes(api, repo, base_sha)) if base_sha else []
        if extra:
            cfg.size_ignore = GlobSet(cfg.size_ignore.patterns + extra)
    except (gh.GitHubError, ValueError, KeyError) as e:
        gh.annotate("error", f"pr-policy could not run: {e}", "pr-policy")
        gh.write_summary(f"## pr-policy could not run\n\n{gh.md_escape(str(e))}\n")
        return 1

    result = evaluate(pr, cfg)
    for c in result.checks:
        if c.outcome == "fail":
            gh.annotate("error", c.summary, f"pr-policy: {c.rule}")
        elif c.outcome == "warn":
            gh.annotate("warning", c.summary, f"pr-policy: {c.rule}")
        elif c.rule == "author" and c.outcome == "skip":
            gh.annotate("notice", c.summary, "pr-policy")
    gh.write_summary(render_summary(pr, result))
    gh.set_output("result", "pass" if result.passed else "fail")
    return 0 if result.passed else 1


if __name__ == "__main__":
    sys.exit(main())
