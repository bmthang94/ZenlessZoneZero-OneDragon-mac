# Agent-First Combo Tooling

## Goal

Enable an AI agent (or maintainer) to turn a character kit research note and a declarative YAML team description into a validated, simulated, PlayCover-compatible Auto Battle preset without reading or writing bespoke Python generator code.

The opt-in Remielle P3 team description is `config/combo_teams/remielle_p3_rpv_depleted.combo.yml`. Generate it to a separate file and review the result before installing or selecting it.

PlayCover tracing is opt-in with `OD_PLAYCOVER_TRACE=1`. Setting `OD_PLAYCOVER_CHAIN_CAPTURE_DIR` as well can retain local game frames for targeted Chain diagnostics; those frames may contain private UI and are not automatically deleted. The capture buffer limit does not bound total process memory.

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
| `rotation_policy` | `str` | `default` (unchanged legacy handoff generation) or opt-in `ready_reserve` (confirmed ready-reserve rotation; see below). |
| `opener` | `list[dict]` | Optional one-time encounter entry steps before the main loop; see Opener Steps below. |
| `agents` | `dict[str, dict]` | Per-agent combat specification keyed by `agent_id`. |

### Signal Predicates (`when`, `swap_in`, `verify_spend`)

Conditions use structured clauses so boolean precedence is explicit and every state is checked against `detectable_states`:

- **Single check**: `{signal: "<native_name_or_alias>", min: 90, max: 120, min_age: 0, max_age: 0.45, negate: false}` (`equals: 3` is shorthand for `min: 3, max: 3`).
- **Combinators**: `{all_of: [...]}` (`&`), `{any_of: [...]}` (`|`), and `{not: <clause>}` (`!(...)`), always parenthesized when combined.
- **Aliases**: `<agent_id>.special_ready`, `<agent_id>.ultimate_ready`, `<agent_id>.energy`, `front.energy`, `front.special_ready`, `front.ultimate_ready`, `reserve.<agent_id>`, `reserve_1.<agent_id>`, `reserve_2.<agent_id>`, `hud.observed`, or any exact Chinese state name reported by `signals --team` (such as `蕾米埃尔-虚曜`). `hud.observed` (`战斗画面-实测队伍`) is present only for a complete post-input HUD lineup whose count and members match the loaded operator team; it is never set by predicted switches. Partial frames also invalidate reserve-slot evidence that was not freshly observed.

### Per-Agent Specification (`agents.<agent_id>`)

| Field | Purpose |
|---|---|
| `swap_in` | Condition under which teammates bring this agent in via `Next`, Quick Assist, Chain, or yellow-flash parry. |
| `moves` | Ordered first-match priority list while this agent is confirmed on field. |
| `handoffs` | Optional explicit `Next` exit rules (`target`, `when`, `position: before_moves \| after_spend \| before_fallback`, `phase: always \| before_first_assist \| after_assist_return`, `confirm_seconds`, `require_next_slot: true`). When omitted and `auto_handoff: true` (default), the generator synthesizes `Next` handoffs after spend moves using each teammate's `swap_in` gated on `[后台-1-<Target>, 0, 0.45]`. |
| `basic_fallback` | Automatic lowest-priority Basic attack (`enabled: true`, `repeat: 1`, `post_delay: 0.5`, optional `only_during_rebuild: true` for off-field supports). |
| `entry_reset_moves` | Optional list of ordinary `per_visit` move IDs whose attempt/check flags are cleared by the agent's confirmed `Observe` or requested-entry settle handler. Use this for stage builders interrupted by Chain; it rejects cooldown, `assist_window`, `exit_handoff`, unknown, duplicate, and `entry_mode: none` moves. |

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
- `verify_spend`: `{still_present: <predicate>, retry_after: 4.0}` — emits an automatic stall-recovery rule that clears the move's per-visit attempt flag if fresh HUD evidence still matches the declared `still_present` range after `retry_after` seconds. It is valid only on a `per_visit: 1` move and cannot be combined with `exit_handoff`; write multi-stage spends as separate stage-specific `per_visit: 1` moves. The rule only marks retry eligibility: the next ordinary move match performs the actual input. Ordinary moves keep their phase gates; assist-window moves use the dedicated two-clock rule below.
- `assist_window`: `{seconds: 3.0, low_gauge: <predicate>, fallback_target: <agent_id>, reverse_target: <agent_id>, confirm_return_seconds: 0.5, rearm_moves: [...]}` — marks completion only after the hold releases and before settle, confirms reverse-assist return on `reverse_target`, suppresses dodge/routine swaps during the prompt window, and recovers via `Next` or rearms builder moves if the Quick Assist is missed.
- `exit_handoff`: `{target: <agent_id>, retry_interrupted_after: 2.0, stalled_after: 8.0, missed_chain_recovery: true, accept_target_assist: true, contradicted_by: ...}` — tracks attempt and completion separately, reconsiders once if `contradicted_by` resources reappear before handoff, retries once if preempted by Chain, requests `Next` to `target` with bounded suppression, recovers from a missed PlayCover Chain (`after_chain_target`), and re-requests `Next` if still on field after `stalled_after` seconds.

