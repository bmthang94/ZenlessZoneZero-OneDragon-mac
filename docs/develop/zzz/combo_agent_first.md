# Agent-First Combo Tooling

## Goal

Enable an AI agent (or maintainer) to turn a character kit research note and a declarative YAML team description into a validated, simulated, PlayCover-compatible Auto Battle preset without reading or writing bespoke Python generator code.

## Pipeline Overview

```mermaid
flowchart LR
    K["Kit Research (docs/game)"] --> S["CLI: signals --team"]
    S --> D["Team Description (.combo.yml)"]
    D --> G["CLI: generate / validate"]
    G --> P["Native Preset (.yml)"]
    P --> M["CLI: simulate / replay"]
    M --> I["CLI: install --name (--replace)"]
```

## Team Description Format (`schema_version: 1`)

A team description is a UTF-8 YAML mapping with distinct keys. Authors describe **what each agent spends, when each agent enters, and team policies**; the generator synthesizes custom flags, hold markers, shared prompt/dodge scenes, and stall recovery.

### Top-Level Fields

| Field | Type | Description |
|---|---|---|
| `schema_version` | `int` | Fixed at `1`. |
| `name` | `str` | Human-readable preset title (optional). |
| `author`, `version`, `introduction` | `str` | Native preset metadata copied to output. |
| `team` | `list[str]` | Ordered list of 1–3 `AgentEnum` `agent_id` values (`slot 1 -> slot 2 -> slot 3 -> slot 1` for `Next`). |
| `default_freshness` | `float` | Default maximum age in seconds for HUD observations (default `0.45`). |
| `intervals` | `dict[str, float]` | Optional overrides for `check_dodge_interval` (`0.02`), `check_agent_interval` (`0.2`), `check_chain_interval` (`0.2`), `check_quick_interval` (`0.2`), `abnormal_status_interval` (auto-enabled to `1` when abnormal signals are used, else `0`), and `routine_interval` (`0.05`). |
| `dodge_policy` | `dict` | Flash dodge / yellow-parry configuration (`enabled`, `mode`, `flash_max_age`, `post_delay`, `swap_suppress_seconds`). |
| `hold_protection` | `dict` | Charged-hold protection (`enabled`, `min_seconds` default `1.0`, `max_marker_age` default `3.0`). |
| `anti_stall` | `dict` | Bounded recovery timings (`swap_retry_seconds` default `3.0`, `spend_retry_seconds` default `4.0`, `stalled_handoff_seconds` default `8.0`, `missed_chain_recovery` default `true`). |
| `chain_policy` | `dict` | Optional per-front Chain target preference list (`preferences.<agent_id>` entries with `target` and optional `when`). Defaults to team order with unconditional teammate fallback. |
| `quick_assist_policy` | `dict` | Optional targeted Quick Assist rules (`rules` list with `target`, optional `from_front`, `reserve_slot`, `when`, `require_assist_window`, `exclude_assist_window`, `mark_target_requested`). Defaults to accepting fresh prompts for teammates whose `swap_in` condition holds. |
| `opener` | `list[dict]` | Optional one-time encounter entry steps before the main loop. |
| `agents` | `dict[str, dict]` | Per-agent combat specification keyed by `agent_id`. |

### Signal Predicates (`when`, `swap_in`, `verify_spend`)

Conditions use structured clauses so boolean precedence is explicit and every state is checked against `detectable_states`:

- **Single check**: `{signal: "<native_name_or_alias>", min: 90, max: 120, min_age: 0, max_age: 0.45, negate: false}` (`equals: 3` is shorthand for `min: 3, max: 3`).
- **Combinators**: `{all_of: [...]}` (`&`), `{any_of: [...]}` (`|`), and `{not: <clause>}` (`!(...)`), always parenthesized when combined.
- **Aliases**: `<agent_id>.special_ready`, `<agent_id>.ultimate_ready`, `<agent_id>.energy`, `front.energy`, `front.special_ready`, `front.ultimate_ready`, `reserve.<agent_id>`, `reserve_1.<agent_id>`, `reserve_2.<agent_id>`, or any exact Chinese state name reported by `signals --team` (such as `蕾米埃尔-虚曜`).

### Per-Agent Specification (`agents.<agent_id>`)

