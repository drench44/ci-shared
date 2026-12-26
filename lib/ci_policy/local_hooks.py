"""Checks run by the global git hooks (git-hooks/dispatch) on every machine.

pre-commit   Added lines must not contain an em dash (U+2014) or a secret, and
             no secret-shaped file (.env, id_rsa, ...) may be staged.
pre-push     Refuse any push that updates or deletes main/master, unless every
             pushed commit matches a rule for this repo in policy/main-allowlist.json
             or, for a private repo, in this machine's private-allowlist.json.
             Creating main/master on an empty remote (a brand-new repo) is
             allowed. Break glass (humans only): CI_POLICY_ALLOW_MAIN_PUSH=1.
allow-check  The same allowlist test for a push that has not happened yet, used
             by the Claude Code push guard. It does not run the leak check;
             the pre-push hook does that when the push happens.
pre-push also refuses a push to a public repo that names a private repo (see
             leak_guard.py; list kept on the machine only), and, when this
             machine configures them, runs the public push checks of
             public_scan.py (forbidden commit identities, an extra scanner).
refresh-private  Rewrite that local list from GitHub.
tidy         Delete local branches whose PR merged (see branch_tidy.py). The
             post-merge hook runs it, so a `git pull` cleans up.

Per-repo settings (git config, so nothing needs committing):
  ci-policy.emdashAllow   glob of files where em dashes are fine (repeatable),
                          for vendored upstream files.
  ci-policy.secretAllow   glob of files the secret scan skips (repeatable),
                          for test fixtures with fake keys.
  ci-policy.repo          owner/name to use for the allowlist when every URL
                          of the remote is a path on this machine (test
                          remotes). Ignored for any other remote; a sha256:
                          key is refused.
Where a push goes comes from `git remote get-url --push --all` (pushurls, or
the url when there are none, after insteadOf/pushInsteadOf rewriting) plus
the URL git hands the hook; a fetch-only url never counts. A push to main
whose GitHub push URLs name repos with different allowlists is refused.
Files marked linguist-vendored or linguist-generated in .gitattributes skip the
em dash check. A line containing "ci-policy: allow-secret" skips the secret scan.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from ci_policy import allowlist, branch_tidy, leak_guard, public_scan
from ci_policy.globs import GlobSet
from ci_policy.pr_policy import gitattributes_globs

EM_DASH = chr(0x2014)  # spelled as a code point so this file has no literal em dash
ZERO = "0" * 40
ALLOW_MARKER = "ci-policy: allow-secret"
DEFAULT_ALLOWLIST = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))), "policy", "main-allowlist.json")

# High-signal patterns only: a false positive blocks a commit, so every entry
# here has a distinctive prefix or shape. Order: most specific first.
SECRET_PATTERNS: List[Tuple[str, re.Pattern]] = [
    ("private key", re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP |ENCRYPTED )?"
                               r"PRIVATE KEY(?: BLOCK)?-----")),
    ("AWS access key id", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("AWS secret access key", re.compile(
        r"aws_secret_access_key\s*[=:]\s*[\"']?[A-Za-z0-9/+=]{40}\b", re.I)),
    ("GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b")),
    ("GitHub fine-grained token", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{60,}\b")),
    ("Anthropic API key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}")),
    ("OpenAI API key", re.compile(r"\bsk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_-]{20,}"
                                  r"T3BlbkFJ[A-Za-z0-9_-]{20,}")),
    ("OpenAI project key", re.compile(r"\bsk-proj-[A-Za-z0-9_-]{40,}")),
    ("Slack token", re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}")),
    ("Slack webhook", re.compile(r"hooks\.slack\.com/services/T[A-Z0-9]+/B[A-Z0-9]+/"
                                 r"[A-Za-z0-9]{20,}")),
    ("Stripe live key", re.compile(r"\b(?:sk|rk)_live_[A-Za-z0-9]{20,}")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("Supabase access or secret key", re.compile(r"\b(?:sbp_[a-f0-9]{40}|sb_secret_[A-Za-z0-9_-]{20,})")),
    ("npm token", re.compile(r"\bnpm_[A-Za-z0-9]{36}\b")),
    ("Hugging Face token", re.compile(r"\bhf_[A-Za-z]{34}\b")),
    ("Tailscale key", re.compile(r"\btskey-[a-z]+-[A-Za-z0-9]{10,}-[A-Za-z0-9]{10,}")),
    ("SendGrid key", re.compile(r"\bSG\.[A-Za-z0-9_-]{22}\.[A-Za-z0-9_-]{43}\b")),
    ("Vercel token", re.compile(r"\bvercel_[A-Za-z0-9_-]{24,}")),
    # Home Assistant long-lived tokens and Supabase service keys are JWTs.
    ("JSON Web Token", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\."
                                  r"[A-Za-z0-9_-]{10,}")),
]

# File names that hold secrets by convention, whatever their content.
_SECRET_FILE = re.compile(
    r"(?:^|/)(?:\.env(?:\.(?!example$|sample$|template$|dist$|defaults$)[^/]+)?"
    r"|id_(?:rsa|dsa|ecdsa|ed25519)|[^/]+\.(?:p12|pfx|jks|keystore)"
    r"|\.netrc|\.pgpass|credentials\.json|service[-_]account[^/]*\.json)$")


@dataclass
class Finding:
    kind: str
    path: str
    line: int
    detail: str

    def render(self) -> str:
        where = f"{self.path}:{self.line}" if self.line else self.path
        return f"  {where}: {self.kind}{': ' + self.detail if self.detail else ''}"


# ------------------------------------------------------------------ git glue

def git(*args: str, cwd: Optional[str] = None, check: bool = True,
        input_text: Optional[str] = None) -> str:
    proc = subprocess.run(["git", "-c", "core.quotepath=off", *args], cwd=cwd,
                          input=input_text, capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


def config_all(key: str, cwd: Optional[str] = None) -> List[str]:
    out = git("config", "--get-all", key, cwd=cwd, check=False)
    items: List[str] = []
    for line in out.splitlines():
        items.extend(p.strip() for p in line.split(",") if p.strip())
    return items


def _unquote(path: str) -> str:
    """Undo git's C-style quoting of unusual paths in diff headers."""
    if not (path.startswith('"') and path.endswith('"')):
        return path
    raw = path[1:-1].encode("latin-1", errors="backslashreplace").decode("unicode_escape")
    return raw.encode("latin-1", errors="replace").decode("utf-8", errors="replace")


