# Communication coaching

## Contents

- How to give a recommendation
- Signal to recommendation
- 1. Write a first prompt that carries what the agent can't see
- 2. Let the agent interview you when the goal is unclear
- 3. Give the agent a check it can run
- 4. Steer in the first minute, and reset after two failed corrections
- 5. Invite questions
- 6. Move repeated instructions out of the chat
- Advice not to give
- Checking that a change worked

## How to give a recommendation

Pick at most three, each tied to one of the person's numbers. For each one, give:

1. **The number** that triggered it, and the signal row below.
2. **What to do differently**, in one or two sentences.
3. **A before-and-after prompt.** Use a neutral, invented example, never one of the
   person's own prompts: the skill never reads prompt text.
4. **The number to watch** on the next run, and which way it should move.

These are inferences from counts, not a reading of what the person wrote. Say so, and
ask before assuming a cause: a high follow-up share can mean unclear first prompts, or
deliberate step-by-step work. Ask which.

## Signal to recommendation

| Signal | Start with |
|---|---|
| Low `one_prompt_landed_pct` with high `follow_up_prompt_pct` | 1, then 3 |
| High follow-ups and high `redirect_prompt_pct` on new features | 2 |
| High follow-ups together with high tool errors or retry loops | 3 |
| High `redirect_prompt_pct` or high `prompts_on_waste_pct` | 4 |
| High follow-ups, `agent_questions_per_100_prompts` near zero | 5 |
| The person says they repeat the same instructions across sessions | 6 |
| Low prompts per landed change, many tool calls per prompt, low waste | None; say the pattern is working |

## 1. Write a first prompt that carries what the agent can't see

The agent reads the repository well. What it can't read is the symptom the person saw,
a decision made elsewhere, a preference between two reasonable approaches, how much
scope is wanted, and what "done" looks like. A first prompt that names these usually
saves a round of corrections
([Claude Code best practices](https://code.claude.com/docs/en/best-practices)).

A shape that works:

- **Goal:** the outcome, not the steps.
- **What it can't see:** the symptom, the file or area, the decision or preference.
- **Scope:** the smallest change, or the full version with edge cases ("be ambitious"
  tells the agent the fuller version is wanted).
- **Done when:** a check it can run (recommendation 3).

| Instead of | Try |
|---|---|
| "the export is broken" | "CSV export drops rows whose name contains a comma. It's in the export module. Add a failing test with such a row, then fix it. Done when the export tests pass." |
| "add dark mode" | "Add dark mode to the settings page only, using the existing color tokens. No new dependencies. Show me a screenshot of both themes when done." |

Hand over material instead of describing it: reference the file, paste the screenshot,
pipe in the error output.

A vague prompt is fine for exploring ("what would you improve here?"). Expect more
follow-ups then, and don't count them against the person.

## 2. Let the agent interview you when the goal is unclear

When the person doesn't yet know what they want, writing a precise prompt is the wrong
ask. Have the agent ask instead, then build from what it wrote down:

> "I want to add rate limiting to the public API but haven't decided the details.
> Interview me until you could write the spec, then save it as a spec file."

Then start a fresh session that builds from the spec, so the build begins with a clean
context and a written definition of done
([Claude Code best practices](https://code.claude.com/docs/en/best-practices)).

## 3. Give the agent a check it can run

An agent without a pass-or-fail check stops when the work *looks* done, and the person
becomes the test suite, reporting each failure in a follow-up. Name a check in the
prompt ("run the auth tests and keep going until they pass"), or make it stricter with a
goal condition or a stop hook. Ask for evidence: the command and its output, or the
screenshot, not just "tests pass"
([Claude Code best practices](https://code.claude.com/docs/en/best-practices)).

If the repository has a test or build command, putting it in the project's agent
instructions file means every session knows it.

## 4. Steer in the first minute, and reset after two failed corrections

Most misalignment costs effort rather than damage, and the person fixes it with an
explicit correction ([arXiv:2605.29442v2](https://arxiv.org/abs/2605.29442v2)). The
cheapest correction is the earliest:

- Watch the first minute. Press `Esc` as soon as the agent heads the wrong way; work so
  far is kept.
- Use `/rewind` to roll back code or conversation to an earlier prompt, which also makes
  trying the bolder approach first low-risk.
- After two failed corrections of the same thing, run `/clear` and write one new prompt
  that folds in what was learned. A third correction adds to a conversation that already
  holds two failed attempts.
- For larger work, ask for a plan before edits and approve it, so a wrong direction
  costs a plan rather than a diff.

([Claude Code best practices](https://code.claude.com/docs/en/best-practices))

## 5. Invite questions

Agents rarely ask unprompted: in real sessions they asked a clarifying question in about
1–3% of turns ([arXiv:2604.20779v1](https://arxiv.org/abs/2604.20779v1)). On unclear
tasks, letting them ask improved results by up to 74%, but models defaulted to not
asking ([arXiv:2502.13069v3](https://arxiv.org/abs/2502.13069v3)). So say it:

> "If anything about the expected behavior is ambiguous, ask me before editing."

More questions isn't automatically better: a question costs the person attention too.
The aim is a question where it saves a correction later.

## 6. Move repeated instructions out of the chat

The logs can't show repetition, since that needs the text. Ask the person whether they
retype the same instructions. If they do, the instruction belongs somewhere durable:

- facts the agent can't find in the repository → the project's agent instructions file,
  kept short;
- a procedure → a skill;
- a rule that must never bend → a hook or a permission rule.

([Claude Code best practices](https://code.claude.com/docs/en/best-practices))

## Advice not to give

These were once common and are now outdated
([Claude Code best practices](https://code.claude.com/docs/en/best-practices)):

- **ALL CAPS or IMPORTANT** on instructions. Current models follow plain wording, and
  emphasis makes them over-apply the rule.
- **"Think hard" or "be thorough"** as a way to raise effort. Effort is a setting; the
  phrases only nudge within it.
- **"Keep going, don't be lazy."** This invites over-work. A check to pass is the fix.

One more, this skill's own view rather than the page's:

- **"Write longer prompts."** Length is not the goal; `prompt_chars_median` is context
  only. A short prompt that names the check beats a long one that doesn't.

## Checking that a change worked

Suggest a small experiment rather than a resolution: for the next two weeks, apply one
recommendation to new tasks, then re-run the profile on similar work. Compare
`one_prompt_landed_pct`, `follow_up_prompt_pct` and `redirect_prompt_pct`, and check that
the waste ratio did not rise. Fewer prompts on work that doesn't land is
under-steering, not progress. People feel faster with AI more reliably than they
measure faster ([arXiv:2507.09089v2](https://arxiv.org/abs/2507.09089v2)), so trust the
re-run over the impression.