| Field | Purpose |
|---|---|
| `swap_in` | Condition under which teammates bring this agent in via `Next`, Quick Assist, Chain, or yellow-flash parry. |
| `moves` | Ordered first-match priority list while this agent is confirmed on field. |
| `handoffs` | Optional explicit `Next` exit rules (`target`, `when`, `position: before_moves \| after_spend \| before_fallback`, `phase: always \| before_first_assist \| after_assist_return`, `confirm_seconds`, `require_next_slot: true`). When omitted and `auto_handoff: true` (default), the generator synthesizes `Next` handoffs after spend moves using each teammate's `swap_in` gated on `[后台-1-<Target>, 0, 0.45]`. |
| `basic_fallback` | Automatic lowest-priority Basic attack (`enabled: true`, `repeat: 1`, `post_delay: 0.5`, optional `only_during_rebuild: true` for off-field supports). |

Each entry in `moves` supports:

- `id` / `name`: label used in `debug_name` and generated custom flag names.
- `button`: `basic`, `special`, `ultimate`, or `dodge`.
- `hold`: positive float seconds for a continuous press (`way: "按下", press: <hold>`), or omitted for a tap.
- `repeat`: positive integer for tap sequences (default `1`).
- `post_delay`: post-input wait in seconds.
- `when` / `confirm_seconds`: signal predicate required to start the move, plus optional `confirm_seconds` (for example `0.5`) to synthesize a `Check` / `Confirm` / `Discard` two-sample confirmation triplet when zero- or low-gauge HUD flicker could trigger an irreversible stance shift prematurely.
- `unless_attempted` / `require_observed`: optional intra-visit ordering and teammate-observation guards.
- `cooldown`: float seconds (`![自定义-<flag>, 0, <cooldown>]`).
- `per_visit`: integer limit (`1` or `2+`) per on-field visit, with optional `min_interval` seconds between consecutive uses, `resets_moves`, `rearm_when`, and `follow_up`.
- `protect_hold`: wraps the press in `自定义-Hold in progress` (default `true` when `hold >= hold_protection.min_seconds`).
- `verify_spend`: `{still_present: <predicate>, retry_after: 4.0}` — emits an automatic stall-recovery rule that clears the move's per-visit attempt flag if the resource is still unspent after `retry_after` seconds.
- `assist_window`: `{seconds: 3.0, low_gauge: <predicate>, fallback_target: <agent_id>, reverse_target: <agent_id>, confirm_return_seconds: 0.5, rearm_moves: [...]}` — marks completion only after the hold releases and before settle, confirms reverse-assist return on `reverse_target`, suppresses dodge/routine swaps during the prompt window, and recovers via `Next` or rearms builder moves if the Quick Assist is missed.
- `exit_handoff`: `{target: <agent_id>, retry_interrupted_after: 2.0, stalled_after: 8.0, missed_chain_recovery: true, accept_target_assist: true, contradicted_by: ...}` — tracks attempt and completion separately, reconsiders once if `contradicted_by` resources reappear before handoff, retries once if preempted by Chain, requests `Next` to `target` with bounded suppression, recovers from a missed PlayCover Chain (`after_chain_target`), and re-requests `Next` if still on field after `stalled_after` seconds.

## Mapping to Native Scenes and Automatic Safeguards

The generator compiles every team description into up to four native scenes passing both `validate_preset` and `validate_touch_preset`:

| Scene | Triggers | Priority | Interval | Generated Contents |
|---|---|---|---|---|
| Routine | `[]` | `10` | `0.05` | Optional one-time Opener parent, then one `[前台-<Agent>, 0, 0.45]` parent per team member containing `Observe <Agent>` visit-reset, recovery handlers, prioritized `moves`, `Next` handoffs, and `basic_fallback`. |
| Dodge | `['闪避识别-黄光', '闪避识别-红光']` | `50` | `0.5` | Fresh `[0, 0.3]` flash handler(s) guarded against active holds, assist windows, pending swaps, and prompts. |
| Quick Assist | `['按键可用-快速支援']` | `80` | `0.2` | Targeted `按键-快速支援` (`prompt_agent`) handlers gated on fresh prompt and target readiness. |
| Chain Attack | `['按键可用-连携技']` | `100` | `0.2` | Targeted `按键-连携技-左` / `按键-连携技-右` (`prompt_agent`) handlers for each `(front, target, side)` tuple. |