@dataclass
class StagedFile:
    path: str
    binary: bool
    added: List[Tuple[int, str]]


def parse_diff(diff: str) -> List[StagedFile]:
    """Parse `git diff -U0 --no-prefix`-style output into added lines per file.

    Tracks state instead of trusting line prefixes, so an added line whose own
    text starts with "++" is never mistaken for a file header.
    """
    files: List[StagedFile] = []
    current: Optional[StagedFile] = None
    in_hunk = False
    new_line = 0
    for line in diff.split("\n"):
        if line.startswith("diff --git "):
            current = None
            in_hunk = False
            continue
        if not in_hunk:
            if line.startswith("+++ "):
                # git appends a TAB to header paths that contain a space.
                target = line[4:].rstrip("\t")
                if target != "/dev/null":
                    target = _unquote(target)
                    if target.startswith("b/"):
                        target = target[2:]
                    current = StagedFile(target, False, [])
                    files.append(current)
                continue
            if line.startswith("Binary files ") and line.endswith(" differ"):
                m = re.match(r"Binary files .* and (.*) differ$", line)
                if m and m.group(1) != "/dev/null":
                    target = _unquote(m.group(1).rstrip("\t"))
                    target = target[2:] if target.startswith("b/") else target
                    files.append(StagedFile(target, True, []))
                continue
        if line.startswith("@@"):
            m = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", line)
            new_line = int(m.group(1)) if m else 0
            in_hunk = current is not None
            continue
        if in_hunk and current is not None:
            if line.startswith("+"):
                current.added.append((new_line, line[1:]))
                new_line += 1
            elif line.startswith(" "):
                new_line += 1
    return files


def staged_names(cwd: Optional[str] = None) -> List[str]:
    """Every staged path except deletions (renames and type changes too)."""
    out = git("diff", "--cached", "--name-only", "-z", "--diff-filter=ACMRT", "--find-renames",
              cwd=cwd)
    return [p for p in out.split("\0") if p]


def staged_files(cwd: Optional[str] = None) -> List[StagedFile]:
    diff = git("diff", "--cached", "--no-color", "--no-ext-diff", "--no-textconv", "-U0",
               "--src-prefix=a/", "--dst-prefix=b/", "--diff-filter=ACMRT", "--find-renames",
               cwd=cwd)
    return parse_diff(diff)


BLOB_SCAN_LIMIT = 5 * 1024 * 1024


class TooLargeToScan(Exception):
    """A text file git calls binary is too big to read for the secret scan."""


