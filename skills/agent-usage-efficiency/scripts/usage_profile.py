#!/usr/bin/env python3
"""Profile one person's coding-agent usage from local Claude Code logs plus git.

Read-only. Prints aggregates only: never prompt, response or tool content.
Standard library only.

    python3 usage_profile.py [--days 28] [--survive-days 14] [--repo NAME]
                             [--land-branch GLOB ...] [--ops-pattern REGEX ...]
                             [--projects-dir DIR] [--prices FILE] [--json]

Each log file is cut into episodes. An episode ends at a landing: a pull request
linked in the log that is now on the default branch, or a commit by the local git
user on the default branch. --land-branch replaces the default branch with every
branch matching the glob(s), for repositories that merge into release branches.
Whatever comes after the last landing is still open: pending while younger than
--survive-days, then "not landed" if it edited files, "read-only" if it did not.
Open work whose edited files reach the landing branch in the user's own commit
within --survive-days counts as landed ("landed later"). Each not-landed episode
gets one label saying where its edits went; only repository edits that never
landed (unmerged-branch, abandoned-code) count as waste.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import statistics
import subprocess
import sys
import tempfile
from bisect import bisect_right
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
# Shell commands that put work on the default branch; matched, never printed. Only the
# subcommand position counts, so `git merge-base` or `git log --grep push` do not match.
LAND_CMD_RE = re.compile(
    r"\bgit(?:\s+-[Cc]\s+\S+)*\s+(?:commit|merge|push)(?=\s|$)|\bgh\s+pr\s+(?:merge|create)\b")
IDLE_GAP = timedelta(minutes=5)          # longer gaps are not active time
LAND_GRACE = timedelta(hours=1)          # a commit this soon after the last entry still counts
REPO_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
SLUG_RE = re.compile(r"[:/]([A-Za-z0-9._-]+/[A-Za-z0-9._-]+?)(?:\.git)?/?$")
INTERRUPT_MARK = "[Request interrupted by user"
QUESTION_TOOLS = {"AskUserQuestion"}     # the agent stops to ask the person
PLAN_TOOLS = {"ExitPlanMode"}            # the agent asks the person to approve a plan
MODEL_RE = re.compile(r"[A-Za-z0-9._:@/\[\]-]{1,80}")
# A branch glob, as git for-each-ref matches it (`*` does not cross `/`).
BRANCH_GLOB_RE = re.compile(r"^(?!-)(?!.*\.\.)[A-Za-z0-9._/*?\[\]-]{1,100}$")
LAND_BRANCHES: list[str] = []   # set from --land-branch; empty means the default branch
TOKEN_KINDS = ("input", "cache_write_5m", "cache_write_1h", "cache_read", "output")
# Relative price of each token kind against plain input, as Anthropic prices Claude
# models: output 5x, 5-minute cache write 1.25x, 1-hour cache write 2x, cache read 0.1x.
COST_WEIGHT = {"input": 1.0, "cache_write_5m": 1.25, "cache_write_1h": 2.0,
               "cache_read": 0.1, "output": 5.0}
GIT_ENV = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"}
# Where a not-landed episode's edits went, in priority order: an episode that touched
# several places takes the first label that applies. Repository edits committed to a
# branch that never landed (a proof of concept, a parked or still-open PR) are
# unmerged-branch; never committed anywhere, abandoned-code. Both count as waste.
NOT_LANDED_LABELS = ("unmerged-branch", "abandoned-code", "untracked-output",
                     "other-repo", "agent-memory", "scratch", "git-only")
WASTE_LABELS = {"unmerged-branch", "abandoned-code"}
MAX_PATHS = 200                        # per episode, for git calls
# What each API request was doing, from its tool calls; matched, never printed. A
# request that calls several tools takes the first activity in this order; one with
# no tool call (a reply, a plan) takes the activity of the task it is in.
ACTIVITIES = ("edit", "ops", "test", "run", "git", "subagent", "read", "chat")
ACT_RANK = {a: i for i, a in enumerate(ACTIVITIES)}
_CMD = r"(?:^|[;&|(\n]|\$\()\s*(?:(?:sudo|time|env|exec|command)\s+|[A-Za-z_]\w*=\S*\s+)*"
# Keeping the environment running: containers, cloud logins and credentials, package
# installs, stuck processes and ports, large-file storage, setup-style make targets.
OPS_RE = re.compile(_CMD + r"(?:podman|docker(?:-compose)?|nerdctl|colima|kubectl|helm|"
    r"minikube|kind|aws-vault|aws\s+(?:sso|sts|configure|login)|gcloud\s+(?:auth|config)|"
    r"az\s+(?:login|account)|brew|apt(?:-get)?|yum|dnf|pip3?\s+install|"
    r"uv\s+(?:sync|pip|venv|lock)|npm\s+(?:install|ci)|pnpm\s+(?:install|i)|"
    r"yarn\s+install|poetry\s+install|lsof|kill|pkill|killall|launchctl|systemctl|"
    r"ssh-add|git\s+lfs|make\s+\S*(?:docker|up|down|setup|install|clean|login))\b")
TEST_RE = re.compile(_CMD + r"(?:pytest|python3?\s+-m\s+pytest|uv\s+run\s+pytest|"
    r"(?:npm|yarn|pnpm)\s+(?:run\s+)?test|go\s+test|cargo\s+test|ruff|mypy|eslint|tsc|"
    r"pre-commit|make\s+\S*(?:test|lint|check))\b")
RUN_RE = re.compile(_CMD + r"(?:(?:python3?(?:\.\d+)?|node|npx|uv\s+run|bash|sh|zsh|curl|"
    r"wget|make|go\s+run|cargo\s+run|java|ruby|deno|bun)(?=[\s;&|)<>]|$)|\./)")
GIT_RE = re.compile(_CMD + r"(?:git|gh)\b")
OPS_EXTRA: list = []                   # compiled --ops-pattern regexes
AGENT_DIRS: list[str] = []             # the agent's own folders; set at start
SCRATCH_DIRS: list[str] = []           # temp folders; set at start


def config_dir():
    """Claude Code's config folder: CLAUDE_CONFIG_DIR, else ~/.claude."""
    return os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")