Safeguards synthesized automatically without author-written flags:

1. **Per-visit reset (`Observe <Agent>`)**: When `<Agent>` is freshly observed on field with the full lineup, sets `自定义-<Agent> observed` and clears teammates' `observed`, `per_visit`, `exit_handoff`, `assist_window`, and swap-retry flags.
2. **Bounded hold protection**: Timed holds `>= min_seconds` are bracketed by `设置状态` / `清除状态` `自定义-Hold in progress`. Because Routine has priority `10` and Dodge has priority `50`, a flash still wakes Dodge during a hold, so the Dodge predicate explicitly checks `![自定义-Hold in progress, 0, 3]`. If Chain (priority `100`) preempts the hold before `清除状态` runs, the `3.0` s max age expires the stale marker automatically.
3. **Bounded swap suppression**: Requesting `Next` sets `自定义-<Target> requested` and suppresses duplicate requests and off-field actions for `swap_retry_seconds` (`3.0` s), never `[0, 999999]`, so a rejected or ignored swap unlocks automatically.
4. **Spend and shift stall recovery**: `verify_spend` clears a move's attempt flag if HUD evidence shows the resource never dropped; `exit_handoff` separates attempt from completion and retries interrupted holds and stalled post-shift swaps.
5. **Basic fallback**: Every agent ends with a low-cadence Basic tap (`![exit_active] & ![swap_pending]`) so combat never idles when skills and swaps are unavailable.

### Design Alternatives Considered

- **Declarative YAML vs Python builder API**: A declarative YAML format was chosen over a Python DSL so agents can inspect, diff, validate, and version-control team descriptions directly through CLI commands without writing code.
- **Single-frame fresh predicates with opt-in `confirm_seconds` debounce**: Positive resource thresholds (`>= 90` bar or `>= 1` pip) evaluate safely on a single fresh frame (`max_age <= 0.45` s), whereas zero- or low-gauge checks (`== 0` pips, `== 0` reserve bar, `<= 60` post-spend bar) can briefly flicker to `0` for one frame during animations. Setting `confirm_seconds: 0.5` on zero/low-gauge moves, handoffs, or rearms synthesizes a `Check` / `Confirm` / `Discard` triplet automatically without manual scratchpad flags.

## Target Behaviour for the Next Rotation Version

The owner's target general rotation model (supported directly by the schema) is:

1. **Spend everything on field, then Basic**: Each on-field agent prioritizes `Ultimate` -> `resource-spending moves` -> `EX Special` (while energy/readiness lasts) -> `Basic attack` fallback.
2. **Resource-driven teammate swap**: Once the current agent has spent its ready actions (or reaches a handoff point), swap to a reserve teammate when that teammate has sufficient Energy / Special ready, Ultimate ready, or a full/threshold resource bar (`swap_in`).
3. **Hold-protected flash dodge**: Dodge on yellow and red flashes (`[0, 0.3]` s), except active charged holds (`自定义-Hold in progress`) take priority over dodging and finish uninterrupted.
4. **Yellow-flash parry (`dodge_policy.mode: parry_yellow_dodge_red`)**: On a fresh yellow flash (`闪避识别-黄光`) outside holds and prompts, parry via `按键-切换角色-下一个` (`Next`) when the `后台-1` teammate can legally swap in, and fall back to `按键-闪避` on red flashes (`闪避识别-红光`) or when no legal swap target is in `后台-1`.

### Live Confirmation Required Before Making Yellow-Parry Default

The following behaviours cannot be proven offline and require live PlayCover verification:

