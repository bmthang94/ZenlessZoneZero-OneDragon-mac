---
name: zzz-od-dev-combo-creation
description: Use when creating, revising, or verifying an OneDragon Auto Battle combo for a Zenless Zone Zero team from character kits or rotation requirements, before writing YAML rules or testing in game.
metadata:
  version: "1.0.0"
---

# Creating an Auto Battle Combo for a New Team

## When to use it

Trigger this skill whenever asked to build, adapt, or review a team Auto Battle preset from character descriptions, Mindscape requirements, or rotation goals.

- Use `agent-auto-battle-config` only when editing low-level native YAML syntax or shared templates directly.
- Use `zzz-od-dev-character` first if any team member or required HUD gauge is absent from `AgentEnum`.
- Use `zzz-od-dev-debug-automation` when diagnosing a live failure whose boundary is not yet known.

Read [design.md](design.md) for why this workflow separates game mechanics, declarative team descriptions, and trace verification. Read [docs/develop/zzz/combo_agent_first.md](../../docs/develop/zzz/combo_agent_first.md) for exact schema fields and CLI flags.

## 1. Collect team inputs before researching or writing YAML

Confirm four inputs from the request or repository context before authoring rules:

1. **Ordered lineup (1 to 3 agents)** and slot order (`slot 1 -> slot 2 -> slot 3 -> slot 1`), because PlayCover touch swaps advance strictly to `Next` (`后台-1`) unless driven by a targeted Quick Assist or Chain prompt.
2. **Mindscape / Constellation and W-Engine assumptions** that alter starting resources, cap sizes, free follow-ups, or stance entry locks.
3. **Target platform**: PlayCover macOS touch UI (default on this fork; requires `validate_touch_preset` compatibility) or desktop keyboard/controller.
4. **Rotation intent and test boundary**: default spend-everything-then-swap vs specialized burst windows, and whether work stops at offline simulation or includes an authorized live run.

## 2. Inspect detectable signals for the lineup

Run the headless CLI to list every state the runtime can actually observe for the team:

```shell
uv run --project . --no-sync python -m zzz_od.application.battle_assistant.combo_editor signals --team <agent_1>,<agent_2>,<agent_3> --json
```

Check three things in the output:

- Every team member resolves to a registered `agent_id` and Chinese `agent_name`.
- Each resource gauge required by the team's kit appears under `resource_states` with its `kind` and `nominal_detector_range` (`0..<max_length>` for `length` bars, `0..1` for `exist` checks, and `0..?` for `count` pip detectors whose true stack cap must come from the character kit rather than pixel area thresholds). If a core resource gauge is missing from `src/zzz_od/game_data/agent.py`, record that observability gap explicitly; either express the rotation with observable `special_ready` / `ultimate_ready` / energy signals or onboard the gauge with `zzz-od-dev-character` before referencing it.
- Check whether PlayCover prompt templates (`avatar_chain_*` and `avatar_quick_*`) exist under `assets/template/battle/` for every skin/variant of the team.

## 3. Research character kits and record facts under `docs/game`

Check `docs/game/mechanics/` and `docs/game/gameplay/combat.md` for existing documentation on the team's agents. When kit mechanics are missing or incomplete, research published kit sources and record pure game facts in `docs/game/mechanics/<team_or_agent>.md`:

1. **Resources and caps**: exact gauge or stack names, numeric caps, how each move builds or consumes them, and whether HUD detection measures discrete pips or bar pixel percentage (`0..max_length` may differ from in-game tooltip numbers).
2. **Action forms and durations**: tap vs continuous hold duration required to reach the finisher, multi-stage EX follow-up windows, and animation lockouts.
3. **Swap and prompt interactions**: which moves open a forward or reverse Quick Assist prompt, whether any stance blocks switching or re-entry until spent, and Chain Attack priorities.
4. **Observability limits and sources**: list every kit state the HUD cannot see (such as internal buff timers or off-field anomaly ICDs) and cite primary or community kit references. Update `appears_in` on `docs/game/screens/战斗画面.md` when adding a new mechanics document with `involves_screens: [战斗画面]`.

Keep automation flags, handler trees, and CLI details out of `docs/game/`.

## 4. Author the declarative team description

Create `config/combo_teams/<team_slug>.combo.yml` following the schema in `docs/develop/zzz/combo_agent_first.md`:

1. **Order per-agent moves from highest-value spend to builders**:
   - `Ultimate` (gated on readiness and non-overcapping resource bounds, throttled by `cooldown` or `per_visit`).
   - **Resource-spending finishers and charged holds** (with `hold` seconds, `per_visit: 1`, and `verify_spend` when a dropped input would leave the resource unspent).
   - **EX Special builders or multi-stage specials** (using `per_visit` and `min_interval` where two taps share the same readiness signal, or distinct gauge ranges where stages advance a bar).
   - **`basic_fallback`** at the bottom so combat never idles when energy and resources are empty.