def agent_dirs(projects_dir):
    """The agent's own folders: its config folder and the transcript folder. Never a
    guessed parent, which under a custom --projects-dir could be the home folder."""
    return sorted({os.path.realpath(config_dir()), os.path.realpath(projects_dir)})


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--days", type=int, default=28, help="window length in days (default 28)")
    p.add_argument("--survive-days", type=int, default=14,
                   help="open work younger than this is pending, not waste (default 14)")
    p.add_argument("--repo", help="only this repository (folder name)")
    p.add_argument("--land-branch", action="append", default=[], metavar="GLOB",
                   help="count work as landed on branches matching this glob instead of "
                        "the default branch, e.g. 'release/*'; "
                        "repeatable")
    p.add_argument("--ops-pattern", action="append", default=[], metavar="REGEX",
                   help="also count Bash commands matching this regex as ops "
                        "(environment upkeep), e.g. 'my-login-tool'; repeatable")
    p.add_argument("--projects-dir", default=os.environ.get(
        "CLAUDE_PROJECTS_DIR", os.path.join(config_dir(), "projects")),
        help="Claude Code transcript folder (default <config folder>/projects, where the "
             "config folder is CLAUDE_CONFIG_DIR or ~/.claude)")
    p.add_argument("--prices", help="JSON file: {model: {token kind: USD per million}}")
    p.add_argument("--json", action="store_true", help="print JSON instead of text")
    a = p.parse_args(argv)
    if not (1 <= a.days <= 3650) or not (0 <= a.survive_days <= 3650):
        p.error("--days must be 1..3650 and --survive-days 0..3650")
    if a.repo is not None and not REPO_NAME_RE.match(a.repo):
        p.error("--repo must be a plain folder name (letters, digits, . _ -)")
    for r in a.ops_pattern:
        try:
            ok = 0 < len(r) <= 200 and r.isprintable() and re.compile(r)
        except re.error:
            ok = False
        if not ok:
            p.error("--ops-pattern must be a valid regex of 1 to 200 printable characters")
    if any(not BRANCH_GLOB_RE.fullmatch(g) for g in a.land_branch):
        p.error("--land-branch must be a branch glob (letters, digits, . _ - / * ? [ ])")
    if not Path(a.projects_dir).is_dir():
        p.error("no transcript folder at --projects-dir")
    return a


def ts(s):
    try:
        t = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def as_int(v):
    try:
        return min(max(int(v or 0), 0), 10**12)   # clamp absurd counts
    except (TypeError, ValueError, OverflowError):
        return 0


def as_dict(v):
    return v if isinstance(v, dict) else {}


def git(cwd, *args, literal=False):
    """Run a read-only git command with an argument list (never a shell).
    literal=True makes path arguments plain paths, never pathspec magic."""
    env = {**GIT_ENV, "GIT_LITERAL_PATHSPECS": "1"} if literal else GIT_ENV
    try:
        r = subprocess.run(["git", "-c", "core.fsmonitor=false", "-C", cwd, *args],
                           capture_output=True, text=True, timeout=60, check=False,
                           env=env)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout if r.returncode == 0 else None


# ---------------------------------------------------------------- repositories

