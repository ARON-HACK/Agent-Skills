"""Tests for agent-usage-efficiency's communication metrics.

The logs here are synthetic JSONL written to ``tmp_path``. Their working directory is
not a git repository, so every episode is ``no repo`` and no git command decides
anything: the cases pin only how the script tells a person's prompt apart from the
other user entries, and how it counts follow-ups, redirects and agent questions.

The failure that matters is a silent miscount. Counting injected reminders, tool
results or another agent's messages as prompts would make every ratio in the
communication layer look like the person steers more than they do. Counting an
automatic permission check as the person saying "no" would invent redirects.
"""

import importlib.util
import json
import sys
from pathlib import Path

import pytest

SCRIPT = (
    Path(__file__).resolve().parent.parent
    / "skills" / "agent-usage-efficiency" / "scripts" / "usage_profile.py"
)


def load_module():
    """Import the script by path; it lives in a skill, not an installed package."""
    spec = importlib.util.spec_from_file_location("usage_profile", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules["usage_profile"] = module
    spec.loader.exec_module(module)
    return module


up = load_module()

TS = "2099-01-01T00:00:{:02d}Z"


def user(i, content, **extra):
    return {"type": "user", "timestamp": TS.format(i), "cwd": "/nonexistent/work",
            "message": {"role": "user", "content": content}, **extra}


def human(i, text):
    return user(i, text, origin={"kind": "human"})


def assistant(i, rid, *tools):
    return {"type": "assistant", "timestamp": TS.format(i), "cwd": "/nonexistent/work",
            "requestId": rid,
            "message": {"model": "test-model", "id": rid,
                        "content": [{"type": "tool_use", "name": n, "input": inp}
                                    for n, inp in tools],
                        "usage": {"input_tokens": 10, "output_tokens": 5}}}


# ---------------------------------------------------------------- prompt detection

def test_prompt_marked_human_counts_its_length():
    e = human(0, "fix the bug")
    assert up.human_prompt_chars(e, e["message"]) == len("fix the bug")


def test_text_and_image_blocks_count_only_the_text_length():
    e = user(0, [{"type": "image", "source": {}}, {"type": "text", "text": "this one"}],
             origin={"kind": "human"})
    assert up.human_prompt_chars(e, e["message"]) == len("this one")


def test_entries_that_are_not_prompts_are_rejected():
    cases = [
        user(0, "from another agent", origin={"kind": "peer"}, isMeta=True),
        user(0, "a task finished", origin={"kind": "task-notification"}),
        user(0, "skill body", isMeta=True),
        user(0, "summary of earlier turns", isCompactSummary=True),
        user(0, "a subagent's brief", isSidechain=True, origin={"kind": "human"}),
        user(0, [{"type": "tool_result", "content": "ok"}]),
        user(0, [{"type": "text", "text": up.INTERRUPT_MARK + "]"}]),
    ]
    for e in cases:
        assert up.human_prompt_chars(e, e["message"]) is None, e


def test_older_logs_without_origin_count_only_plain_text():
    plain = user(0, "please add a test")
    tagged = user(0, "<system-reminder>context</system-reminder>")
    bracket = user(0, "[Image #1]")
    assert up.human_prompt_chars(plain, plain["message"]) == len("please add a test")
    assert up.human_prompt_chars(tagged, tagged["message"]) is None
    assert up.human_prompt_chars(bracket, bracket["message"]) is None


# ---------------------------------------------------------------- counting in a log

def write_log(path, entries):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(e) for e in entries) + "\n")


def scan(path, is_sub=False):
    args = up.parse_args(["--projects-dir", str(path.parent.parent)])
    tot = up.Totals()
    since = up.ts("2098-12-31T00:00:00Z")
    now = up.ts("2099-01-01T01:00:00Z")
    up.scan(path, args, since, now, tot, is_sub)
    return tot


SESSION = [
    human(0, "add a flag"),                                       # first prompt
    assistant(1, "r1", ("Edit", {"file_path": "/nonexistent/work/a.py"})),
    human(2, "also update the docs"),                             # follow-up after an edit
    user(3, [{"type": "text", "text": up.INTERRUPT_MARK + "]"}]),
    human(4, "stop, use the other file"),                         # redirect
    user(5, [{"type": "tool_result", "tool_use_id": "x", "content": "denied"}],
         permissionDecision={"decision": "reject", "source": "config"}),
    human(6, "carry on"),                                         # not a redirect
    user(7, [{"type": "tool_result", "tool_use_id": "y", "content": "denied"}],
         permissionDecision={"decision": "reject", "source": "user_reject"}),
    human(8, "no, not that"),                                     # redirect
    assistant(9, "r2", ("AskUserQuestion", {}), ("ExitPlanMode", {})),
    user(10, "<system-reminder>injected</system-reminder>", isMeta=True),
]


