# Combo Creation Skill Design Notes

## Motivation and Scope

`agent-auto-battle-config` documents low-level native Auto Battle YAML operations, state expressions, and `.sample.yml` / `.merged.yml` template syntax, while `zzz-od-dev-character` covers onboarding `AgentEnum` portraits and pixel gauges. Neither skill teaches an agent how to go from a Zenless Zone Zero team's combat kits to a working, deadlock-free PlayCover rotation.

`zzz-od-dev-combo-creation` provides that end-to-end authoring workflow: collecting lineup and platform constraints, checking detectable signals via the headless CLI, recording verifiable kit mechanics in `docs/game/mechanics/`, expressing the rotation in `config/combo_teams/*.combo.yml`, running offline validation and multi-step simulation, and auditing `OD_PLAYCOVER_TRACE=1` traces when live runs occur.

## Placement and Fork Discovery

Following `zzz-od-dev-skill-guide` and `AGENTS.local.md`:

- The canonical project skill lives in `skills/zzz-od-dev-combo-creation/` (`SKILL.md` and `design.md`), written in English per the owner's open-source repository rule.
- An identical English copy is tracked in `.agents/skills/zzz-od-dev-combo-creation/`, with tracked relative symlinks in `.claude/skills/zzz-od-dev-combo-creation` and `.codex/skills/zzz-od-dev-combo-creation` so Claude Code, Codex, Cursor, and Devin all discover the same workflow.

## Separation of Method, Schema, and Game Mechanics

- **Method in `SKILL.md`**: `SKILL.md` states the step-by-step decision procedure, observable pass criteria, and general combat-automation safeguards (attempt-flag deadlock recovery, hold protection, prompt windows, bounded flag ages) without hardcoding Python function names, line numbers, or Remielle-specific state strings.
- **Schema and CLI flags in `docs/develop/zzz/combo_agent_first.md`**: exact YAML field tables and generator mappings evolve alongside the combo editor package and stay in one development document referenced from `SKILL.md`.
- **Character facts in `docs/game/mechanics/`**: gauge caps, hold durations, Mindscape effects, and HUD recognition caveats belong in `docs/game/` so future combo revisions and other agents reuse verified game knowledge instead of re-deriving kits from code.

## Why Live Trace Checks Require Post-Input HUD Evidence

Live verification and offline replay of the Remielle M2 - Phoenix - Velina preset showed four recurring failure modes that naive single-frame rules miss:

1. Virtual HID can acknowledge a click or press while the game ignores it during hitstun, animation lock, or an expiring Chain selector, leaving a naive `per_visit` flag set forever.
2. An unprotected priority-50 dodge scene preempts a priority-10 routine hold mid-charge and releases the touch before the charged finisher fires.
3. If Chain (priority 100) interrupts a hold before its trailing `清除状态` runs, an unbounded hold marker would mute dodging for the rest of combat unless bounded by `max_marker_age` (`3.0` s).
4. Single-frame `0` or low-gauge readings on connected-blob pip counters (`COLOR_RANGE_CONNECT`) or reserve bars can appear briefly during screen flashes while pips remain stocked; zero/low-gauge stance shifts, depletion swaps, and rearms use opt-in two-sample confirmation (`confirm_seconds: 0.5`) so transient flicker never triggers an irreversible move prematurely.

`SKILL.md` encodes those lessons as mandatory authoring and simulation checks, keeps `generate` outputs strictly on fresh staging files outside `config/auto_battle/` so managed presets update only via `install`, and requires post-input HUD transition evidence before claiming live combo success.