class Repo:
    def __init__(self, root):
        self.root = root
        self.name = os.path.basename(root)
        m = SLUG_RE.search((git(root, "remote", "get-url", "origin") or "").strip())
        self.slug = m.group(1).lower() if m else None
        self.refs = self._default_refs()
        self.email = email = (git(root, "config", "user.email") or "").strip().lower()
        self.subjects = []          # (commit time, subject) on the default branch
        self.own_times = []         # commit times of the local user's commits on it
        if self.refs:
            out = git(root, "log", "--format=%cI%x09%ae%x09%s", *self.refs, "--")
            for line in (out or "").splitlines():
                parts = line.split("\t", 2)
                if len(parts) != 3:
                    continue
                t = ts(parts[0])
                self.subjects.append((t, parts[2]))
                if t and email and parts[1].strip().lower() == email:
                    self.own_times.append(t)
        self.own_times.sort()
        self._pr_cache = {}

    def _default_refs(self):
        """The default branch, local and last-fetched remote copy, whichever exist.

        With --land-branch, every local or last-fetched branch matching a glob instead;
        a repository with no match falls back to its default branch."""
        if LAND_BRANCHES:
            pats = [f"refs/{ns}/{g}" for g in LAND_BRANCHES
                    for ns in ("heads", "remotes/origin")]
            out = git(self.root, "for-each-ref", "--format=%(refname)", *pats)
            refs = sorted(set((out or "").split()))
            if refs:
                return refs
        names = []
        remote = (git(self.root, "symbolic-ref", "--quiet", "--short",
                      "refs/remotes/origin/HEAD") or "").strip()
        if "/" in remote:
            names.append(remote.split("/", 1)[1])
        names += ["main", "master"]
        init = (git(self.root, "config", "init.defaultBranch") or "").strip()
        if init:
            names.append(init)
        for b in names:
            refs = [ref for ref in (f"refs/heads/{b}", f"refs/remotes/origin/{b}")
                    if git(self.root, "rev-parse", "--verify", "--quiet", ref)]
            if refs:
                return refs
        return []

    def pr_state(self, n):
        """(state, merge time): state is 'landed', 'reverted' or None (not on default)."""
        if n not in self._pr_cache:
            on = re.compile(rf"\(#{n}\)|Merge pull request #{n}\b")
            rev = re.compile(rf'^Revert "[^"]*\(#{n}\)"')
            hits = [t for t, s in self.subjects if on.search(s) and not rev.search(s)]
            state, when = None, None
            if hits:
                when = max((t for t in hits if t), default=None)
                reverts = [t for t, s in self.subjects if rev.search(s) and t]
                state = "reverted" if when and any(t > when for t in reverts) else "landed"
            self._pr_cache[n] = (state, when)
        return self._pr_cache[n]

    def own_commit_between(self, a, b):
        i = bisect_right(self.own_times, a)
        return i < len(self.own_times) and self.own_times[i] <= b

    def split_paths(self, paths):
        """(tracked-or-new, ignored, outside): repo-relative paths, and absolute others."""
        inside, outside = set(), set()
        for p in paths:
            rp = os.path.realpath(p if os.path.isabs(p) else os.path.join(self.root, p))
            rel = os.path.relpath(rp, os.path.realpath(self.root))
            if rel == "." or rel.startswith(".." + os.sep) or rel == "..":
                outside.add(rp)
            else:
                inside.add(rel)
        inside = sorted(inside)[:MAX_PATHS]
        # "./" keeps a path from being read as pathspec magic (check-ignore cannot
        # take literal mode); tracked files are never reported as ignored.
        out = git(self.root, "check-ignore", "--", *("./" + p for p in inside)) \
            if inside else None
        ignored = {line[2:] for line in (out or "").splitlines() if line.startswith("./")}
        return [p for p in inside if p not in ignored], sorted(ignored), sorted(outside)

    def own_commit_touching(self, rels, a, b):
        """A commit by the local user on the landing refs between a and b that changed
        any of these repo-relative paths."""
        if not (rels and self.refs and self.email):
            return False
        out = git(self.root, "log", "--format=%ae", f"--since={a.isoformat()}",
                  f"--until={b.isoformat()}", *self.refs, "--", *rels, literal=True)
        return any(line.strip().lower() == self.email for line in (out or "").splitlines())

    def own_commit_elsewhere(self, rels, a, b):
        """A commit by the local user between a and b, on any local or fetched branch
        but not on the landing refs, that changed any of these repo-relative paths."""
        if not (rels and self.refs and self.email):
            return False
        out = git(self.root, "log", "--format=%ae", "--branches", "--remotes",
                  *("^" + r for r in self.refs), f"--since={a.isoformat()}",
                  f"--until={b.isoformat()}", "--", *rels, literal=True)
        return any(line.strip().lower() == self.email for line in (out or "").splitlines())


def under(path, dirs):
    return any(path == d or path.startswith(d.rstrip(os.sep) + os.sep) for d in dirs)


def not_landed_label(tracked, ignored, outside):
    if tracked:
        return "abandoned-code"
    if ignored:
        return "untracked-output"
    rest = [p for p in outside if not under(p, AGENT_DIRS) and not under(p, SCRATCH_DIRS)]
    if rest:
        return "other-repo"
    if any(under(p, AGENT_DIRS) for p in outside):
        return "agent-memory"
    if outside:
        return "scratch"
    return "git-only"


