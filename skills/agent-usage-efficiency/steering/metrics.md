# Metrics and the research behind them

## Contents

- Why the profile has five layers
- Spend
- Surviving output
- Waste
- Communication
- Quality and cost to others
- What the script cannot see
- About the citations

## Why the profile has five layers

Raw token counts mislead in three ways:

- **Run-to-run variance is huge.** On the same task, agent token use varied by up to
  30x, input tokens dominated cost, and runs that used more tokens were not more
  accurate ([arXiv:2604.22750v3](https://arxiv.org/abs/2604.22750v3)).
- **Much of the input is dead weight.** AgentDiet found 40–60% of agent input tokens
  were waste the agent could drop
  ([doi:10.1145/3797084](https://doi.org/10.1145/3797084)).
- **Productivity is many-dimensional.** The SPACE framework argues no single metric
  captures developer productivity
  ([doi:10.1145/3454122.3454124](https://doi.org/10.1145/3454122.3454124)). A
  systematic review found 187 scattered measures, with gains stronger in self-reports
  than in objective data
  ([doi:10.1145/3832783.3834386](https://doi.org/10.1145/3832783.3834386)).

So the profile starts from spend (activity), divides by work that landed
(performance), isolates spend that produced nothing (waste), measures how much the
person had to say to get there (communication), and names what the logs cannot
measure (quality and cost to others). The five-layer split is this skill's synthesis,
not a published framework.

## Spend

| Metric | How it is computed |
|---|---|
| Raw tokens by kind | Sum of `usage` per API request, deduplicated by `requestId` |
| Cost share by kind | Each kind weighted by its price relative to plain input: output 5x, 5-minute cache write 1.25x, 1-hour cache write 2x, cache read 0.1x (Anthropic's price structure for Claude models) |
| Cost share by model | The same weighting, grouped by `message.model` |
| Active hours | Wall-clock minutes with main-session activity (gaps of 5 minutes or less filled), counted once however many sessions ran |
| Context per request | Input + cache write + cache read for each request; median and p90 |
| Parallel minutes | Share of active minutes in which two or more main sessions were active |
| Subagent share | Cost-weighted tokens from `subagents/` logs or `isSidechain` entries |
| Cost share by activity | Each request's cost-weighted tokens, by what its tool calls did (below) |

Cache reads usually make up over 90% of raw tokens and about half of the cost. A long
context re-read on every turn is the usual driver: the AgentDiet finding above.

### Activity

Each API request is classified by its tool calls, matched against tool names and
Bash command names and never printed. A request with several tool calls takes the
first match in the order `edit`, `ops`, `test`, `run`, `git`, `subagent`, `read`. A
command counts only at the start of a command or after `;`, `&`, `|`, `(`, or `$(`,
optionally after `sudo`, `env`, `time`, `exec`, `command` or `VAR=value`, so `echo docker` is not ops. A
request with no tool call takes the activity of the last request in the same log
with one, or `chat` if there is none yet. `subagent` counts only the requests that
launch subagents; the subagents' own requests are classified by what they do, and
their total is the subagent share above.

`ops` is environment upkeep: container tools (`podman`, `docker`, `kubectl`,
`helm`), cloud sign-in and credentials (`aws sso|sts|configure|login`, `aws-vault`,
`gcloud auth|config`, `az login|account`), package installs (`brew`, `apt`,
`pip install`, `uv sync|pip|venv|lock`, `npm install|ci`, `pnpm install`,
`yarn install`, `poetry install`), stuck processes and ports (`kill`, `pkill`,
`lsof`, `launchctl`, `systemctl`), `ssh-add`, `git lfs`, and `make` targets named
like setup (`docker`, `up`, `down`, `setup`, `install`, `clean`, `login`).
`--ops-pattern REGEX` adds a team's own tools. Command names are a proxy: a
`docker` call while debugging a feature counts as ops, and a fix made through a
team script counts as `run` unless `--ops-pattern` names it.

## Surviving output

Each log file is cut into **episodes**. An episode ends when work lands:

- the first time a PR number appears in that log (`pr-link` entries), if
  `(#N)` or `Merge pull request #N` is on the default branch now. The PR is looked up
  in the repository its `prRepository` names (matched against each local
  repository's `origin` URL), not blindly in the working directory's. The episode
  right after it counts as landed while it ends before that PR merged (review fixes);
- or, when the agent ran `git commit`, `git merge`, `git push`, `gh pr create` or
  `gh pr merge` in that episode, a commit by the local `git config user.email` on the
  default branch during it (or within an hour after);
- or, once the episode is closed, a commit by that user on the default branch,
  between the episode's start and `--survive-days` after its end, that changed any
  tracked file the episode edited (`landed_later_episodes`). It catches work
  committed by hand or from another session. It can also credit an unrelated later
  change to the same file.

A PR link closes its episode as landed even when that episode made no edits itself.
The main session often only opens the PR for edits its subagents made, and those
subagent episodes take their outcome from it.

A session's subagent logs (`<session>/subagents/*.jsonl`) are judged with it: a
subagent episode that did not land on its own takes the outcome of the parent episode
it ran in, since the parent usually commits the subagent's edits. A working directory
that no longer exists (a removed worktree) is resolved through its nearest existing
parent folder.

Model names that are not plain identifiers are reported as `other`, and repository
folder names that are not plain are reported as `(other)`, so nothing unexpected from
a log reaches the output. `<synthetic>` entries (generated locally, not API requests)
are left out.

The default branch is `origin/HEAD`'s target, else `main`, `master` or
`init.defaultBranch`, checked both locally and as last fetched. A repository with
none of these is `unjudged`, never waste.

`--land-branch GLOB` (repeatable) replaces the default branch with every local and
last-fetched branch that matches (`git for-each-ref`, where `*` does not cross `/`),
for repositories that merge into release branches. A repository with no matching
branch falls back to its default branch. A PR found on several matching branches
takes its latest merge time. The script never fetches. Run `git fetch`
first so recent merges count.

## Waste

An episode that edited files (Edit, Write, MultiEdit, NotebookEdit, or a landing
command in Bash) and landed nothing, once older than `--survive-days`, is **not
landed**. It gets one label from the paths the agent edited: the first rule below
that any edited path matches, checked in this order:

| Label | Rule |
|---|---|
| `unmerged-branch` | A file inside the repository that git does not ignore, changed by the user's own commit on a local or fetched branch other than the landing branch, between the episode's start and `--survive-days` after its end |
| `abandoned-code` | A file inside the repository that `git check-ignore` does not ignore (tracked, or new), with no such commit |
| `untracked-output` | A file inside the repository that git ignores |
| `other-repo` | A file outside the repository, the agent's folders and the temp folders |
| `agent-memory` | A file under the agent's folders: its config folder (`CLAUDE_CONFIG_DIR`, else `~/.claude`) and `--projects-dir` |
| `scratch` | A file under the system temp folders |
| `git-only` | No edited file paths; the episode only ran landing commands |

`waste_ratio_pct` counts `unmerged-branch`, `abandoned-code` and reverted PRs. A
proof of concept on a branch is `unmerged-branch`: it is counted as waste because the
logs cannot tell a deliberate experiment from dropped work, so ask the user. Commits
on a deleted branch cannot be found, so that work shows as `abandoned-code`. It is also reported as
a share of judged edit work only (landed + not landed + reverted). `not_landed_pct`
and `not_landed_by_label_pct` show all not-landed work. File paths are used only for
these git checks and are never printed. Edits made through Bash (other than landing
commands) have no path, so they cannot be labelled.

Not counted as waste:

- every label except `unmerged-branch` and `abandoned-code`;
- `pending`: open episodes younger than `--survive-days`;
- `read-only`: episodes with no edits. Research and planning legitimately produce no
  code;
- `unjudged`: a repository with no default branch the script could find;
- `no repo`: work outside a git repository, which the script cannot judge.

Supporting signals (counts over the whole window): tool error rate, rejected tool
calls (every rejection, including auto-mode checks, permission rules and hooks; in
practice most are automatic, so read `rejections_by_person` for the person's own),
retry loops (3+ consecutive failed tool results) and user interruptions.
A study of agent trajectories found that bad action patterns separate failed runs
from successful ones ([doi:10.1109/ase63991.2025.00234](https://doi.org/10.1109/ase63991.2025.00234)).

## Communication

The person's side of the conversation is a cost too: every prompt is attention spent
steering. These metrics measure it from the log's structure, never from its text.

**What counts as a prompt.** A main-session user entry whose `origin.kind` is
`human`. Tool results, interruption markers, injected reminders (`isMeta`),
compaction summaries, task notifications and other agents' messages (`origin.kind`
`peer`) are not prompts. Older logs without `origin` count only entries that start
with plain text. Subagent logs hold no prompts: their brief comes from the parent.
Only each prompt's length is read.

| Metric | How it is computed |
|---|---|
| `human_prompts` | Prompts in the window |
| `prompt_chars_median` | Median prompt length in characters |
| `prompts_per_landed_episode` | Mean prompts over landed main-session episodes that had at least one |
| `one_prompt_landed_pct` | Share of those episodes that took exactly one prompt |
| `follow_up_prompt_pct` | Share of prompts sent after the agent had already edited a file in the same episode (a file-edit tool; a commit or push alone doesn't count) |
| `redirect_prompt_pct` | Share of prompts that are the next one after an interruption or after the person rejected a tool call |
| `prompts_on_waste_pct` | Share of prompts in episodes labelled `unmerged-branch` or `abandoned-code`, or reverted |
| `tool_calls_per_prompt` | All tool calls, subagents included, divided by prompts |
| `interruptions_per_100_prompts`, `rejections_by_person` | Hard stops; a rejection counts only when its `permissionDecision.source` starts with `user` |
| `agent_questions_per_100_prompts`, `plan_reviews` | Calls to the agent's ask-the-user tool and its plan-approval tool |

An episode ends when work lands, so a prompt after a landing starts the next
episode's count.

**What the research says.**

- **Pushback is common and agents rarely ask.** In SWE-chat, about 6,000 real
  sessions (mostly Claude Code, early 2026), users pushed back in about 39% of turns
  and interrupted in 3–6%, while agents asked a clarifying question in only 1–3%
  ([arXiv:2604.20779v1](https://arxiv.org/abs/2604.20779v1)). Its pushback labels came
  from a model reading the text, which this skill does not do, so `follow_up_prompt_pct`
  is a broader, text-free proxy and the two numbers are not directly comparable.
- **Misalignment costs effort, and the person fixes it.** In 20,574 sessions, 90.5% of
  misalignment episodes cost effort and trust rather than damage, and 91.5% of visible
  resolutions needed the developer to correct the agent explicitly
  ([arXiv:2605.29442v2](https://arxiv.org/abs/2605.29442v2)).
- **Asking helps on unclear requests, but agents don't ask unprompted.** On
  underspecified software tasks, letting the agent ask raised performance by up to 74%
  over non-interactive runs, yet models defaulted to not asking and struggled to tell
  unclear requests from clear ones ([arXiv:2502.13069v3](https://arxiv.org/abs/2502.13069v3)).
- **Coding agents are used mostly to delegate.** Anthropic's Economic Index classed 79%
  of Claude Code conversations as automation rather than augmentation, with 43.8%
  directive (one instruction, the agent completes it). Feedback loops, in which the
  person relays results such as error messages back, still needed the person's input
  ([Anthropic, 2025](https://www.anthropic.com/research/impact-software-development)).
  `one_prompt_landed_pct` is the directive share of landed work, measured locally.

Low prompts per landed change is the goal only alongside low waste. Few prompts on
work that never lands is under-steering, not efficiency.

## Quality and cost to others

Only `reverted_pct` comes from the data. The rest needs the user:

- **Review burden.** A survey of 415 practitioners found speed gains offset by review
  and verification load ([doi:10.1145/3803437.3806710](https://doi.org/10.1145/3803437.3806710)).
- **CI discipline.** In a study of agent pull requests, less-involved project members
  merged agent changes without CI
  ([doi:10.1145/3793302.3793377](https://doi.org/10.1145/3793302.3793377)).
- **How people steer.** 58% of developers' intervention effort on agent pull requests
  went to guiding the agent, and intervening took more effort than on human pull
  requests ([doi:10.1145/3793302.3793586](https://doi.org/10.1145/3793302.3793586)). A
  field study of 13 and survey of 99 developers found professionals actively control
  agents rather than "vibe coding" ([arXiv:2512.14012v2](https://arxiv.org/abs/2512.14012v2)).
- **Perception.** In a randomized trial of 16 developers on 246 tasks with early-2025
  tools, developers felt 20% faster and were measured 19% slower
  ([arXiv:2507.09089v2](https://arxiv.org/abs/2507.09089v2)).

## What the script cannot see

- Whether landed work was valuable, or was rewritten a week later.
- Edits made by Bash commands other than the landing commands above.
- PRs whose repository has no local clone.
- PRs that landed under a squash subject without `(#N)`.
- Which of two parallel sessions in one repository made a commit.
- Work in other agents or IDE assistants.
- Whether a follow-up prompt corrected the agent or asked for something new, and how
  clear a prompt was. Both need the text, which the script never reads.
- Steering done outside the session: review comments, chat messages, edits by hand.

State these limits whenever the numbers drive a conclusion.

## About the citations

The sources are cited inline above. All were accessed 2026-12-03, from the abstracts
only, except the communication sources, accessed 2026-12-04 from the abstract or
results pages. `arXiv` identifiers are version-pinned; six of the cited works are
preprints.