# File types that are binary by their first bytes: PNG, JPEG, GIF, PDF,
# zip (and docx/jar/...), gzip, ELF, Mach-O (both byte orders, 32 and 64 bit,
# and fat), WebAssembly.
BINARY_MAGIC = (b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a", b"%PDF-",
                b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08", b"\x1f\x8b", b"\x7fELF",
                b"\xfe\xed\xfa\xce", b"\xfe\xed\xfa\xcf", b"\xce\xfa\xed\xfe",
                b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\x00asm")
# A sample with more than this share of bytes that never appear in text is a
# real binary.
NON_TEXT_RATIO = 0.30
_TEXT_CONTROLS = {7, 8, 9, 10, 11, 12, 13, 27}


def _wide(sample: bytes) -> bool:
    """ASCII text stored two bytes per letter, either byte order."""
    for half in (sample[1::2], sample[0::2]):
        if len(half) > 0 and half.count(b"\0") > len(half) * 0.9:
            return True
    return False


def is_real_binary(sample: bytes) -> bool:
    """A real binary: known magic bytes, or more than 30% of the sample is
    bytes text never has (control bytes other than tab, newline and the like,
    NUL included). One stray NUL in a text file is not enough."""
    if sample.startswith(BINARY_MAGIC):
        return True
    if not sample or sample[:2] in (b"\xff\xfe", b"\xfe\xff") or _wide(sample):
        return False
    odd = sum(1 for b in sample if (b < 32 and b not in _TEXT_CONTROLS) or b == 127)
    return odd > len(sample) * NON_TEXT_RATIO


def decode_blob(data: bytes) -> Optional[str]:
    """Text to scan from a file git called binary, or None for a real binary
    (see is_real_binary). UTF-16 with a byte order mark is decoded as such;
    otherwise NUL bytes are stripped, so neither a wide encoding nor a stray
    NUL hides a secret."""
    if is_real_binary(data[:8000]):
        return None
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16", errors="replace")
    return data.replace(b"\0", b"").decode("utf-8", errors="replace")


def staged_blob_text(path: str, cwd: Optional[str] = None) -> Optional[str]:
    """The staged content of a file git called binary, as text, if it really is text.

    A `.gitattributes` entry such as `-diff` or `binary` makes git report a text
    file as binary, which would hide it from the line scan. UTF-16 text is
    decoded. A real binary returns None. A text-looking file over 5 MB raises
    TooLargeToScan (a real binary that big is skipped).
    """
    size = subprocess.run(["git", "cat-file", "-s", f":{path}"], cwd=cwd, capture_output=True,
                          text=True)
    if size.returncode != 0 or not size.stdout.strip().isdigit():
        raise RuntimeError(f"could not read the size of the staged {path}: "
                           f"{size.stderr.strip()}")
    if int(size.stdout.strip()) > BLOB_SCAN_LIMIT:
        head = subprocess.Popen(["git", "cat-file", "-p", f":{path}"], cwd=cwd,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            sample = head.stdout.read(8000) if head.stdout else b""
        finally:
            head.kill()
            head.wait()
        if is_real_binary(sample):
            return None
        raise TooLargeToScan(path)
    proc = subprocess.run(["git", "cat-file", "-p", f":{path}"], cwd=cwd, capture_output=True)
    if proc.returncode != 0:
        raise RuntimeError(f"could not read the staged {path}: "
                           f"{proc.stderr.decode(errors='replace').strip()}")
    return decode_blob(proc.stdout)


def read_gitattributes(cwd: Optional[str] = None) -> str:
    """The committed (HEAD) .gitattributes, or "".

    Not the staged copy: a commit must not be able to exempt itself by adding
    `* linguist-generated` in the same commit. A change takes effect from the
    next commit, the same way pr-policy reads it from the PR's base.
    """
    head = subprocess.run(["git", "show", "HEAD:.gitattributes"], cwd=cwd, capture_output=True,
                          text=True, encoding="utf-8", errors="replace")
    return head.stdout if head.returncode == 0 else ""


# ------------------------------------------------------------------- checks

def _redact(text: str) -> str:
    return text[:6] + "..." if len(text) > 6 else "..."


def _scan_secrets(path: str, lines: Iterable[Tuple[int, str]]) -> List[Finding]:
    found: List[Finding] = []
    for number, text in lines:
        if ALLOW_MARKER in text:
            continue
        for kind, pattern in SECRET_PATTERNS:
            m = pattern.search(text)
            if m:
                found.append(Finding(kind, path, number, _redact(m.group(0))))
                break
    return found


def scan(files: Sequence[StagedFile], emdash_allow: GlobSet, secret_allow: GlobSet,
         names: Sequence[str] = (), blob_text=None) -> List[Finding]:
    """``blob_text(path)`` returns the full text of a file git called binary, or None."""
    findings: List[Finding] = []
    for path in dict.fromkeys(list(names) + [f.path for f in files]):
        if _SECRET_FILE.search(path) and not secret_allow.matches(path):
            findings.append(Finding("secret file", path, 0,
                                    "files with this name hold secrets; keep it out of git"))
    for f in files:
        check_secret = not secret_allow.matches(f.path)
        if f.binary:
            # Only the secret scan, over the whole file: which lines are new
            # is unknown, and a real binary has no lines at all.
            try:
                text = blob_text(f.path) if (blob_text and check_secret) else None
            except TooLargeToScan:
                findings.append(Finding(
                    "too large to scan", f.path, 0,
                    f"a text file over {BLOB_SCAN_LIMIT // (1024 * 1024)} MB that git treats as "
                    "binary; it cannot be checked for secrets. If it is safe, run git config "
                    "--add ci-policy.secretAllow '<glob>'"))
                continue
            if text is not None:
                findings.extend(_scan_secrets(f.path, enumerate(text.splitlines(), 1)))
            continue
        if not emdash_allow.matches(f.path):
            for number, text in f.added:
                if EM_DASH in text:
                    col = text.index(EM_DASH)
                    snippet = text[max(0, col - 30):col + 30].strip()
                    findings.append(Finding("em dash", f.path, number, snippet))
        if check_secret:
            findings.extend(_scan_secrets(f.path, f.added))
    return findings


def pre_commit(cwd: Optional[str] = None) -> int:
    files = staged_files(cwd)
    names = staged_names(cwd)
    if not files and not names:
        return 0
    emdash_allow = GlobSet(config_all("ci-policy.emdashAllow", cwd)
                           + gitattributes_globs(read_gitattributes(cwd)))
    secret_allow = GlobSet(config_all("ci-policy.secretAllow", cwd))
    findings = scan(files, emdash_allow, secret_allow, names,
                    blob_text=lambda path: staged_blob_text(path, cwd))
    if not findings:
        return 0
    dashes = [f for f in findings if f.kind == "em dash"]
    secrets = [f for f in findings if f.kind != "em dash"]
    out = sys.stderr
    if secrets:
        print("ci-policy pre-commit: BLOCKED, possible secret in the staged changes:", file=out)
        for f in secrets[:20]:
            print(f.render(), file=out)
        print("  Remove it (and rotate it if it was real). For a fake key in a test, add\n"
              f"  \"{ALLOW_MARKER}\" to that line, or run\n"
              "  git config --add ci-policy.secretAllow '<glob>'.", file=out)
    if dashes:
        print("ci-policy pre-commit: BLOCKED, em dash in added lines (house rule: no em "
              "dashes):", file=out)
        for f in dashes[:20]:
            print(f.render(), file=out)
        if len(dashes) > 20:
            print(f"  ... and {len(dashes) - 20} more", file=out)
        print("  Use a period, comma, colon, or parentheses instead. For a vendored upstream\n"
              "  file: git config --add ci-policy.emdashAllow '<glob>'.", file=out)
    return 1


# --------------------------------------------------------------- push guard

def protected(ref: str) -> Optional[str]:
    """Branch name if ref is a protected branch ref, else None."""
    for name in allowlist.PROTECTED_BRANCHES:
        if ref in (f"refs/heads/{name}", name):
            return name
    return None


@dataclass
class Dest:
    url: str              # a push URL after insteadOf/pushInsteadOf rewriting
    repo: Optional[str]   # owner/name, when the URL names one
    github: bool          # the host is GitHub (picks the allowlist)
    local: bool           # a path on this machine (or file://)
    reaches: bool = False  # provably reaches GitHub (may skip the leak scan)


@dataclass
class PushTarget:
    dests: List[Dest]
    override: Optional[str] = None   # ci-policy.repo, used only when every URL is local

    @property
    def local(self) -> bool:
        return bool(self.dests) and all(d.local for d in self.dests)

    @property
    def away(self) -> List[Dest]:
        return [d for d in self.dests if not d.local]

    @property
    def github_repos(self) -> List[str]:
        out: Dict[str, str] = {}
        for d in self.away:
            if d.github and d.repo:
                out.setdefault(d.repo.lower(), d.repo)
        return sorted(out.values(), key=str.lower)

    @property
    def github(self) -> bool:
        return bool(self.away) and all(d.github and d.repo for d in self.away)

    @property
    def repo(self) -> Optional[str]:
        """The one repo this push names: the override for a local-only remote,
        else the single GitHub repo among the push URLs, else None."""
        if self.local:
            return self.override
        repos = self.github_repos
        return repos[0] if len(repos) == 1 else None


_SCP = re.compile(r"^(?:[^@/\s]+@)?(\[[^\]]+\]|[^:/\s]+):(.*)$")
_SSH = re.compile(r"^(?:ssh|git\+ssh|ssh\+git)://(?:[^@/\s]+@)?(\[[^\]]+\]|[^:/\s]+)"
                  r"(?::\d+)?(/.*)$", re.I)


def _host_and_path(url: str) -> Tuple[Optional[str], str]:
    """(ssh host, path) of an ssh:// or scp-like URL; (None, "") otherwise."""
    m = _SSH.match(url) or (_SCP.match(url) if "://" not in url else None)
    return (m.group(1).strip("[]"), m.group(2)) if m else (None, "")


def _path_repo(path: str) -> Optional[str]:
    parts = [p for p in re.sub(r"\.git/?$", "", path.strip().rstrip("/")).split("/") if p]
    return f"{parts[-2]}/{parts[-1]}" if len(parts) >= 2 else None


_SSH_HOSTS: Dict[Tuple[str, str], Tuple[Optional[str], bool]] = {}


def _ssh_resolve(alias: str) -> Tuple[Optional[str], bool]:
    """(real host, goes through a proxy) for an ssh host, from ``ssh -G``
    (the ssh first on PATH, the one git runs), which reads the ssh config
    without connecting. (None, True) when it cannot be told: ssh missing,
    failing or too slow."""
    key = (alias, os.environ.get("PATH", ""))
    if key not in _SSH_HOSTS:
        _SSH_HOSTS[key] = (None, True)
        try:
            p = subprocess.run(["ssh", "-G", "--", alias],
                               capture_output=True, text=True, timeout=5)
            if p.returncode == 0:
                opts: Dict[str, str] = {}
                for line in p.stdout.splitlines():
                    k, _, value = line.partition(" ")
                    opts.setdefault(k.lower(), value.strip())
                proxied = any(opts.get(k, "none").lower() not in ("", "none")
                              for k in ("proxycommand", "proxyjump"))
                _SSH_HOSTS[key] = (opts.get("hostname", "").lower() or None, proxied)
        except (OSError, subprocess.SubprocessError):
            pass
    return _SSH_HOSTS[key]


def _ssh_hostname(alias: str) -> Optional[str]:
    return _ssh_resolve(alias)[0]


def ssh_overridden(cwd: Optional[str] = None) -> bool:
    """git runs something other than plain ssh for ssh URLs (GIT_SSH_COMMAND,
    GIT_SSH or core.sshCommand), which may connect anywhere."""
    if os.environ.get("GIT_SSH_COMMAND") or os.environ.get("GIT_SSH"):
        return True
    return bool(git("config", "--get", "core.sshCommand", cwd=cwd, check=False).strip())


def url_repo(url: str, ssh_override: bool = False) -> Tuple[Optional[str], bool, bool]:
    """(owner/name, is GitHub, provably reaches GitHub) for a remote URL that
    is not a local path.

    "Is GitHub" picks the allowlist. "Provably reaches GitHub" is stricter and
    is the only thing the leak check's "known private, skip" may rely on: an
    ssh URL qualifies only when ssh -G says the host is GitHub with no proxy,
    and git is not told to run some other ssh command.
    """
    found = allowlist.repo_from_url(url)
    host, path = _host_and_path(url)
    if found:
        if not host:
            return found, True, True                # https://github.com/...
        real, proxied = _ssh_resolve(host)
        reaches = (not ssh_override and not proxied and allowlist.is_github_host(real))
        return found, True, reaches
    if host:
        real, proxied = _ssh_resolve(host)
        if allowlist.is_github_host(real):          # an ssh alias for github.com
            return _path_repo(path), True, not ssh_override and not proxied
    if "://" in url:
        path = url.split("://", 1)[1].partition("/")[2]
    return _path_repo(path), False, False           # another host: never GitHub


def push_urls(remote: str, url: str, cwd: Optional[str]) -> List[str]:
    """Every URL this push goes to, as git really uses them: for a configured
    remote `git remote get-url --push --all` (its pushurls, or its url when it
    has none, after insteadOf/pushInsteadOf rewriting); for a push straight to
    a URL or path, `git ls-remote --get-url` (insteadOf applied); plus the URL
    git hands the pre-push hook. A fetch-only url never counts.

    Whether ``remote`` is configured comes from git config, never from its
    characters (a remote may be named ``team/origin``).
    """
    urls: List[str] = []
    if remote:
        configured = any(git("config", "--get-all", f"remote.{remote}.{key}", cwd=cwd,
                             check=False).strip() for key in ("url", "pushurl"))
        if configured:
            urls.extend(git("remote", "get-url", "--push", "--all", remote, cwd=cwd,
                            check=False).splitlines())
        else:
            got = git("ls-remote", "--get-url", remote, cwd=cwd, check=False).splitlines()
            urls.extend(got or [remote])
    if url:
        urls.append(url)
    return list(dict.fromkeys(u.strip() for u in urls if u.strip()))


def fetch_urls(remote: str, cwd: Optional[str]) -> List[str]:
    """The URLs a configured remote fetches from (after rewriting), or []."""
    if not remote or not git("config", "--get-all", f"remote.{remote}.url", cwd=cwd,
                              check=False).strip():
        return []
    return [u.strip() for u in git("remote", "get-url", "--all", remote, cwd=cwd,
                                   check=False).splitlines() if u.strip()]


def push_target(remote: str, url: str, cwd: Optional[str] = None) -> PushTarget:
    """Where a push really goes. Raises ValueError when every URL is local and
    ci-policy.repo is set to anything but a plain owner/name."""
    dests: List[Dest] = []
    override_ssh: Optional[bool] = None
    for u in push_urls(remote, url, cwd):
        if allowlist.is_local_url(u):
            dests.append(Dest(u, None, False, True))
        else:
            if override_ssh is None:
                override_ssh = ssh_overridden(cwd)
            repo, is_github, reaches = url_repo(u, override_ssh)
            dests.append(Dest(u, repo, is_github, False, reaches))
    target = PushTarget(dests)
    if target.local:
        override = git("config", "--get", "ci-policy.repo", cwd=cwd, check=False).strip()
        if override and not allowlist.is_plain_repo(override):
            raise ValueError(f"git config ci-policy.repo is {override!r}; it must be a plain "
                             "owner/name")
        target.override = override or None
    return target


def target_rules(target: PushTarget, path: Optional[str] = None
                 ) -> Tuple[Optional[str], List[allowlist.Rule]]:
    """(repo, allow rules) for a push to a protected branch.

    A local-only remote uses ci-policy.repo. Otherwise only the GitHub push
    URLs count (another host gets no allowlist). When they name repos whose
    allowlists differ, raises ValueError: one push must not be judged by the
    friendlier of two rule sets. A missing or broken allowlist raises too.
    """
    if target.local:
        return target.override, load_rules(target.override, path)
    repos = target.github_repos
    if not repos:
        return None, load_rules(None, path)
    chosen = [(r, load_rules(r, path)) for r in repos]
    shapes = {tuple(rule.describe() for rule in rules) for _, rules in chosen}
    if len(shapes) > 1:
        raise ValueError("this push goes to " + ", ".join(repos) + ", whose main-branch "
                         "allowlists differ; push to each separately")
    return chosen[0]


def repo_name(remote: str, url: str, cwd: Optional[str] = None) -> Optional[str]:
    """owner/name for the allowlist: the single GitHub repo the push goes to,
    or the ci-policy.repo override for a remote that is only local paths
    (tests). None for any other host or for several GitHub repos."""
    return push_target(remote, url, cwd).repo


def _commit_files(sha: str, cwd: Optional[str]) -> List[str]:
    # -m: a merge commit lists what it changed against each parent (plain
    # diff-tree prints nothing for a merge, which would hide an evil merge).
    # --no-renames: both sides of a rename or copy are listed, whatever the
    # git config says. -z: paths exactly as stored, no C-quoting.
    out = git("diff-tree", "--no-commit-id", "--name-only", "-r", "--root", "-m", "-z",
              "--no-renames", sha, cwd=cwd)
    return list(dict.fromkeys(p for p in out.split("\0") if p))


def check_commits(commits: Iterable[str], rules: Sequence[allowlist.Rule], branch: str,
                  cwd: Optional[str] = None) -> Tuple[List[str], List[str]]:
    """Return (allowed notes, refused notes) for each commit sha."""
    allowed: List[str] = []
    refused: List[str] = []
    for sha in commits:
        subject, _, who = git("log", "-1", "--format=%s%x00%an%x00%ae", sha,
                              cwd=cwd).rstrip("\n").partition("\0")
        authors = who.split("\0")
        rule = allowlist.match(rules, subject, branch, lambda s=sha: _commit_files(s, cwd),
                               authors)
        line = f"{sha[:9]} {subject}"
        if rule:
            allowed.append(f"{line}  (allowed: {rule.name})")
        else:
            refused.append(line)
    return allowed, refused


def _is_ancestor(old: str, new: str, cwd: Optional[str]) -> bool:
    return subprocess.run(["git", "merge-base", "--is-ancestor", old, new], cwd=cwd,
                          capture_output=True).returncode == 0


def _have_object(sha: str, cwd: Optional[str]) -> bool:
    return subprocess.run(["git", "cat-file", "-e", f"{sha}^{{commit}}"], cwd=cwd,
                          capture_output=True).returncode == 0


def remote_heads(remote: str, cwd: Optional[str]) -> List[Tuple[str, str]]:
    """(sha, ref) of every branch on the remote. Raises RuntimeError if unreachable."""
    try:
        proc = subprocess.run(["git", "ls-remote", "--heads", remote], cwd=cwd,
                              capture_output=True, text=True, timeout=30)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"git ls-remote {allowlist.redact(remote)} timed out") from None
    if proc.returncode != 0:
        raise RuntimeError(f"git ls-remote {allowlist.redact(remote)} failed: "
                           f"{allowlist.redact(proc.stderr.strip())}")
    return [(line.split()[0], line.split()[1]) for line in proc.stdout.splitlines()
            if len(line.split()) == 2]


def judge_update(local_sha: str, remote_sha: str, branch: str, rules: Sequence[allowlist.Rule],
                 cwd: Optional[str] = None, remote: str = "") -> Tuple[bool, List[str]]:
    """Decide one update of a protected branch. Returns (ok, message lines)."""
    if local_sha == ZERO:
        return False, [f"deleting {branch} on the remote"]
    if remote_sha == ZERO:
        # Creating the branch. Fine on an empty remote (a brand-new repo). On a
        # remote that has branches, every commit not already on a PROTECTED
        # branch there must pass the allowlist: being on some feature branch
        # does not make a commit reviewed.
        if not remote:
            return False, [f"creating {branch}: cannot tell where this push goes, so cannot "
                           "check that the remote is a new, empty repo"]
        heads = remote_heads(remote, cwd)
        if not heads:
            return True, [f"creating {branch} on a remote with no branches yet (new repo)"]
        guarded = [sha for sha, ref in heads if protected(ref)]
        missing = [sha for sha in guarded if not _have_object(sha, cwd)]
        if missing:
            return False, [f"creating {branch}: the remote has protected branches this clone "
                           f"has not fetched ({missing[0][:9]}); fetch first"]
        commits = git("rev-list", "--reverse", local_sha,
                      *(["--not", *guarded] if guarded else []), cwd=cwd).split()
        if not commits:
            return True, [f"creating {branch} at a commit already on a protected branch"]
        allowed, refused = check_commits(commits, rules, branch, cwd)
        if refused:
            return False, ([f"creating {branch} would land {len(refused)} commit(s) without "
                            "a PR:"] + [f"    {r}" for r in refused[:15]])
        return True, ["every commit is on the main-branch allowlist:"] + [
            f"    {a}" for a in allowed]
    if not _have_object(remote_sha, cwd):
        return False, [f"the remote {branch} is at {remote_sha[:9]}, which this clone does "
                       "not have; fetch first. A push that replaces unknown history is a "
                       "force push"]
    if not _is_ancestor(remote_sha, local_sha, cwd):
        return False, [f"force push: the remote {branch} ({remote_sha[:9]}) is not part of "
                       "what you are pushing, so history would be rewritten"]
    commits = git("rev-list", "--reverse", f"{remote_sha}..{local_sha}", cwd=cwd).split()
    if not commits:
        return True, [f"nothing new for {branch}"]
    allowed, refused = check_commits(commits, rules, branch, cwd)
    if refused:
        return False, ([f"{len(refused)} commit(s) would land on {branch} without a PR:"]
                       + [f"    {r}" for r in refused[:15]]
                       + ([f"    ... and {len(refused) - 15} more"] if len(refused) > 15 else []))
    return True, ["every commit is on the main-branch allowlist:"] + [f"    {a}" for a in allowed]


def private_allowlist_path() -> str:
    """Rules for private repos live on the machine only, never in the public
    policy/main-allowlist.json: ~/.config/ci-policy/private-allowlist.json."""
    return os.path.join(os.path.expanduser("~"), ".config", "ci-policy",
                        "private-allowlist.json")


def _load_private_rules(repo: Optional[str]) -> List[allowlist.Rule]:
    path = private_allowlist_path()
    if not repo or not os.path.lexists(path):
        return []
    st = os.lstat(path)
    if not os.path.isfile(path) or os.path.islink(path) or st.st_uid != os.getuid() \
            or st.st_mode & 0o022:
        raise OSError(f"{path} must be a regular file you own that no one else can write "
                      "(chmod 600)")
    return allowlist.rules_for(allowlist.load(path), repo)


def load_rules(repo: Optional[str], path: Optional[str] = None) -> List[allowlist.Rule]:
    """Allow rules for this repo: the shared public allowlist plus this
    machine's private-allowlist.json. A missing or broken allowlist raises
    (fail closed)."""
    override = os.environ.get("CI_POLICY_ALLOWLIST")
    if override and not path:
        print(f"ci-policy: using the allowlist from CI_POLICY_ALLOWLIST={override}",
              file=sys.stderr)
    path = path or override or DEFAULT_ALLOWLIST
    if not os.path.exists(path):
        raise OSError(f"the allowlist {path} is missing; reinstall ci-policy")
    return allowlist.rules_for(allowlist.load(path), repo) + _load_private_rules(repo)


def pre_push(remote: str, url: str, lines: Iterable[str], cwd: Optional[str] = None) -> int:
    updates = []
    every = []
    for raw in lines:
        parts = raw.split()
        if not parts:
            continue
        if len(parts) != 4:
            # git always sends four fields; anything else must not slip past.
            print(f"ci-policy pre-push: BLOCKED: cannot read the ref line {raw!r} git sent",
                  file=sys.stderr)
            return 1
        local_ref, local_sha, remote_ref, remote_sha = parts
        every.append((local_ref, local_sha, remote_ref, remote_sha))
        branch = protected(remote_ref)
        if branch:
            updates.append((local_ref, local_sha, remote_ref, remote_sha, branch))
    if not every:
        return 0
    try:
        target = push_target(remote, url, cwd)
    except ValueError as e:
        print(f"ci-policy pre-push: BLOCKED: {e}", file=sys.stderr)
        return 1
    if not target.dests:
        print("ci-policy pre-push: BLOCKED: cannot tell where this push goes (no push URL), "
              "so it cannot be checked", file=sys.stderr)
        return 1
    # Tracking refs say what the destination has only when it is where they
    # were fetched from.
    fetched = set(fetch_urls(remote, cwd))
    trust_tracking = bool(fetched) and all(d.url in fetched for d in target.dests)
    # Private stays private: a push to a public repo must not name a private one.
    away = [(d.repo, d.reaches) for d in target.away]
    dest = url or target.dests[0].url
    ok, why = leak_guard.check_push(away, remote, every, cwd, trust_tracking=trust_tracking,
                                    dest=dest)
    if not ok:
        if os.environ.get("CI_POLICY_ALLOW_LEAK") == "1":
            print("ci-policy pre-push: WARNING: CI_POLICY_ALLOW_LEAK=1, pushing anyway:\n"
                  + "\n".join(why), file=sys.stderr)
        else:
            print("ci-policy pre-push: BLOCKED: " + "\n".join(why) + "\n"
                  "  Remove the names (reword the commit), or push to a private repo.",
                  file=sys.stderr)
            return 1
    # This machine's own checks on public pushes (identities, an extra scanner).
    ok, why = public_scan.check_push(away, remote, every, cwd, trust_tracking=trust_tracking,
                                     dest=dest)
    if not ok:
        if os.environ.get("CI_POLICY_ALLOW_LEAK") == "1":
            print("ci-policy pre-push: WARNING: CI_POLICY_ALLOW_LEAK=1, pushing anyway:\n"
                  + "\n".join(why), file=sys.stderr)
        else:
            print("ci-policy pre-push: BLOCKED: " + "\n".join(why) + "\n"
                  "  Fix the commits (git commit --amend --reset-author, or rebase), rename "
                  "the branch or tag if its name is the problem, or push to a private repo.", file=sys.stderr)
            return 1
    if not updates:
        return 0
    try:
        repo, rules = target_rules(target)
    except (OSError, ValueError) as e:
        print(f"ci-policy pre-push: cannot read the allowlist ({e}); refusing the push to a "
              "protected branch.", file=sys.stderr)
        return 1
    status = 0
    for local_ref, local_sha, remote_ref, remote_sha, branch in updates:
        # The URL this push really goes to (git hands it to the hook), not
        # the remote's fetch URL.
        ok, lines_out = judge_update(local_sha, remote_sha, branch, rules, cwd,
                                     url or remote)
        if ok:
            print(f"ci-policy pre-push: allowed push to {branch}: " + "\n".join(lines_out),
                  file=sys.stderr)
            continue
        if os.environ.get("CI_POLICY_ALLOW_MAIN_PUSH") == "1":
            print(f"ci-policy pre-push: WARNING: CI_POLICY_ALLOW_MAIN_PUSH=1, so pushing to "
                  f"{branch} anyway: " + "\n".join(lines_out), file=sys.stderr)
            continue
        status = 1
        print(f"ci-policy pre-push: BLOCKED push to {branch} of "
              f"{repo or allowlist.redact(remote)}: "
              + "\n".join(lines_out), file=sys.stderr)
    if status:
        print("  Push a branch and open a PR instead: git push -u origin HEAD:<branch-name>\n"
              "  Automation that must commit to main needs a rule.\n"
              "  Public repo: policy/main-allowlist.json in drench44/ci-shared.\n"
              "  Private repo: never there, because that file is public. Its rule goes in\n"
              "  ~/.config/ci-policy/private-allowlist.json for this hook, and in the repo's own\n"
              "  .github/main-allowlist.json for main-watch. The two have different shapes, see\n"
              "  The allowlist in ci-shared's README.\n"
              "  Humans can break glass with\n"
              "  CI_POLICY_ALLOW_MAIN_PUSH=1 git push ...", file=sys.stderr)
    return status


def allow_check(remote: str, branch: str, src: str, cwd: Optional[str] = None) -> int:
    """For the Claude guard: 0 if pushing ``src`` to ``remote``/``branch`` is allowed.

    Uses the remote-tracking ref as the remote's current tip (the guard runs
    before the push, so there is no pre-push stdin yet). Exit 0 allowed,
    1 refused, 2 could not decide.
    """
    try:
        local_sha = git("rev-parse", "--verify", f"{src}^{{commit}}", cwd=cwd).strip()
    except RuntimeError as e:
        print(f"cannot resolve {src}: {e}", file=sys.stderr)
        return 2
    try:
        target = push_target(remote, "", cwd)
    except ValueError as e:
        print(f"refusing: {e}", file=sys.stderr)
        return 1
    if not target.dests:
        print(f"cannot tell where a push to {allowlist.redact(remote)} goes",
              file=sys.stderr)
        return 2
    push_url = target.dests[0].url
    tracking = f"refs/remotes/{remote}/{branch}"
    remote_sha = git("rev-parse", "--verify", "--quiet", tracking, cwd=cwd, check=False).strip()
    if not remote_sha:
        listed = subprocess.run(["git", "ls-remote", "--heads", push_url,
                                 f"refs/heads/{branch}"],
                                cwd=cwd, capture_output=True, text=True, timeout=20)
        if listed.returncode != 0:
            print(f"cannot reach {allowlist.redact(remote)}: "
                  f"{allowlist.redact(listed.stderr.strip())}", file=sys.stderr)
            return 2
        if listed.stdout.strip():
            print(f"{allowlist.redact(remote)}/{branch} exists but is not fetched; run git "
                  f"fetch {allowlist.redact(remote)}",
                  file=sys.stderr)
            return 2
        remote_sha = ZERO
    try:
        _, rules = target_rules(target)
    except ValueError as e:
        if "allowlists differ" in str(e):
            print(f"refusing: {e}", file=sys.stderr)
            return 1
        print(f"cannot read the allowlist: {e}", file=sys.stderr)
        return 2
    except OSError as e:
        print(f"cannot read the allowlist: {e}", file=sys.stderr)
        return 2
    ok, lines_out = judge_update(local_sha, remote_sha, branch, rules, cwd, push_url)
    print("\n".join(lines_out), file=sys.stderr)
    return 0 if ok else 1


def run_tidy(args: argparse.Namespace) -> int:
    said = []

    def report(line: str) -> None:
        said.append(line)
        print(f"ci-policy tidy: {line}", file=sys.stderr, flush=True)

    try:
        if args.hook and not branch_tidy.enabled(args.cwd):
            return 0
        branch_tidy.tidy(args.cwd, args.dry_run, not args.no_gh, args.hook, report)
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        print(f"ci-policy tidy: stopped ({e}); anything not listed above was kept",
              file=sys.stderr)
        return 0 if args.hook else 1
    if not args.hook and not said:
        print("ci-policy tidy: nothing to clean up", file=sys.stderr)
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="ci-policy")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("pre-commit")
    p = sub.add_parser("pre-push")
    p.add_argument("remote", nargs="?", default="")
    p.add_argument("url", nargs="?", default="")
    a = sub.add_parser("allow-check")
    a.add_argument("--remote", required=True)
    a.add_argument("--branch", required=True)
    a.add_argument("--src", default="HEAD")
    a.add_argument("-C", dest="cwd", default=None)
    sub.add_parser("refresh-private", help="rewrite the local private repo name list")
    t = sub.add_parser("tidy")
    t.add_argument("--dry-run", action="store_true")
    t.add_argument("--no-gh", action="store_true", help="skip the GitHub PR lookup")
    t.add_argument("--hook", action="store_true", help="post-merge mode: never fails")
    t.add_argument("-C", dest="cwd", default=None)
    args = parser.parse_args(argv)
    if args.cmd == "tidy":
        return run_tidy(args)
    if args.cmd == "refresh-private":
        ok, msg = leak_guard.refresh()
        print(f"ci-policy refresh-private: {msg}", file=sys.stderr)
        return 0 if ok else 1
    try:
        if args.cmd == "pre-commit":
            return pre_commit()
        if args.cmd == "pre-push":
            return pre_push(args.remote, args.url, sys.stdin.read().splitlines())
        return allow_check(args.remote, args.branch, args.src, args.cwd)
    except (RuntimeError, OSError, subprocess.SubprocessError) as e:
        print(f"ci-policy {args.cmd}: could not run the check ({allowlist.redact(str(e))}); "
              "refusing (fail closed). "
              "Bypass for one commit with --no-verify if you are sure.", file=sys.stderr)
        return 2 if args.cmd == "allow-check" else 1


if __name__ == "__main__":
    sys.exit(main())