_roots: dict[str, Repo] = {}
_by_cwd: dict[str, Repo | None] = {}


def repo_for(cwd):
    """Map a working directory, a worktree, or a since-deleted worktree to its repository."""
    if not isinstance(cwd, str) or not os.path.isabs(cwd):
        return None
    if cwd in _by_cwd:
        return _by_cwd[cwd]
    probe = cwd
    while not os.path.isdir(probe):           # deleted worktree: use the nearest ancestor
        parent = os.path.dirname(probe)
        if parent == probe:
            break
        probe = parent
    repo = None
    common = (git(probe, "rev-parse", "--git-common-dir") or "").strip()
    if common:
        common = os.path.normpath(os.path.join(probe, common))
        root = os.path.dirname(common) if os.path.basename(common) == ".git" else common
        repo = _roots.get(root)
        if repo is None and os.path.isdir(root):
            repo = _roots[root] = Repo(root)
    _by_cwd[cwd] = repo
    return repo


def repo_by_slug(slug):
    slug = slug.lower() if isinstance(slug, str) else None
    return next((r for r in _roots.values() if slug and r.slug == slug), None)


# ---------------------------------------------------------------- transcripts

def read_entries(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if isinstance(e, dict):
                    yield e
    except OSError:
        return


class Episode:
    def __init__(self, repo, start):
        self.repo = repo
        self.start = start
        self.last = start
        self.raw = 0
        self.weighted = 0.0
        self.edits = 0             # file edits plus landing commands
        self.file_edits = 0        # file-edit tool calls only
        self.land_calls = 0
        self.follow_until = None   # set after a PR link: review fixes until it merged
        self.status = None
        self.paths = []            # edited files; used for git checks, never printed
        self.label = None          # where a not-landed episode's edits went
        self.landed_later = False
        self.sub = False           # from a subagent log
        self.prompts = 0           # prompts the person typed during it


def close_open(ep, cutoff, parent_eps=(), survive=timedelta(0)):
    if ep.status:
        return
    if ep.repo is None:
        ep.status = "no repo"
        return
    if not ep.repo.refs:
        ep.status = "unjudged"           # no default branch found
        return
    if ep.edits == 0:
        ep.status = "read-only"
        return
    if ep.follow_until and ep.last <= ep.follow_until + LAND_GRACE:
        ep.status = "landed"             # review fixes on a PR before it merged
        return
    if ep.land_calls and ep.repo.own_commit_between(ep.start, ep.last + LAND_GRACE):
        ep.status = "landed"
        return
    for p in parent_eps:                 # a subagent's work lands with its parent's
        if p.repo is ep.repo and p.start - LAND_GRACE <= ep.start <= p.last + LAND_GRACE \
                and p.status in ("landed", "reverted"):
            ep.status = p.status
            return
    tracked, ignored, outside = ep.repo.split_paths(ep.paths)
    if ep.repo.own_commit_touching(tracked, ep.start, ep.last + max(survive, LAND_GRACE)):
        ep.status, ep.landed_later = "landed", True   # committed by hand or elsewhere
        return
    ep.status = "pending" if ep.last > cutoff else "not landed"
    if ep.status == "not landed":
        ep.label = not_landed_label(tracked, ignored, outside)
        if ep.label == "abandoned-code" and ep.repo.own_commit_elsewhere(
                tracked, ep.start, ep.last + max(survive, LAND_GRACE)):
            ep.label = "unmerged-branch"


def activity_of(block):
    """The activity of one tool call. The command is matched, never kept or printed."""
    name = block.get("name")
    if name in EDIT_TOOLS:
        return "edit"
    if name in ("Agent", "Task"):
        return "subagent"
    if name != "Bash":
        return "read"                  # reading, searching and every other tool
    cmd = as_dict(block.get("input")).get("command")
    if not isinstance(cmd, str):
        return "read"
    if OPS_RE.search(cmd) or any(r.search(cmd) for r in OPS_EXTRA):
        return "ops"
    for act, rx in (("test", TEST_RE), ("run", RUN_RE), ("git", GIT_RE)):
        if rx.search(cmd):
            return act
    return "read"


class Totals:
    def __init__(self):
        self.seen = set()
        self.by_type, self.by_model = Counter(), Counter()
        self.contexts, self.episodes = [], []
        self.sig = Counter()
        self.minutes = Counter()       # main-session minutes, for parallel use
        self.active = set()            # minutes with any main-session activity
        self.sub_weighted = 0.0
        self.activity = Counter()      # weighted tokens by activity
        self.prompt_chars = []         # length of each prompt the person typed
        self.sessions = 0
        self.skipped = 0

    def merge(self, o):
        self.seen |= o.seen
        self.by_type.update(o.by_type)
        self.by_model.update(o.by_model)
        self.contexts += o.contexts
        self.sig.update(o.sig)
        self.sub_weighted += o.sub_weighted
        self.activity.update(o.activity)
        self.prompt_chars += o.prompt_chars


def human_prompt_chars(e, msg):
    """The length of a prompt the person typed, or None for any other user entry.

    Tool results, interruptions, injected reminders, compaction summaries, task
    notifications and messages from other agents are not prompts. Only the length
    leaves this function; the text is never kept or printed."""
    if e.get("isSidechain") or e.get("isMeta") or e.get("isCompactSummary"):
        return None
    content = msg.get("content")
    blocks = content if isinstance(content, list) else [{"type": "text", "text": content}]
    texts = []
    for b in blocks:
        if not isinstance(b, dict):
            continue
        if b.get("type") == "tool_result":
            return None
        if b.get("type") == "text" and isinstance(b.get("text"), str):
            texts.append(b["text"])
    if texts and texts[0].startswith(INTERRUPT_MARK):
        return None
    origin = e.get("origin")
    if isinstance(origin, dict):         # current logs say who sent the message
        if origin.get("kind") != "human":
            return None
    elif "origin" in e or not texts or texts[0].lstrip().startswith(("<", "[")):
        return None                      # older logs: only plain typed text counts
    return sum(len(x) for x in texts)


def scan(path, args, since, now, tot, is_sub):
    """Cut one log into episodes; return (episodes, timestamps)."""
    stamps, err_run = [], 0
    steered = False                    # an interruption or rejection awaits the next prompt
    ep, eps = None, []
    prs_seen = set()
    req_act, requests = {}, []         # activity per request id; (id, weighted, activity)

    def new_episode(repo, t):
        nonlocal ep
        ep = Episode(repo, t)
        ep.sub = is_sub
        eps.append(ep)

    for e in read_entries(path):
        t = ts(e.get("timestamp")) if e.get("timestamp") else None
        if t is None or t < since or t > now + timedelta(days=1):
            continue
        kind = e.get("type")
        cwd = e.get("cwd")
        if cwd:
            repo = repo_for(cwd)
            if args.repo and (repo is None or repo.name != args.repo):
                continue
            if ep is None or repo is not ep.repo:
                new_episode(repo, t)
        elif ep is None:
            continue
        if kind in ("assistant", "user"):
            # a commit on the default branch since the previous entry closes the episode
            if (ep.repo and ep.raw and ep.land_calls and not ep.status
                    and ep.repo.own_commit_between(ep.last, t)):
                ep.status = "landed"
                new_episode(ep.repo, t)
            stamps.append(t)
            ep.last = max(ep.last, t)

        msg = as_dict(e.get("message"))
        if kind == "assistant":
            content = msg.get("content")
            act = None
            for b in content if isinstance(content, list) else []:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    tot.sig["tool_calls"] += 1
                    if b.get("name") in QUESTION_TOOLS:
                        tot.sig["agent_questions"] += 1
                    elif b.get("name") in PLAN_TOOLS:
                        tot.sig["plan_reviews"] += 1
                    a = activity_of(b)
                    act = a if act is None or ACT_RANK[a] < ACT_RANK[act] else act
                    if b.get("name") in EDIT_TOOLS:
                        ep.edits += 1
                        ep.file_edits += 1
                        inp = as_dict(b.get("input"))
                        p = inp.get("file_path") or inp.get("notebook_path")
                        if isinstance(p, str) and p and "\0" not in p:
                            ep.paths.append(p)
                    elif b.get("name") == "Bash":
                        cmd = as_dict(b.get("input")).get("command")
                        if isinstance(cmd, str) and LAND_CMD_RE.search(cmd):
                            ep.land_calls += 1
                            ep.edits += 1
            usage = msg.get("usage")
            rid = e.get("requestId") or msg.get("id")
            rid = rid if isinstance(rid, str) else None
            if rid and act and (rid not in req_act or ACT_RANK[act] < ACT_RANK[req_act[rid]]):
                req_act[rid] = act         # one request's blocks can span several entries
            m = msg.get("model")
            if m == "<synthetic>":
                continue                 # locally generated, not an API request
            model = m if isinstance(m, str) and MODEL_RE.fullmatch(m) else "other"
            if not isinstance(usage, dict) or (rid and rid in tot.seen):
                continue
            if rid:
                tot.seen.add(rid)
            cw = as_int(usage.get("cache_creation_input_tokens"))
            cw1h = min(as_int(as_dict(usage.get("cache_creation")).get("ephemeral_1h_input_tokens")), cw)
            toks = {"input": as_int(usage.get("input_tokens")),
                    "cache_write_5m": cw - cw1h, "cache_write_1h": cw1h,
                    "cache_read": as_int(usage.get("cache_read_input_tokens")),
                    "output": as_int(usage.get("output_tokens"))}
            for k, v in toks.items():
                tot.by_type[k] += v
                tot.by_model[(model, k)] += v
            w = sum(COST_WEIGHT[k] * v for k, v in toks.items())
            ep.raw += sum(toks.values())
            ep.weighted += w
            tot.contexts.append(toks["input"] + cw + toks["cache_read"])
            tot.sig["requests"] += 1
            requests.append((rid, w, act))
            if is_sub or e.get("isSidechain"):
                tot.sub_weighted += w
        elif kind == "user":
            pd = as_dict(e.get("permissionDecision"))
            if pd.get("decision") == "reject":
                tot.sig["rejected"] += 1
                src = pd.get("source")
                if isinstance(src, str) and src.startswith("user"):
                    tot.sig["rejected_by_person"] += 1   # not a rule or auto-mode check
                    steered = True
            content = msg.get("content")
            blocks = content if isinstance(content, list) else [{"type": "text", "text": content}]
            for b in blocks:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "tool_result":
                    tot.sig["tool_results"] += 1
                    if b.get("is_error"):
                        tot.sig["tool_errors"] += 1
                        err_run += 1
                        if err_run == 3:
                            tot.sig["retry_loops"] += 1
                    else:
                        err_run = 0
                elif b.get("type") == "text" and isinstance(b.get("text"), str) \
                        and b["text"].startswith(INTERRUPT_MARK):
                    tot.sig["interruptions"] += 1
                    steered = True
            n = None if is_sub else human_prompt_chars(e, msg)
            if n is not None:
                tot.sig["prompts"] += 1
                tot.prompt_chars.append(n)
                ep.prompts += 1
                if ep.file_edits:
                    tot.sig["follow_ups"] += 1   # sent after the agent had edited a file
                if steered:
                    tot.sig["redirects"] += 1    # the next prompt after a stop or a "no"
                    steered = False
        elif kind == "pr-link" and ep.repo:
            n = e.get("prNumber")
            if not isinstance(n, int) or isinstance(n, bool):
                continue
            slug = e.get("prRepository")
            if not isinstance(slug, str) or not slug:
                target = ep.repo
            elif ep.repo.slug == slug.lower():
                target = ep.repo
            else:
                target = repo_by_slug(slug)
            key = (target.root if target else slug, n)
            if target is None or key in prs_seen:
                continue                 # unknown repository, or a repeated link
            prs_seen.add(key)
            state, when = target.pr_state(n)
            if state:
                ep.status = state
                new_episode(ep.repo, t)
                ep.follow_until = when
    last = "chat"                      # a request with no tool call joins its task
    for rid, w, act in requests:
        act = req_act.get(rid, act) if rid else act
        last = act or last
        tot.activity[last] += w
    return eps, stamps


def collect(args):
    now = datetime.now(timezone.utc)
    since = now - timedelta(days=args.days)
    survive = timedelta(days=args.survive_days)
    cutoff = now - survive
    tot = Totals()
    root = Path(args.projects_dir)
    sessions = [(main, sorted((main.parent / main.stem / "subagents").glob("*.jsonl")))
                for main in sorted(root.glob("*/*.jsonl"))]
    # Find every repository first, so a PR link can name one whose logs sort later.
    cwds = set()
    for main, subs in sessions:
        for path in (main, *subs):
            for e in read_entries(path):
                c = e.get("cwd")
                if isinstance(c, str) and c not in cwds:
                    cwds.add(c)
                    repo_for(c)
    # One session = <id>.jsonl plus its <id>/subagents/*.jsonl, judged together.
    for main, subs in sessions:
        part = Totals()
        part.seen = set(tot.seen)
        try:
            eps, stamps = scan(main, args, since, now, part, False)
            for x in eps:
                close_open(x, cutoff, survive=survive)
            all_eps = list(eps)
            for sub in subs:
                s_eps, _ = scan(sub, args, since, now, part, True)
                for x in s_eps:
                    close_open(x, cutoff, eps, survive=survive)
                all_eps += s_eps
        except Exception:                # never let a malformed log echo its content
            tot.skipped += 1             # and leave no partial counts behind
            continue
        tot.merge(part)
        if stamps:
            tot.sessions += 1
            stamps.sort()
            covered = {int(s.timestamp() // 60) for s in stamps}
            for a, b in zip(stamps, stamps[1:]):
                if b - a <= IDLE_GAP:
                    covered.update(range(int(a.timestamp() // 60), int(b.timestamp() // 60) + 1))
            tot.minutes.update(covered)
            tot.active |= covered
        tot.episodes.extend(x for x in all_eps if x.raw)
    return dict(now=now, since=since, tot=tot)


# ---------------------------------------------------------------- report

def pct(a, b):
    return round(100.0 * a / b, 1) if b else 0.0


def build(args):
    d = collect(args)
    tot = d["tot"]
    bt, sig, eps = tot.by_type, tot.sig, tot.episodes
    raw_total = sum(bt.values())
    w_total = sum(x.weighted for x in eps) or 1.0
    hours = len(tot.active) / 60
    ctx = sorted(tot.contexts)
    model_w = Counter()
    for (m, k), n in tot.by_model.items():
        model_w[m] += COST_WEIGHT[k] * n
    model_sum = sum(model_w.values())
    input_side = sum(bt[k] for k in TOKEN_KINDS if k != "output")

    st, lab = Counter(), Counter()
    for x in eps:
        st[x.status] += x.weighted
        if x.label:
            lab[x.label] += x.weighted
    landed = [x for x in eps if x.status == "landed"]
    judged = st["landed"] + st["not landed"] + st["reverted"]
    waste = sum(lab[k] for k in WASTE_LABELS) + st["reverted"]
    prompts = sig["prompts"]
    per_landed = [x.prompts for x in landed if not x.sub and x.prompts]
    on_waste = sum(x.prompts for x in eps
                   if not x.sub and (x.label in WASTE_LABELS or x.status == "reverted"))
    chars = sorted(tot.prompt_chars)
    busy = len(tot.minutes)
    overlap = sum(1 for c in tot.minutes.values() if c >= 2)

    repo_rows = {}
    for x in eps:
        name = ((x.repo.name if REPO_NAME_RE.fullmatch(x.repo.name) else "(other)")
                if x.repo else "(no repo)")
        r = repo_rows.setdefault(name, Counter())
        r["weighted"] += x.weighted
        r[x.status] += x.weighted
        r["landed_count"] += x.status == "landed"
        r["waste"] += x.weighted if (x.label in WASTE_LABELS or x.status == "reverted") else 0

    out = {
        "window": {"days": args.days, "from": d["since"].date().isoformat(),
                   "to": d["now"].date().isoformat(), "survive_days": args.survive_days,
                   "repo": args.repo, "land_branches": args.land_branch or None,
                   "extra_ops_patterns": len(args.ops_pattern),
                   "sessions": tot.sessions, "requests": sig["requests"],
                   "skipped_logs": tot.skipped, "thin": tot.sessions < 20,
                   "waste_unjudgeable": args.days <= args.survive_days},
        "spend": {
            "raw_tokens": raw_total,
            "raw_share_by_type_pct": {k: pct(bt[k], raw_total) for k in TOKEN_KINDS},
            "cost_share_by_type_pct": {k: pct(COST_WEIGHT[k] * bt[k], model_sum) for k in TOKEN_KINDS},
            "cost_share_by_model_pct": {m: pct(n, model_sum) for m, n in model_w.most_common()},
            "active_hours": round(hours, 1),
            "weighted_tokens_per_active_hour": round(model_sum / hours) if hours else None,
            "cache_read_share_of_input_pct": pct(bt["cache_read"], input_side),
            "context_per_request_median": int(statistics.median(ctx)) if ctx else 0,
            "context_per_request_p90": ctx[int(0.9 * (len(ctx) - 1))] if ctx else 0,
            "parallel_minutes_pct": pct(overlap, busy),
            "subagent_cost_share_pct": pct(tot.sub_weighted, model_sum),
            "cost_share_by_activity_pct": {a: pct(tot.activity[a], model_sum)
                                           for a in ACTIVITIES if tot.activity[a]},
        },
        "surviving_output": {
            "episodes": len(eps),
            "landed_episodes": len(landed),
            "landed_later_episodes": sum(1 for x in landed if x.landed_later),
            "weighted_tokens_per_landed_episode":
                round(st["landed"] / len(landed)) if landed else None,
            "cost_share_by_outcome_pct": {k: pct(v, w_total) for k, v in st.most_common()},
        },
        "waste": {
            "waste_ratio_pct": pct(waste, w_total),
            "waste_ratio_of_judged_edit_work_pct": pct(waste, judged),
            "not_landed_pct": pct(st["not landed"], w_total),
            "not_landed_by_label_pct": {k: pct(lab[k], w_total)
                                        for k in NOT_LANDED_LABELS if lab[k]},
            "pending_pct": pct(st["pending"], w_total),
            "read_only_pct": pct(st["read-only"], w_total),
            "tool_error_rate_pct": pct(sig["tool_errors"], sig["tool_results"]),
            "rejected_tool_calls": sig["rejected"],
            "retry_loops": sig["retry_loops"],
            "interruptions": sig["interruptions"],
        },
        "communication": {
            "human_prompts": prompts,
            "prompt_chars_median": int(statistics.median(chars)) if chars else 0,
            "prompts_per_landed_episode":
                round(statistics.mean(per_landed), 1) if per_landed else None,
            "one_prompt_landed_pct": pct(sum(1 for n in per_landed if n == 1), len(per_landed)),
            "follow_up_prompt_pct": pct(sig["follow_ups"], prompts),
            "redirect_prompt_pct": pct(sig["redirects"], prompts),
            "prompts_on_waste_pct": pct(on_waste, prompts),
            "tool_calls_per_prompt": round(sig["tool_calls"] / prompts, 1) if prompts else None,
            "interruptions_per_100_prompts": pct(sig["interruptions"], prompts),
            "rejections_by_person": sig["rejected_by_person"],
            "agent_questions_per_100_prompts": pct(sig["agent_questions"], prompts),
            "plan_reviews": sig["plan_reviews"],
        },
        "quality": {
            "reverted_pct": pct(st["reverted"], w_total),
            "note": "CI results, review rounds and rework are not in the logs; ask the user",
        },
        "by_repo": sorted(
            ({"repo": n, "cost_share_pct": pct(r["weighted"], w_total),
              "landed_episodes": r["landed_count"],
              "waste_pct_of_repo": pct(r["waste"], r["weighted"]),
              "not_landed_pct_of_repo": pct(r["not landed"] + r["reverted"], r["weighted"]),
              "read_only_pct_of_repo": pct(r["read-only"], r["weighted"])}
             for n, r in repo_rows.items()), key=lambda r: -r["cost_share_pct"])[:15],
    }
    if args.prices:
        try:
            prices = json.loads(Path(args.prices).read_text())
        except (OSError, ValueError):
            sys.exit("cannot read --prices: not a readable JSON file")
        def model_prices(m):
            """All five prices for a model, or None if any is missing or not sane."""
            p = prices.get(m) if isinstance(prices, dict) else None
            try:
                vals = {k: float(p[k]) for k in TOKEN_KINDS}
            except (TypeError, KeyError, ValueError, OverflowError):
                return None
            ok = all(math.isfinite(v) and 0 <= v <= 1e6 for v in vals.values())
            return vals if ok else None

        usd, missing = 0.0, set()
        for m in {m for m, _ in tot.by_model}:
            vals = model_prices(m)
            if vals is None:
                missing.add(m)
                continue
            usd += sum(tot.by_model[(m, k)] * vals[k] / 1e6 for k in TOKEN_KINDS)
        out["spend"]["cost_usd"] = round(usd, 2) if math.isfinite(usd) else None
        out["spend"]["models_without_prices"] = sorted(missing)
    return out


def fmt(v):
    if isinstance(v, bool) or v is None:
        return str(v)
    if isinstance(v, (int, float)) and abs(v) >= 1_000_000:
        return f"{v / 1e6:,.1f}M"
    if isinstance(v, (int, float)) and abs(v) >= 10_000:
        return f"{v / 1e3:,.0f}k"
    return str(v)


def print_text(o):
    w = o["window"]
    print(f"# Agent usage profile {w['from']} to {w['to']} ({w['days']} days"
          f"{', repo ' + w['repo'] if w['repo'] else ''})")
    print(f"sessions {w['sessions']}, requests {w['requests']}; "
          f"open work becomes waste after {w['survive_days']} days")
    if w["land_branches"]:
        print(f"landed means on a branch matching: {', '.join(w['land_branches'])}")
    if w["thin"]:
        print("WARNING: fewer than 20 sessions; too thin to judge. Widen --days.")
    if w["waste_unjudgeable"]:
        print("WARNING: --days is not longer than --survive-days, so no edit work is old "
              "enough to judge; the waste ratio is 0 by construction.")
    if w["skipped_logs"]:
        print(f"note: {w['skipped_logs']} malformed log file(s) skipped")
    for section in ("spend", "surviving_output", "waste", "communication", "quality"):
        print(f"\n## {section.replace('_', ' ').title()}")
        for k, v in o[section].items():
            if isinstance(v, dict):
                print(f"  {k}: " + ", ".join(f"{a} {fmt(b)}" for a, b in v.items()))
            else:
                print(f"  {k}: {fmt(v)}")
    print("\n## By repository (cost share, landed episodes, waste %, not landed %, read-only %)")
    for r in o["by_repo"]:
        print(f"  {r['cost_share_pct']:>5}%  {r['landed_episodes']:>4}  "
              f"{r['waste_pct_of_repo']:>5}%  {r['not_landed_pct_of_repo']:>5}%  "
              f"{r['read_only_pct_of_repo']:>5}%  {r['repo']}")


def main(argv=None):
    args = parse_args(argv)
    LAND_BRANCHES[:] = args.land_branch
    OPS_EXTRA[:] = [re.compile(r) for r in args.ops_pattern]
    AGENT_DIRS[:] = agent_dirs(args.projects_dir)
    SCRATCH_DIRS[:] = sorted({os.path.realpath(d) for d in (tempfile.gettempdir(), "/tmp")})
    o = build(args)
    if args.json:
        print(json.dumps(o, indent=2))
    else:
        print_text(o)


if __name__ == "__main__":
    main()