### Assist-Window Spend Verification and Rearm

An `assist_window` move can also declare `verify_spend`. Its recovery rule waits for two independent clocks: at least `retry_after` since the attempt started, and strictly longer than the full `assist_window.seconds` since the input returned. The inclusive native upper bound means exactly `seconds` is still inside the window. The rule then requires the original move condition and fresh positive `still_present` evidence, with no active Quick Assist or Chain. It clears only that move's attempt flag and marks the rebuild/retry state; it does not press a button, dispatch `Next`, confirm an assist, or clear the encounter latch, cooldowns, or unrelated attempts. Omitting the current move's first-cycle gate is intentional so the first failed spend can recover without a previous reverse-assist revisit.

A high gauge reading alone cannot prove a refill: it cannot distinguish an input that never spent the resource from a spend followed by unusually fast rebuilding. `verify_spend` is therefore a conservative retry decision, while `rearm_when` must use evidence of depletion rather than the full spend range. For example, this small valid fragment rearms only after a depleted Windbloom reading is confirmed:

```yaml
rearm_when:
  when:
    signal: "维琳娜-风华"
    min: 0
    max: 60
  assist_ref: velina.eye_of_storm
  confirm_seconds: 0.5
```

`assist_ref` requires the referenced assist window to define `reverse_target`. Its `revisited` evidence is encounter-latched: it proves that the reverse target was confirmed at least once in the encounter, not that every later cycle was confirmed again. Keep this confirmed-return rearm distinct from normal low-gauge recovery after a missed assist, which rebuilds because the gauge stayed low rather than because a refill was proven.

### Opener Steps

`opener` is an ordered one-time setup sequence, not a second copy of the normal rotation. A concise valid shape is shown below; use it for syntax, not as a recommended rotation:

```yaml
opener:
  - name: Confirm opening front
    agent: remielle
    when:
      signal: remielle.on_field
  - name: One-time opening setup
    agent: remielle
    button: special
    hold: 1.0
    post_delay: 0.4
    handoff_next: 1
    when:
      signal: remielle.special_ready
```

Each step accepts `name`, `agent`, optional `when`, optional `button` (`basic`, `special`, `ultimate`, or `dodge`), optional `hold`, `repeat`, `post_delay`, and integer `handoff_next`. Stages run in written order; a stage whose front agent or `when` is unmet is not marked done or permanently skipped, so it can still fire on a later frame when its condition becomes true. Under `rotation_policy: ready_reserve`, the whole Opener parent also requires fresh `hud.observed`, so a predicted or stale team frame cannot advance either stage.

Opener operations do not consume ordinary moves: they do not set the normal move's `per_visit`, cooldown, or `exit_handoff` state. For a resource-triggered Shift, use a single ordered normal move with `exit_handoff` instead of duplicating that move in `opener`; duplication can press the same input in the opener and again in the main loop. When an early refill or interrupted long move should make an already attempted builder available again in the same visit, use that move's `rearm_when`: it checks the refill predicate (optionally after an `assist_ref` return) and clears the move's attempt flags instead of cloning the move elsewhere.

## `rotation_policy: ready_reserve`

`ready_reserve` is an opt-in rotation mode for teams whose next on-field agent must be both ready and spendable. It changes ordinary `before_fallback` routing only; Ultimate, explicit entry/exit handoffs, `assist_window` obligations, ordered moves, charged-hold protection, Chain, and Quick Assist keep their existing higher priority.