- **Entry-locked `Next` behaviour**: What the game does when `按键-切换角色-下一个` is tapped while the `后台-1` teammate cannot enter (for example Remielle locked in Phase Flow before 3 Refringes or Radiance depletion — whether PlayCover ignores the tap, skips to `后台-2`, or consumes Assist Points).
- **Yellow-flash parry via `Next`**: End-to-end latency from flash appearance through `check_dodge_interval` + capture + virtual HID click, behaviour when Assist Points are `0`, and difference between Defensive Assist and Evasive Assist agents in `后台-1`. Until verified live, `dodge_policy.mode` defaults to `dodge_all` and `parry_yellow_dodge_red` is opt-in.
- **Reserve HUD gauge calibration**: PlayCover's stretched 2:1 -> `1920x1080` HUD normalization is calibrated for Remielle, Phoenix, and Velina; other agents' `state_list` crops and reserve energy/special bars need live frame checks before trusting tight thresholds.
- **Animation settle windows**: Exact post-input `settle` seconds for Ultimates and stance shifts on new agents must be checked in live traces so `Next` neither clips the move nor idles too long.

## CLI Surface

Run without importing Qt (`PySide6` is never loaded):

```shell
uv run --project . --no-sync python -m zzz_od.application.battle_assistant.combo_editor <command> [options]
```

| Command | Purpose |
|---|---|
| `signals --team <id,id,...> [--no-abnormal] [--no-dodge] [--json]` | List team slots, native HUD/prompt/dodge/abnormal state names, detector `kind` (`length` `0..<max_length>`, `exist` `0..1`, `count` `0..?` without treating `connect_cnt` pixel thresholds as stack caps), and description aliases. |
| `validate <file> [--kind auto\|team\|preset] [--no-touch] [--json]` | Validate a `.combo.yml` team description or native `.yml` preset against `validate_preset` and `validate_touch_preset`. |
| `generate <team-file> -o <preset-file> [--no-touch] [--json]` | Compile a team description into a **new** staging preset YAML (`O_CREAT \| O_EXCL`); refuses same-file/alias inputs, existing files, symlinks/dangling symlinks, and any `config/auto_battle/` path so managed updates go through `install`. |
| `simulate <preset> --state <json\|@file\|-> [--events <csv>] [--json]` | Run one or more snapshots through headless `Preview`, returning matched scene, rule, native operations, human labels, and resulting custom flags. |
| `replay <trace-file> [--preset <preset>] [--stall-seconds 5.0] [--json]` | Parse `OD_PLAYCOVER_TRACE=1` logs into rule matches, tri-state input outcomes (`true` / `false` / `null`), hold `press_result` / `release_result` (`held_seconds`), `Next` outcomes (`next_result`), prompt/dodge rejections, `hud_coverage` status/warnings, and stall windows; optionally step `<preset>` across reconstructed HUD, `chain_hud_resumed`, and `prompt_observed` snapshots and report missing trace signals. |
| `install <preset> --name <name> [--replace] [--backup-dir <dir>] [--no-touch] [--json]` | Validate in an isolated child process and publish `<name>.yml` atomically (`0600`), writing a timestamped backup to `.debug/combo_backups/` when `--replace` overwrites an existing plain preset. |

## Known Limits

1. **PlayCover touch routing**: `按键-切换角色-上一个` (Previous), `按键-切换角色` (named switch), untargeted `按键-快速支援`, untargeted Chain actions, and simultaneous multi-touch are rejected by `validate_touch_preset`. Swaps must use `按键-切换角色-下一个` (`Next`) or targeted `PromptAction` (`prompt_agent`).
2. **Offline simulation boundary**: `Preview` evaluates real native `StateCalNode` predicates, scene priorities/intervals, `conditional_step` guards, custom flag writes/clears, and deterministic hold/wait durations, but cannot simulate enemy attacks, actual character animations, gauge generation, or rejected HID clicks.
3. **Trace replay field coverage**: Current `OD_PLAYCOVER_TRACE=1` `hud_observed` events record lineup slots (`front`, `reserves`), `voidflare`, `radiance`, `pyre`, `ascension`, `windbloom`, and Velina's `special_detected` / `special_published`, plus `chain_hud_resumed`, `prompt_observed` targets (`team_observed_at`), and dodge cues. They do **not** yet record non-Remielle/Phoenix/Velina agent gauges, `*-终结技可用`, non-Velina `*-特殊技可用`, `*-能量`, or `目标-异常-*`. `replay` reports `hud_coverage` (`complete`, `partial`, or `no_hud_samples`) with explicit warnings when a trace has zero `hud_observed` samples, `None` gauge frames, or unrecorded preset signals under `missing_trace_signals`.