def test_follow_ups_redirects_and_questions_are_counted(tmp_path):
    path = tmp_path / "proj" / "s1.jsonl"
    write_log(path, SESSION)
    tot = scan(path)
    sig = tot.sig
    assert sig["prompts"] == 5
    assert sig["follow_ups"] == 4          # every prompt after the first edit
    assert sig["redirects"] == 2           # after the interruption and the person's "no"
    assert sig["rejected"] == 2            # both rejections stay in the tool-call count
    assert sig["rejected_by_person"] == 1  # only the person's own
    assert sig["agent_questions"] == 1
    assert sig["plan_reviews"] == 1
    assert tot.prompt_chars == [len("add a flag"), len("also update the docs"),
                                len("stop, use the other file"), len("carry on"),
                                len("no, not that")]


def test_subagent_logs_hold_no_prompts(tmp_path):
    path = tmp_path / "proj" / "s1" / "subagents" / "a.jsonl"
    write_log(path, SESSION)
    args = up.parse_args(["--projects-dir", str(tmp_path)])
    tot = up.Totals()
    up.scan(path, args, up.ts("2098-12-31T00:00:00Z"), up.ts("2099-01-01T01:00:00Z"),
            tot, True)
    assert tot.sig["prompts"] == 0
    assert tot.sig["agent_questions"] == 1


def test_report_has_a_communication_layer(tmp_path, capsys, monkeypatch):
    write_log(tmp_path / "proj" / "s1.jsonl", SESSION)
    monkeypatch.setattr(up, "datetime", _FixedNow)
    up.main(["--projects-dir", str(tmp_path), "--days", "28", "--json"])
    comm = json.loads(capsys.readouterr().out)["communication"]
    assert comm["human_prompts"] == 5
    assert comm["follow_up_prompt_pct"] == 80.0
    assert comm["redirect_prompt_pct"] == 40.0
    assert comm["rejections_by_person"] == 1
    assert comm["agent_questions_per_100_prompts"] == 20.0
    assert comm["prompts_per_landed_episode"] is None   # nothing can land outside git
    assert comm["prompt_chars_median"] == len("no, not that")   # middle of five lengths


class _FixedNow(up.datetime):
    """Pin "now" just after the synthetic session, so the window includes it."""

    @classmethod
    def now(cls, tz=None):
        return up.ts("2099-01-01T01:00:00Z")


# ---------------------------------------------------------------- landing and waste

import os
import subprocess

GIT_ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
           # the user's own config (signing, hooks) must not decide the result
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
DAY = "2099-01-01T00:{:02d}:00Z"       # minutes, so the landing commit sits between entries


def git(repo, *args, when=None):
    env = dict(GIT_ENV)
    if when:
        env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = when
    subprocess.run(["git", *args], cwd=repo, env=env, check=True, capture_output=True)


def at(minute, entry, repo):
    entry["timestamp"] = DAY.format(minute)
    entry["cwd"] = str(repo)
    return entry


def test_landed_and_wasted_episodes_feed_the_prompt_ratios(tmp_path, capsys, monkeypatch):
    """One episode lands on one prompt; the next is abandoned after two prompts.

    The prompt sent after the landing commit must open the second episode, so the
    landed episode keeps exactly one prompt and the abandoned one gets two."""
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "t@example.com")
    (repo / "a.py").write_text("x = 1\n")
    git(repo, "add", "a.py")
    git(repo, "commit", "-q", "-m", "landed work", when="2099-01-01T00:02:30Z")

    log = [
        at(0, human(0, "add a"), repo),
        at(1, assistant(1, "r1", ("Edit", {"file_path": str(repo / "a.py")}),
                        ("Bash", {"command": "git commit -m 'landed work'"})), repo),
        at(3, human(3, "now try b"), repo),                       # after the commit
        at(4, assistant(4, "r2", ("Edit", {"file_path": str(repo / "b.py")})), repo),
        at(5, human(5, "b is wrong"), repo),                      # follow-up
        at(6, assistant(6, "r3", ("Edit", {"file_path": str(repo / "b.py")})), repo),
    ]
    write_log(tmp_path / "logs" / "proj" / "s1.jsonl", log)
    monkeypatch.setattr(up, "datetime", _Later)
    up.main(["--projects-dir", str(tmp_path / "logs"), "--json"])
    out = json.loads(capsys.readouterr().out)
    comm = out["communication"]
    assert out["surviving_output"]["landed_episodes"] == 1
    assert comm["human_prompts"] == 3
    assert comm["prompts_per_landed_episode"] == 1.0
    assert comm["one_prompt_landed_pct"] == 100.0
    assert comm["prompts_on_waste_pct"] == 66.7          # two of three prompts
    assert comm["follow_up_prompt_pct"] == 33.3          # only "b is wrong"