The compiler requires every multi-agent member to define `swap_in`, at least one ordinary spend/builder move, an entry mode other than `none`, and an enabled unconditional Basic fallback. Explicit handoffs remain allowed at `before_moves` and `after_spend`, but not at `before_fallback` because that position is owned by ready-reserve routing. `auto_handoff: false` and `require_next_slot: false` are rejected because routing is built around PlayCover `Next`.

A reserve is eligible only when its `swap_in` predicate holds **and** at least one move would be spendable immediately after that agent's confirmed entry. The eligibility predicate mirrors the flags actually cleared by that entry handler, including `entry_reset_moves`, per-visit stage state, cooldowns, `require_observed`, `unless_attempted`, and assist-window cycle gates. A full resource bar by itself is therefore not enough when the only matching move is still on cooldown, already attempted, or out of its valid phase.

Routing uses only fresh observed HUD evidence:

1. `战斗画面-实测队伍` must be fresh on the Routine parent, so moves, fallback, entry settlement, cancellation, and both hop inputs cannot run from a predicted front or a pre-input frame.
2. If the nearest reserve (`后台-1`) is eligible, the compiler emits one `Next` and marks that target requested for at most `swap_retry_seconds`.
3. In a three-agent team, if only the far reserve (`后台-2`) is eligible, hop 1 emits one `Next` to the intermediate and records bounded route intent. Hop 2 runs only after a newer complete HUD frame confirms the intermediate on field, the destination in `后台-1`, the origin in `后台-2`, and unchanged destination eligibility.
4. Repeated origin frames, a wrong intermediate lineup, lost destination readiness, Quick Assist, Chain, an active protected hold, or expiration of `swap_retry_seconds` cancel or invalidate the route without a second `Next`. Chain and Quick Assist handlers also clear in-flight route flags.
5. Cancellation sets `自定义-Ready reserve route cancelled` for `observation freshness + 0.05` seconds (at least `0.5` s), suppressing ordinary ready-reserve routing on the invalidated frame even if entry handling runs first. The marker expires naturally; entry handlers must not clear it early and re-open the same frame.
6. At exactly `swap_retry_seconds`, the expired-route branch wins over hop continuation even though native age predicates are inclusive at both bounds. Expired origin and intermediate intent are both cancelled before any fresh recovery route.
7. Final entry handlers run only on observed HUD. An expired requested marker does not clear per-visit state later.

`config/combo_teams/remielle_ready_reserve.combo.yml` is the reference implementation. It keeps the managed Remielle / Phoenix / Velina preset unchanged and stores the ready-reserve variant separately.

### Authoring Decisions for HUD, Routing, Prompts, and Dodges

- **Observed HUD**: `hud.observed` means a complete accepted post-input team frame, not a prediction from a switch. Supply it explicitly in simulation. In `ready_reserve`, moves, entry handling, routing, cancellation, and opener advancement all require it fresh; a missing or stale value must produce no routine action rather than a guessed swap.
- **Dynamic `Next` slot**: `后台-1` is the teammate currently reached by one PlayCover `Next` after the game reorders reserves. Keep explicit handoffs at `require_next_slot: true` or omit the field so the compiler uses that dynamic slot. `false` cannot target `后台-2` with one `Next` and is rejected whenever touch validation is enabled; legacy non-touch compilation can still carry it, but new touch presets should use `ready_reserve` two-hop routing when only the far reserve is ready.
- **Chain `when`**: Chain preference conditions choose the preferred target when several Chain choices are offered. They are not a hard veto because generated unconditional teammate fallback rules can still accept a fresh Chain offer. Do not author a rotation that assumes resource-unready Chain offers are strictly rejected.
- **Dodge mode**: When dodging is requested, keep `dodge_policy.mode: dodge_all` as the authoring default: both yellow and red flashes dodge, subject to protected-hold guards. `parry_yellow_dodge_red` is strictly opt-in because yellow-parry through the single PlayCover `Next` button still needs live confirmation.

## Mapping to Native Scenes and Automatic Safeguards

The generator compiles every team description into up to four native scenes passing both `validate_preset` and `validate_touch_preset`:

