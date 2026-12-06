# Agent Skills

Skills for [Claude Code](https://code.claude.com/docs/en/skills) and other agents that
read `SKILL.md` folders, shared from the private library I use across my own projects.
Each skill here stands on its own: no references to my repositories, no accounts or
API keys required unless the skill says so.

## Skills

| Skill | What it does |
|---|---|
| [audio-briefing](skills/audio-briefing/SKILL.md) | Turns a task list, news digest, report or meeting notes into a short spoken briefing and an MP3, with every sentence checked against the source. Runs locally: macOS voices (including the downloadable Premium ones) or Kokoro, no API key. |
| [agent-usage-efficiency](skills/agent-usage-efficiency/SKILL.md) | Profiles how efficiently you use Claude Code from your own local session logs and git history: where the tokens go, how much of that spend ended in work that landed, what never landed, and how much steering each landed change took, with coaching notes backed by published research. Read-only, standard library only; it prints totals and percentages, never prompt or response text. |

## Install

Copy a skill's folder into your project's `.claude/skills/` (for one repo) or into
`~/.claude/skills/` (for every project):

    git clone https://github.com/ARON-HACK/Agent-Skills
    mkdir -p your-project/.claude/skills
    cp -R Agent-Skills/skills/<name> your-project/.claude/skills/

Claude Code picks the skill up from its description; you can also call it by name,
for example `/<name>`.

## Better voices on a Mac

audio-briefing can use any voice installed on macOS. The default ones sound robotic,
but Apple offers much better voices as free downloads: System Settings → Accessibility
→ Spoken Content → System voice → Manage Voices, then pick one marked Premium or
Enhanced. `say -v '?'` lists what is installed. Ask for it with
`--engine say --voice "Ava (Premium)"`, or set it once in a `PROJECT.md` (below).
Without `--engine say`, English goes to Kokoro whenever Kokoro is set up.

Kokoro is optional. Its one-time `setup` (run only when you pass `--yes`) creates a
separate Python virtualenv, installs 16 pinned packages and downloads about 350 MB of
model files, checked against sha256 hashes. It is tested on Apple silicon with
macOS 14 or later. Some of those packages (phonemizer, espeak-ng) are GPL-3.0; they are
installed into your virtualenv, not distributed with this repository.

## Project-local rules

Every skill starts by telling the agent to read a `PROJECT.md` beside its `SKILL.md`
if one exists. Put your own rules for that skill there (default language, output
folder, voice, sources) instead of editing `SKILL.md`, so you can update the skill
later by copying the folder again without losing your changes.

## License

MIT. See [LICENSE](LICENSE).