2. **Define `swap_in` from actionable readiness**: allow teammates to rotate in via `Next`, Quick Assist, or yellow-flash parry only when they hold Ultimate, Special readiness, or a spendable resource threshold.
3. **Apply the four combat safety rules**:
   - **Prevent attempt-flag deadlocks**: pair resource-consuming `per_visit: 1` moves with `verify_spend` (`retry_after: 4.0`) so a swallowed or interrupted input clears the attempt flag when HUD evidence shows the resource never dropped. Use `exit_handoff` on stance-shift finishers so attempt and completion are tracked separately and interrupted holds retry once.
   - **Protect charged holds**: keep `hold_protection` enabled (`min_seconds: 1.0`, `max_marker_age: 3.0`) so flash dodges wait for charged holds to release instead of cancelling the finisher.
   - **Guard prompt windows**: attach `assist_window` (`seconds: 3.0`) to holds that trigger a Quick Assist handoff so completion is marked only after press release and routine swaps/dodges wait for the prompt window before running fallback recovery.
   - **Keep flag ages bounded**: rely on bounded `anti_stall.swap_retry_seconds` (`3.0` s) and `hold_protection.max_marker_age` (`3.0` s); never block an agent or dodge scene indefinitely on an unconfirmed swap or hold flag.

## 5. Generate, validate, and simulate offline

Run generation into a fresh staging file outside `config/auto_battle/` (`generate` refuses existing files, symlinks, same-file inputs, and managed `config/auto_battle/` paths so installed presets are only modified via `install`):

```shell
uv run --project . --no-sync python -m zzz_od.application.battle_assistant.combo_editor generate config/combo_teams/<team_slug>.combo.yml -o .debug/temp/<team_slug>.yml --json
uv run --project . --no-sync python -m zzz_od.application.battle_assistant.combo_editor validate .debug/temp/<team_slug>.yml --json
```

Both `validate_preset` and `validate_touch_preset` must pass with zero errors before simulation. Never weaken a validator to make a rejected action pass; fix the description to use PlayCover-safe `Next` swaps and targeted prompts, or report the exact validator message if a genuine runtime capability is missing.

Run multi-step `simulate` scenarios covering at least five cases:

1. **Primary spend sequence** for each agent (Ultimate, charged resource spend, staged EX).
2. **Exhausted visit transition**: once an agent's spend moves are attempted or out of resources, verify it either requests `Next` to a ready `后台-1` teammate or falls back to `Basic`.
3. **Charged hold vs flash**: verify `闪避识别-黄光` / `闪避识别-红光` matches Dodge when idle, and does **not** match while `自定义-Hold in progress` is fresh (`<= 3.0` s), then matches again after `3.5` s expiry.
4. **Prompt scenes**: verify Chain (`按键可用-连携技`) and Quick Assist (`按键可用-快速支援`) select the intended `prompt_agent` on fresh observations and reject stale gauges (`> 0.45` s).
5. **Stall recovery**: advance simulation time past `retry_after` (`4.0` s) with the resource still present and verify the retry rule clears the attempt flag and re-selects the spend move.

When authorized to install locally, publish with `install .debug/temp/<team_slug>.yml --name "<Preset Name>"` (adding `--replace` only when intentionally updating an existing plain preset with an automatic `.debug/combo_backups/` backup).

## 6. Verify live traces when a live test is authorized

Offline simulation proves rule routing on synthetic snapshots; it does **not** prove live HUD calibration or game acceptance of inputs. When a live run with `OD_PLAYCOVER_TRACE=1` is available, inspect it with:

```shell
uv run --project . --no-sync python -m zzz_od.application.battle_assistant.combo_editor replay <trace-log-path> --preset config/combo_teams/<team_slug>.combo.yml --json
```

Check five boundaries in the replay output:

1. **`stall_windows`**: any combat gap `>= 5.0` s with `hud_observed` frames and no `rule_matched` or acknowledged input indicates a predicate deadlock or unrecoverable flag.
2. **Input outcome vs HUD confirmation**: check `inputs` (`acknowledged: true`, `duration_ms` matching configured hold duration) **and** confirm on subsequent `hud_observed` samples that the front agent changed or the resource gauge actually dropped. Controller acknowledgement proves virtual HID delivery, not game state transition.
3. **`prompt_rejection_counts`**: frequent `stale_team`, `no_matching_branch`, or `cursor_mismatch` entries point to HUD refresh latency or overly narrow prompt conditions.
4. **`dodge_blocking_guard_counts`**: verify `hold_marker_active` blocks flashes only during real holds and does not persist across unrelated ticks.
5. **`missing_trace_signals`**: note any preset signals not emitted by `OD_PLAYCOVER_TRACE=1` before drawing conclusions from `preset_replay` mismatches.