| Scene | Triggers | Priority | Interval | Generated Contents |
|---|---|---|---|---|
| Routine | `[]` | `10` | `0.05` | Optional one-time Opener parent, then one `[前台-<Agent>, 0, 0.45]` parent per team member containing `Observe <Agent>` visit-reset, recovery handlers, prioritized `moves`, `Next` handoffs, and `basic_fallback`. |
| Dodge | `['闪避识别-黄光', '闪避识别-红光']` | `50` | `0.5` | Fresh `[0, 0.3]` flash handler(s) guarded against active holds, assist windows, pending swaps, and prompts. |
| Quick Assist | `['按键可用-快速支援']` | `80` | `0.2` | Targeted `按键-快速支援` (`prompt_agent`) handlers gated on fresh prompt and target readiness. |
| Chain Attack | `['按键可用-连携技']` | `100` | `0.2` | Targeted `按键-连携技-左` / `按键-连携技-右` (`prompt_agent`) handlers for each `(front, target, side)` tuple. |

Safeguards synthesized automatically without author-written flags:

1. **Per-visit reset (`Observe <Agent>`)**: When `<Agent>` is freshly observed on field with the full lineup, sets `自定义-<Agent> observed` and clears teammates' `observed`, `per_visit`, `exit_handoff`, `assist_window`, and swap-retry flags. `entry_reset_moves` adds selected same-agent `per_visit` flags to this reset, which is needed for `entry_mode: on_request` agents returning after an interrupted Chain visit.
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
| `replay <trace-file> [--preset <preset>] [--stall-seconds 5.0] [--json]` | Parse `OD_PLAYCOVER_TRACE=1` logs into rule matches, tri-state controller input outcomes (`true` / `false` / `null`), hold `press_result` / `release_result` (`held_seconds`), `Next` outcomes (`next_result`), prompt/dodge rejections, `hud_coverage` status/warnings, and stall windows; optionally step `<preset>` across reconstructed HUD, `chain_hud_resumed`, and `prompt_observed` snapshots and report missing trace signals. `prompt_observed` simulation is anchored at `captured_at` rather than rule-check time, carries the team-observation age into HUD signals, omits `战斗画面-实测队伍` when team touch time is at or after that observation, missing gauges are never zero-filled, and prompt rejections expose check/offer/team timing (falling back from top-level fields to `guard`, then `preflight`, then top-level `captured_at` only for `offer_captured_at`). `skipped_chains` reports closed Chain windows without an acknowledged Chain `prompt_input` (`disposition` distinguishes `skipped_no_write`, `write_unconfirmed`, and `write_unacknowledged`), `incomplete_chain_windows` reports windows still open at EOF without fabricating clear/resume timestamps, and `chain_windows` / `prompt_hud_outcomes` separate controller HID acknowledgement (`acknowledged=True/False/None`) from observed `prompt_hud` confirmation (`confirmed` / `unconfirmed` / `null`); `rule_match` ages alone do not identify exact rejected predicates without inspecting compiled scene states. |
| `install <preset> --name <name> [--replace] [--backup-dir <dir>] [--no-touch] [--json]` | Validate in an isolated child process and publish `<name>.yml` atomically (`0600`), writing a timestamped backup to `.debug/combo_backups/` when `--replace` overwrites an existing plain preset. |

### Runnable Multi-Frame Simulation Example

The following self-contained syntax probe is runnable offline. It is intentionally minimal and is not a rotation template. Step 1 confirms entry, step 2 arrives before the Routine interval has elapsed and reports the scene cooldown, step 3 advances past that cooldown and spends a ready Special, and step 4 uses a per-step event. Signal values may be scalars (`1`) or objects with explicit `age` and `value`; `advance` moves the simulated clock before evaluating that frame.