def test_a_prompt_after_only_a_commit_is_not_a_follow_up(tmp_path):
    path = tmp_path / "proj" / "s1.jsonl"
    write_log(path, [
        human(0, "commit what's there"),
        assistant(1, "r1", ("Bash", {"command": "git commit -am wip"})),
        human(2, "thanks, now the next thing"),
    ])
    assert scan(path).sig["follow_ups"] == 0


class _Later(up.datetime):
    """Pin "now" three weeks after the session, so open work is old enough to judge."""

    @classmethod
    def now(cls, tz=None):
        return up.ts("2099-01-22T00:00:00Z")


# ---------------------------------------------------------------- privacy

def test_prompt_text_never_reaches_the_output(tmp_path, capsys, monkeypatch):
    marker = "PRIVATE-PROMPT-7f3a"
    session = [dict(e) for e in SESSION]
    session[0] = human(0, f"{marker} add a flag")
    write_log(tmp_path / "proj" / "s1.jsonl", session)
    monkeypatch.setattr(up, "datetime", _FixedNow)
    for fmt in ([], ["--json"]):
        up.main(["--projects-dir", str(tmp_path), *fmt])
        assert marker not in capsys.readouterr().out


# ---------------------------------------------------------------- activities

def test_run_pattern_needs_a_whole_command_word():
    run = {"name": "Bash"}
    for cmd, want in [("python3 x.py", "run"), ("python3.12 -V", "run"), ("sh build.sh", "run"),
                      ("python3<<EOF", "run"), ("make>out.log", "run"),
                      ("./deploy", "run"), ("shasum -a 256 f", "read"),
                      ("shellcheck s.sh", "read"), ("nodemon app.js", "read")]:
        assert up.activity_of({**run, "input": {"command": cmd}}) == want, cmd


def test_each_tool_call_gets_its_activity():
    bash = lambda c: {"name": "Bash", "input": {"command": c}}
    cases = [
        ({"name": "Edit", "input": {}}, "edit"),
        ({"name": "Agent", "input": {}}, "subagent"),
        ({"name": "Grep", "input": {}}, "read"),
        (bash("docker compose up"), "ops"),
        (bash("sudo brew install jq"), "ops"),
        (bash("echo docker"), "read"),                 # not at the start of a command
        (bash("uv run pytest -q"), "test"),
        (bash("cd x && npm test"), "test"),
        (bash("git status"), "git"),
        (bash("exec gh pr view 1"), "git"),
        (bash("ls -la"), "read"),
    ]
    for block, want in cases:
        assert up.activity_of(block) == want, block


# ---------------------------------------------------------------- labels and folders

def test_not_landed_labels_follow_their_priority(monkeypatch):
    monkeypatch.setattr(up, "AGENT_DIRS", ["/agent"])
    monkeypatch.setattr(up, "SCRATCH_DIRS", ["/scratch"])
    label = up.not_landed_label
    assert label(["a.py"], ["out.csv"], ["/elsewhere/x"]) == "abandoned-code"
    assert label([], ["out.csv"], ["/elsewhere/x"]) == "untracked-output"
    assert label([], [], ["/agent/memory.md", "/elsewhere/x"]) == "other-repo"
    assert label([], [], ["/agent/memory.md", "/scratch/t"]) == "agent-memory"
    assert label([], [], ["/scratch/t"]) == "scratch"
    assert label([], [], []) == "git-only"


def test_agent_folders_are_the_config_and_transcript_folders(tmp_path, monkeypatch):
    """Never the parent of --projects-dir: under a custom folder that can be home."""
    config, logs = tmp_path / "config", tmp_path / "home" / "my-logs"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    dirs = up.agent_dirs(str(logs))
    assert dirs == sorted({os.path.realpath(config), os.path.realpath(logs)})
    assert os.path.realpath(tmp_path / "home") not in dirs


def test_default_transcript_folder_follows_the_config_folder(tmp_path, monkeypatch):
    (tmp_path / "projects").mkdir()
    monkeypatch.delenv("CLAUDE_PROJECTS_DIR", raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    assert up.parse_args([]).projects_dir == str(tmp_path / "projects")


# ---------------------------------------------------------------- flags

def test_bad_flag_values_are_rejected(tmp_path):
    base = ["--projects-dir", str(tmp_path)]
    for bad in (["--days", "0"], ["--survive-days", "-1"], ["--repo", "../x"],
                ["--land-branch", "-x"], ["--land-branch", "a..b"],
                ["--land-branch", "a;b"], ["--ops-pattern", "("],
                ["--ops-pattern", ""]):
        with pytest.raises(SystemExit):
            up.parse_args(base + bad)
    with pytest.raises(SystemExit):
        up.parse_args(["--projects-dir", str(tmp_path / "missing")])
    assert up.parse_args(base + ["--land-branch", "release/*", "--ops-pattern", "my-tool"])