```shell
probe_dir=$(mktemp -d)
cat > "$probe_dir/probe.combo.yml" <<'YAML'
schema_version: 1
name: Observed HUD simulation syntax probe
rotation_policy: ready_reserve
team: [remielle, phoenix]
intervals:
  routine_interval: 0.1
agents:
  remielle:
    entry_mode: on_observe
    swap_in:
      signal: remielle.special_ready
    moves:
      - id: strike
        name: Ready strike
        button: special
        per_visit: 1
        when:
          signal: remielle.special_ready
  phoenix:
    entry_mode: on_observe
    swap_in:
      signal: phoenix.special_ready
    moves:
      - id: strike
        name: Ready strike
        button: special
        per_visit: 1
        when:
          signal: phoenix.special_ready
YAML
cat > "$probe_dir/steps.json" <<'JSON'
{
  "steps": [
    {
      "signals": {
        "前台-蕾米埃尔": {"age": 0.01, "value": 1},
        "后台-1-菲欧妮": {"age": 0.01, "value": 1},
        "战斗画面-实测队伍": {"age": 0.01, "value": 1}
      }
    },
    {
      "advance": 0,
      "signals": {
        "前台-蕾米埃尔": {"age": 0.01, "value": 1},
        "后台-1-菲欧妮": {"age": 0.01, "value": 1},
        "战斗画面-实测队伍": {"age": 0.01, "value": 1}
      }
    },
    {
      "advance": 0.02,
      "signals": {
        "前台-蕾米埃尔": {"age": 0.01, "value": 1},
        "后台-1-菲欧妮": {"age": 0.01, "value": 1},
        "战斗画面-实测队伍": {"age": 0.01, "value": 1},
        "蕾米埃尔-特殊技可用": {"age": 0.01, "value": 1}
      }
    },
    {
      "advance": 0.2,
      "events": ["闪避识别-红光"],
      "signals": {
        "闪避识别-红光": {"age": 0.1, "value": 1},
        "前台-蕾米埃尔": {"age": 0.01, "value": 1},
        "后台-1-菲欧妮": {"age": 0.01, "value": 1},
        "战斗画面-实测队伍": {"age": 0.01, "value": 1}
      }
    }
  ]
}
JSON
uv run --project . --no-sync python -m zzz_od.application.battle_assistant.combo_editor validate "$probe_dir/probe.combo.yml" --json
uv run --project . --no-sync python -m zzz_od.application.battle_assistant.combo_editor simulate "$probe_dir/probe.combo.yml" --state "@$probe_dir/steps.json" --json
```

The expected rule sequence is `Observe Remielle`, no match with `The selected scene is on cooldown.`, `Ready strike`, then `Dodge attack flash outside holds`. This output is offline rule-routing evidence only; it is not proof that the game accepted an input.

## Known Limits

1. **PlayCover touch routing**: `按键-切换角色-上一个` (Previous), `按键-切换角色` (named switch), untargeted `按键-快速支援`, untargeted Chain actions, and simultaneous multi-touch are rejected by `validate_touch_preset`. Swaps must use `按键-切换角色-下一个` (`Next`) or targeted `PromptAction` (`prompt_agent`).
2. **Offline simulation boundary**: `Preview` evaluates real native `StateCalNode` predicates, scene priorities/intervals, `conditional_step` guards, custom flag writes/clears, and deterministic hold/wait durations, but cannot simulate enemy attacks, actual character animations, gauge generation, or rejected HID clicks. It applies a hold's set/press/clear operations atomically within the selected leaf, so synthetic hold markers test the guard predicates only and cannot prove mid-hold interleaving with a higher-priority scene; use native `AutoBattleOperator` fake-sink tests for that boundary. Preview never synthesizes `战斗画面-实测队伍`; callers must supply it explicitly, and serialized steps expose input `observed_signals` separately from internal `active_flags`.
3. **Trace replay field coverage**: Current `OD_PLAYCOVER_TRACE=1` `hud_observed` events record lineup slots (`front`, `reserves`), `voidflare`, `radiance`, `pyre`, `ascension`, `windbloom`, and Velina's `special_detected` / `special_published`, plus `chain_hud_resumed`, `prompt_observed` targets (`team_observed_at`), and dodge cues. Replay reconstructs `战斗画面-实测队伍` only when the front and every reserve form the complete expected team lineup; when no expected team is supplied it still requires a valid non-duplicated reserve list rather than treating a front-only sample as complete. Incomplete, duplicated, or wrong-member samples do not count as observed. They do **not** yet record non-Remielle/Phoenix/Velina agent gauges, `*-终结技可用`, non-Velina `*-特殊技可用`, `*-能量`, or `目标-异常-*`. `replay` reports `hud_coverage` (`complete`, `partial`, or `no_hud_samples`) with explicit warnings when a trace has zero `hud_observed` samples, `None` gauge frames, or unrecorded preset signals under `missing_trace_signals`.
