"""Parse PlayCover trace logs and replay reconstructed snapshots through Preview."""

from __future__ import annotations

import ast
import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from zzz_od.application.battle_assistant.combo_editor.capabilities import AGENTS
from zzz_od.application.battle_assistant.combo_editor.rules import expand_preset
from zzz_od.application.battle_assistant.combo_editor.simulation import (
    Preview,
    serialize_step_result,
)
from zzz_od.auto_battle.auto_battle_state import BattleStateEnum as Battle
from zzz_od.auto_battle.playcover_prompts import PromptAction

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence
    from pathlib import Path

_TRACE_MARKER = 'PlayCover trace '
_KEY_RE = re.compile(r'([A-Za-z_][A-Za-z0-9_]*)=')

_HUD_GAUGE_MAP: dict[str, str] = {
    'voidflare': '蕾米埃尔-虚曜',
    'radiance': '蕾米埃尔-浮晖',
    'pyre': '菲欧妮-燔焰',
    'ascension': '菲欧妮-升变',
    'windbloom': '维琳娜-风华',
}

_PROMPT_OBSERVATION_PREFIX: dict[str, str] = {
    'ASSIST': PromptAction.ASSIST.observation_prefix,
    PromptAction.ASSIST.value: PromptAction.ASSIST.observation_prefix,
    'CHAIN_LEFT': PromptAction.CHAIN_LEFT.observation_prefix,
    PromptAction.CHAIN_LEFT.value: PromptAction.CHAIN_LEFT.observation_prefix,
    'CHAIN_RIGHT': PromptAction.CHAIN_RIGHT.observation_prefix,
    PromptAction.CHAIN_RIGHT.value: PromptAction.CHAIN_RIGHT.observation_prefix,
}


@dataclass(frozen=True)
class TraceEvent:
    """One parsed PlayCover trace line."""

    line_number: int
    event: str
    fields: dict[str, Any]


def _parse_fields(details: str) -> dict[str, Any]:
    """Extract top-level key=repr(value) pairs without executing code."""
    spans: list[tuple[str, int, int]] = []
    quote: str | None = None
    escaped = False
    depth = 0
    index = 0
    length = len(details)
    while index < length:
        ch = details[index]
        if quote is not None:
            if escaped:
                escaped = False
            elif ch == '\\':
                escaped = True
            elif ch == quote:
                quote = None
            index += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            index += 1
            continue
        if ch in '([{':
            depth += 1
            index += 1
            continue
        if ch in ')]}':
            depth = max(0, depth - 1)
            index += 1
            continue
        if depth == 0 and (index == 0 or details[index - 1].isspace()):
            match = _KEY_RE.match(details, index)
            if match is not None:
                key = match.group(1)
                val_start = match.end()
                if spans:
                    prev_key, prev_start, _ = spans[-1]
                    spans[-1] = (prev_key, prev_start, index)
                spans.append((key, val_start, length))
                index = val_start
                continue
        index += 1

    parsed: dict[str, Any] = {}
    for key, start, end in spans:
        raw_val = details[start:end].strip()
        try:
            parsed[key] = ast.literal_eval(raw_val)
        except (ValueError, SyntaxError):
            parsed[key] = raw_val
    return parsed


def parse_trace_lines(lines: Iterable[str]) -> tuple[int, list[TraceEvent]]:
    """Parse all PlayCover trace lines from an iterable of log lines."""
    total = 0
    events: list[TraceEvent] = []
    for line_no, raw in enumerate(lines, 1):
        total += 1
        pos = raw.find(_TRACE_MARKER)
        if pos < 0:
            continue
        payload = raw[pos + len(_TRACE_MARKER) :].strip()
        if not payload:
            continue
        parts = payload.split(None, 1)
        event_name = parts[0]
        details = parts[1] if len(parts) > 1 else ''
        events.append(TraceEvent(line_no, event_name, _parse_fields(details)))
    return total, events


def _is_number(val: object) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def _event_timestamp(ev: TraceEvent) -> float | None:
    for key in (
        'captured_at',
        'matched_at',
        'checked_at',
        'attempted_at',
        'submitted_at',
        'requested_at',
        'write_attempted_at',
        'written_at',
        'returned_at',
        'published_at',
    ):
        val = ev.fields.get(key)
        if _is_number(val):
            return float(val)
    for nested_key in ('guard', 'preflight', 'display_hud'):
        nested = ev.fields.get(nested_key)
        if isinstance(nested, dict):
            for key in ('checked_at', 'captured_at'):
                val = nested.get(key)
                if _is_number(val):
                    return float(val)
    return None


def _resolve_acknowledged(fields: Mapping[str, Any]) -> bool | None:
    """Resolve tri-state HID/controller acknowledgement without coercing unknown to False."""
    if 'acknowledged' in fields:
        ack_val = fields['acknowledged']
        if isinstance(ack_val, bool):
            return ack_val
        if ack_val is None:
            return None
    pressed = fields.get('pressed')
    if isinstance(pressed, bool):
        return pressed
    outcome = fields.get('outcome')
    if outcome in ('acknowledged', 'returned', 'confirmed'):
        return True
    if outcome in (
        'rejected',
        'cancelled',
        'failed',
        'timeout',
        'touch_busy',
        'unacknowledged',
        'prewrite_rejected',
        'helper_error',
        'error',
    ):
        return False
    if outcome in ('write_unconfirmed', 'unknown', None):
        return None
    return None


def _iter_prompt_targets(targets: object) -> list[tuple[str, str]]:
    """Extract (observation_prefix, agent_name) pairs from producer dict or tuple list."""
    extracted: list[tuple[str, str]] = []
    if isinstance(targets, Mapping):
        for kind, raw_target in targets.items():
            prefix = _PROMPT_OBSERVATION_PREFIX.get(str(kind))
            if prefix is None:
                continue
            if isinstance(raw_target, str) and raw_target:
                extracted.append((prefix, raw_target))
            elif (
                isinstance(raw_target, (list, tuple))
                and len(raw_target) >= 1
                and isinstance(raw_target[0], str)
                and raw_target[0]
            ):
                extracted.append((prefix, raw_target[0]))
    elif isinstance(targets, (list, tuple)):
        for pair in targets:
            if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                continue
            kind, raw_target = pair
            prefix = _PROMPT_OBSERVATION_PREFIX.get(str(kind))
            if prefix is None:
                continue
            if isinstance(raw_target, str) and raw_target:
                extracted.append((prefix, raw_target))
            elif (
                isinstance(raw_target, (list, tuple))
                and len(raw_target) >= 1
                and isinstance(raw_target[0], str)
                and raw_target[0]
            ):
                extracted.append((prefix, raw_target[0]))
    return extracted


def _reconstructable_signals_for_team(team_names: Sequence[str]) -> set[str]:
    """Return native signals that OD_PLAYCOVER_TRACE=1 can reconstruct today."""
    supported = {
        *_HUD_GAUGE_MAP.values(),
        Battle.STATUS_QUICK_ASSIST_READY.value,
        Battle.STATUS_CHAIN_READY.value,
        Battle.STATUS_SPECIAL_READY.value,
        Battle.PLAYCOVER_MISSED_CHAIN_HUD.value,
        '维琳娜-特殊技可用',
        '闪避识别-黄光',
        '闪避识别-红光',
    }
    for name in team_names:
        supported.update(
            {
                f'前台-{name}',
                f'后台-{name}',
                f'后台-1-{name}',
                f'后台-2-{name}',
                f'快速支援-{name}',
                f'连携技-1-{name}',
                f'连携技-2-{name}',
            }
        )
    return supported


def _hud_signals_from_fields(fields: Mapping[str, Any]) -> dict[str, int]:
    signals: dict[str, int] = {}
    front = fields.get('front')
    if isinstance(front, str) and front in AGENTS:
        signals[f'前台-{AGENTS[front]}'] = 1
    reserves = fields.get('reserves')
    if isinstance(reserves, (list, tuple)):
        for slot_idx, agent_id in enumerate(reserves, 1):
            if isinstance(agent_id, str) and agent_id in AGENTS:
                name = AGENTS[agent_id]
                signals[f'后台-{name}'] = 1
                if slot_idx in (1, 2):
                    signals[f'后台-{slot_idx}-{name}'] = 1
    for field_name, native_state in _HUD_GAUGE_MAP.items():
        val = fields.get(field_name)
        if type(val) is int:
            signals[native_state] = val
    if front == 'velina' and fields.get('special_published') is True:
        signals['维琳娜-特殊技可用'] = 1
        signals[Battle.STATUS_SPECIAL_READY.value] = 1
    return signals


def replay_trace(
    trace_path: Path,
    *,
    preset: Mapping[str, Any] | None = None,
    stall_seconds: float = 5.0,
) -> dict[str, Any]:
    """Summarize a PlayCover trace file and optionally replay snapshots against a preset."""
    if trace_path.is_symlink() or not trace_path.is_file():
        raise ValueError(f'Expected a regular trace file: {trace_path}')
    lines = trace_path.read_text(encoding='utf-8', errors='replace').splitlines()
    total_lines, events = parse_trace_lines(lines)

    counts = Counter(ev.event for ev in events)
    matched_rules: list[dict[str, Any]] = []
    requests_by_id: dict[int, dict[str, Any]] = {}
    inputs: list[dict[str, Any]] = []
    release_results: list[dict[str, Any]] = []
    next_results: list[dict[str, Any]] = []
    next_state_discarded: list[dict[str, Any]] = []
    prompt_rejections: list[dict[str, Any]] = []
    prompt_rejection_counts: Counter[str] = Counter()
    dodge_rejections: list[dict[str, Any]] = []
    dodge_guard_counts: Counter[str] = Counter()

    activity_timestamps: list[float] = []
    hud_timestamps: list[float] = []
    missing_gauge_samples_count = 0

    for ev in events:
        f = ev.fields
        ts = _event_timestamp(ev)
        if ev.event == 'hud_observed':
            if ts is not None:
                hud_timestamps.append(ts)
            if any(k in f and f[k] is None for k in _HUD_GAUGE_MAP):
                missing_gauge_samples_count += 1
        elif ev.event == 'rule_matched':
            if ts is not None:
                activity_timestamps.append(ts)
            hud = f.get('display_hud') if isinstance(f.get('display_hud'), dict) else {}
            matched_rules.append(
                {
                    'line': ev.line_number,
                    'matched_at': f.get('matched_at'),
                    'trigger': f.get('trigger'),
                    'rule': f.get('rule'),
                    'operations': list(f.get('operations') or ()),
                    'display_front': hud.get('front'),
                    'display_age_ms': hud.get('age_ms'),
                }
            )
        elif ev.event == 'input_request':
            req_id = f.get('input_id')
            if type(req_id) is int:
                requests_by_id[req_id] = {
                    'line': ev.line_number,
                    'input_id': req_id,
                    'action': f.get('action'),
                    'mode': f.get('mode'),
                    'hold_seconds': f.get('hold_seconds'),
                }
        elif ev.event in ('button_input', 'special_tap_result'):
            req_id = f.get('input_id')
            base = requests_by_id.get(req_id, {}) if type(req_id) is int else {}
            outcome = f.get('outcome')
            acked = _resolve_acknowledged(f)
            written = f.get('written_at')
            returned = f.get('returned_at')
            duration_ms = (
                round((float(returned) - float(written)) * 1000, 1)
                if _is_number(written) and _is_number(returned)
                else None
            )
            if acked is True and ts is not None:
                activity_timestamps.append(ts)
            inputs.append(
                {
                    'line': ev.line_number,
                    'event': ev.event,
                    'input_id': req_id,
                    'action': f.get('action', base.get('action')),
                    'mode': base.get('mode'),
                    'hold_seconds': base.get('hold_seconds'),
                    'outcome': outcome,
                    'acknowledged': acked,
                    'duration_ms': duration_ms,
                    'cue_state': f.get('cue_state'),
                }
            )
        elif ev.event == 'press_result':
            req_id = f.get('input_id')
            base = requests_by_id.get(req_id, {}) if type(req_id) is int else {}
            acked = _resolve_acknowledged(f)
            outcome = f.get('outcome') or (
                'acknowledged'
                if acked is True
                else 'unacknowledged'
                if acked is False
                else 'unknown'
            )
            submitted = f.get('submitted_at')
            returned = f.get('returned_at')
            duration_ms = (
                round((float(returned) - float(submitted)) * 1000, 1)
                if _is_number(submitted) and _is_number(returned)
                else None
            )
            if acked is True and ts is not None:
                activity_timestamps.append(ts)
            inputs.append(
                {
                    'line': ev.line_number,
                    'event': 'press_result',
                    'input_id': req_id,
                    'action': f.get('action', base.get('action')),
                    'mode': base.get('mode'),
                    'hold_seconds': base.get('hold_seconds'),
                    'pressed': f.get('pressed') if isinstance(f.get('pressed'), bool) else None,
                    'outcome': outcome,
                    'acknowledged': acked,
                    'duration_ms': duration_ms,
                }
            )
        elif ev.event == 'release_result':
            req_id = f.get('input_id')
            base = requests_by_id.get(req_id, {}) if type(req_id) is int else {}
            acked = _resolve_acknowledged(f)
            outcome = f.get('outcome')
            raw_req_hold = base.get('hold_seconds')
            requested_hold_seconds = float(raw_req_hold) if _is_number(raw_req_hold) else None
            raw_held = f.get('held_seconds')
            held_seconds = float(raw_held) if _is_number(raw_held) else None
            action = f.get('action', base.get('action'))
            error = f.get('error')
            if acked is True and ts is not None:
                activity_timestamps.append(ts)
            inputs.append(
                {
                    'line': ev.line_number,
                    'event': 'release_result',
                    'input_id': req_id,
                    'action': action,
                    'mode': base.get('mode'),
                    'hold_seconds': requested_hold_seconds,
                    'held_seconds': held_seconds,
                    'outcome': outcome,
                    'acknowledged': acked,
                    'error': error,
                }
            )
            release_results.append(
                {
                    'line': ev.line_number,
                    'input_id': req_id,
                    'action': action,
                    'requested_hold_seconds': requested_hold_seconds,
                    'held_seconds': held_seconds,
                    'outcome': outcome,
                    'acknowledged': acked,
                    'error': error,
                }
            )
        elif ev.event == 'next_result':
            req_id = f.get('input_id')
            base = requests_by_id.get(req_id, {}) if type(req_id) is int else {}
            acked = _resolve_acknowledged(f)
            outcome = f.get('outcome')
            action = f.get('action') or base.get('action') or Battle.BTN_SWITCH_NEXT.value
            predicted_target = f.get('predicted_target')
            reason = f.get('reason')
            if acked is True and ts is not None:
                activity_timestamps.append(ts)
            inputs.append(
                {
                    'line': ev.line_number,
                    'event': 'next_result',
                    'input_id': req_id,
                    'action': action,
                    'mode': base.get('mode'),
                    'hold_seconds': base.get('hold_seconds'),
                    'predicted_target': predicted_target,
                    'outcome': outcome,
                    'acknowledged': acked,
                    'reason': reason,
                }
            )
            next_results.append(
                {
                    'line': ev.line_number,
                    'input_id': req_id,
                    'action': action,
                    'predicted_target': predicted_target,
                    'outcome': outcome,
                    'acknowledged': acked,
                    'reason': reason,
                }
            )
        elif ev.event == 'next_state_discarded':
            req_id = f.get('input_id')
            base = requests_by_id.get(req_id, {}) if type(req_id) is int else {}
            next_state_discarded.append(
                {
                    'line': ev.line_number,
                    'input_id': req_id,
                    'action': base.get('action') or Battle.BTN_SWITCH_NEXT.value,
                    'reason': f.get('reason'),
                }
            )
        elif ev.event == 'prompt_input':
            acked = _resolve_acknowledged(f)
            outcome = f.get('outcome') or (
                'acknowledged'
                if acked is True
                else 'unacknowledged'
                if acked is False
                else 'unknown'
            )
            if acked is True and ts is not None:
                activity_timestamps.append(ts)
            inputs.append(
                {
                    'line': ev.line_number,
                    'event': 'prompt_input',
                    'action': f.get('action'),
                    'target': f.get('target'),
                    'outcome': outcome,
                    'acknowledged': acked,
                }
            )
        elif ev.event == 'input_cancelled':
            req_id = f.get('input_id')
            base = requests_by_id.get(req_id, {}) if type(req_id) is int else {}
            inputs.append(
                {
                    'line': ev.line_number,
                    'event': 'input_cancelled',
                    'input_id': req_id,
                    'action': base.get('action'),
                    'mode': base.get('mode'),
                    'hold_seconds': base.get('hold_seconds'),
                    'outcome': 'cancelled',
                    'acknowledged': False,
                }
            )
        elif ev.event == 'input_error':
            req_id = f.get('input_id')
            base = requests_by_id.get(req_id, {}) if type(req_id) is int else {}
            inputs.append(
                {
                    'line': ev.line_number,
                    'event': 'input_error',
                    'input_id': req_id,
                    'action': f.get('action', base.get('action')),
                    'mode': base.get('mode'),
                    'hold_seconds': base.get('hold_seconds'),
                    'outcome': 'error',
                    'acknowledged': False,
                    'error': f.get('error'),
                }
            )
        elif ev.event == 'prompt_rejected':
            reason = str(f.get('reason', 'unknown'))
            prompt_rejection_counts[reason] += 1
            prompt_rejections.append(
                {
                    'line': ev.line_number,
                    'phase': f.get('phase'),
                    'reason': reason,
                    'action': f.get('action'),
                    'target': f.get('target'),
                    'trigger': f.get('trigger'),
                }
            )
        elif ev.event == 'dodge_rejected':
            guards = f.get('guards') if isinstance(f.get('guards'), dict) else {}
            blocking = [
                name
                for name, active in guards.items()
                if (name == 'cue_age_ok' and not active)
                or (name != 'cue_age_ok' and active)
            ]
            for guard_name in blocking:
                dodge_guard_counts[guard_name] += 1
            dodge_rejections.append(
                {
                    'line': ev.line_number,
                    'checked_at': f.get('checked_at'),
                    'trigger': f.get('trigger'),
                    'cue_age_ms': f.get('cue_age_ms'),
                    'blocking_guards': blocking,
                }
            )

    # Detect combat stall windows where HUD observations continued without rule matches or acked inputs.
    stall_windows: list[dict[str, Any]] = []
    sorted_hud = sorted(hud_timestamps)
    sorted_act = sorted(activity_timestamps)
    if len(sorted_hud) >= 2 and stall_seconds > 0:
        window_start: float | None = None
        last_hud: float | None = None
        for h_ts in sorted_hud:
            if window_start is None:
                window_start = h_ts
                last_hud = h_ts
                continue
            had_activity = any(window_start <= a_ts <= h_ts for a_ts in sorted_act)
            if had_activity:
                if last_hud is not None and last_hud - window_start >= stall_seconds:
                    stall_windows.append(
                        {
                            'start_at': window_start,
                            'end_at': last_hud,
                            'duration_seconds': round(last_hud - window_start, 3),
                        }
                    )
                window_start = h_ts
            last_hud = h_ts
        if (
            window_start is not None
            and last_hud is not None
            and last_hud - window_start >= stall_seconds
        ):
            stall_windows.append(
                {
                    'start_at': window_start,
                    'end_at': last_hud,
                    'duration_seconds': round(last_hud - window_start, 3),
                }
            )

    input_summary: dict[str, int] = {
        'total_records': len(inputs),
        'acknowledged_true': sum(1 for item in inputs if item.get('acknowledged') is True),
        'acknowledged_false': sum(1 for item in inputs if item.get('acknowledged') is False),
        'acknowledged_unknown': sum(1 for item in inputs if item.get('acknowledged') is None),
        'release_count': len(release_results),
        'next_count': len(next_results),
    }

    missing_signals: list[str] = []
    preset_replay_block: dict[str, Any] | None = None

    if preset is not None:
        expanded = expand_preset(dict(preset))
        preview = Preview(expanded)
        reconstructable = _reconstructable_signals_for_team(preview.team_names)
        missing_signals = sorted(
            sig
            for sig in preview.signals
            if not sig.startswith('自定义-') and sig not in reconstructable
        )

        latest_hud_sim_ts: float | None = None
        latest_hud_signals: dict[str, int] = {}
        replayed_steps: list[dict[str, Any]] = []
        step_idx = 0
        epoch = preview.clock
        all_ts = [t for ev in events if (t := _event_timestamp(ev)) is not None]
        first_ts = min(all_ts) if all_ts else 0.0

        for ev in events:
            ts = _event_timestamp(ev)
            if ts is None:
                continue
            sim_ts = epoch + (ts - first_ts)
            if ev.event == 'hud_observed':
                latest_hud_sim_ts = sim_ts
                latest_hud_signals = _hud_signals_from_fields(ev.fields)
                preview.clock = max(preview.clock, sim_ts)
                age = max(0.0, preview.clock - sim_ts)
                step_signals = {k: (age, v) for k, v in latest_hud_signals.items()}
                step_idx += 1
                res = preview.step(step_signals, None)
                replayed_steps.append(
                    {
                        'source_line': ev.line_number,
                        'source_event': 'hud_observed',
                        'timestamp': ts,
                        **serialize_step_result(preview, expanded, res, step_idx),
                    }
                )
            elif (
                ev.event == 'chain_hud_resumed'
                and isinstance(ev.fields.get('front'), str)
                and ev.fields['front'] in AGENTS
            ):
                latest_hud_sim_ts = sim_ts
                latest_hud_signals = _hud_signals_from_fields(ev.fields)
                preview.clock = max(preview.clock, sim_ts)
                age = max(0.0, preview.clock - sim_ts)
                step_signals = {k: (age, v) for k, v in latest_hud_signals.items()}
                step_signals[Battle.PLAYCOVER_MISSED_CHAIN_HUD.value] = (0.0, 1)
                step_idx += 1
                res = preview.step(step_signals, None)
                replayed_steps.append(
                    {
                        'source_line': ev.line_number,
                        'source_event': 'chain_hud_resumed',
                        'timestamp': ts,
                        **serialize_step_result(preview, expanded, res, step_idx),
                    }
                )
            elif (
                ev.event == 'prompt_observed'
                and ev.fields.get('status') in (None, 'recognized')
            ):
                parsed_targets = _iter_prompt_targets(ev.fields.get('targets'))
                prompt_signals: dict[str, tuple[float, int]] = {}
                eval_clock = max(preview.clock, sim_ts)
                if latest_hud_sim_ts is not None:
                    base_hud_age = max(0.0, eval_clock - latest_hud_sim_ts)
                    team_obs = ev.fields.get('team_observed_at')
                    cap_at = ev.fields.get('captured_at')
                    team_age: float | None = None
                    if (
                        _is_number(team_obs)
                        and float(team_obs) > 0
                        and _is_number(cap_at)
                    ):
                        team_age = max(0.0, float(cap_at) - float(team_obs))
                    for k, v in latest_hud_signals.items():
                        if team_age is not None and k.startswith(('前台-', '后台-')):
                            prompt_signals[k] = (team_age, v)
                        else:
                            prompt_signals[k] = (base_hud_age, v)
                trigger_events: list[str] = []
                for prefix, target_name in parsed_targets:
                    prompt_signals[f'{prefix}-{target_name}'] = (0.0, 1)
                    trig = (
                        Battle.STATUS_QUICK_ASSIST_READY.value
                        if prefix == '快速支援'
                        else Battle.STATUS_CHAIN_READY.value
                    )
                    prompt_signals[trig] = (0.0, 1)
                    if trig not in trigger_events:
                        trigger_events.append(trig)
                if trigger_events:
                    preview.clock = eval_clock
                    step_idx += 1
                    res = preview.step(prompt_signals, trigger_events)
                    replayed_steps.append(
                        {
                            'source_line': ev.line_number,
                            'source_event': 'prompt_observed',
                            'timestamp': ts,
                            **serialize_step_result(preview, expanded, res, step_idx),
                        }
                    )

        preset_replay_block = {
            'missing_trace_signals': missing_signals,
            'replayed_step_count': len(replayed_steps),
            'matched_step_count': sum(1 for item in replayed_steps if item['matched']),
            'steps': replayed_steps,
        }

    hud_warnings: list[str] = []
    if len(hud_timestamps) == 0:
        hud_warnings.append(
            'Zero hud_observed samples in trace; empty stall_windows does not indicate healthy combat coverage.'
        )
    if missing_gauge_samples_count > 0:
        hud_warnings.append(
            f'{missing_gauge_samples_count} hud_observed sample(s) recorded None for at least one HUD gauge; '
            'affected frames omit those gauge signals during replay.'
        )
    if preset is not None and missing_signals:
        examples = ', '.join(missing_signals[:5])
        if len(missing_signals) > 5:
            examples += f', ... (+{len(missing_signals) - 5} more)'
        hud_warnings.append(
            f'Preset references {len(missing_signals)} signal(s) not emitted by OD_PLAYCOVER_TRACE=1 ({examples}); '
            'rules gated on those signals cannot be verified from trace alone.'
        )

    if len(hud_timestamps) == 0:
        coverage_status = 'no_hud_samples'
    elif (preset is not None and bool(missing_signals)) or missing_gauge_samples_count > 0:
        coverage_status = 'partial'
    else:
        coverage_status = 'complete'

    hud_coverage: dict[str, Any] = {
        'hud_samples_count': len(hud_timestamps),
        'prompt_samples_count': counts.get('prompt_observed', 0),
        'chain_hud_resumed_count': counts.get('chain_hud_resumed', 0),
        'missing_gauge_samples_count': missing_gauge_samples_count,
        'missing_preset_signals': missing_signals if preset is not None else [],
        'status': coverage_status,
        'warnings': hud_warnings,
    }

    report: dict[str, Any] = {
        'trace_file': str(trace_path),
        'total_lines': total_lines,
        'trace_events_count': len(events),
        'event_counts': dict(sorted(counts.items())),
        'hud_samples_count': len(hud_timestamps),
        'hud_coverage': hud_coverage,
        'matched_rules': matched_rules,
        'inputs': inputs,
        'input_summary': input_summary,
        'release_results': release_results,
        'next_results': next_results,
        'next_state_discarded': next_state_discarded,
        'prompt_rejection_counts': dict(sorted(prompt_rejection_counts.items())),
        'prompt_rejections': prompt_rejections,
        'dodge_blocking_guard_counts': dict(sorted(dodge_guard_counts.items())),
        'dodge_rejections': dodge_rejections,
        'stall_windows': stall_windows,
        'limitations': [
            'Trace replay reflects logged observations and controller replies only; HID acknowledgement is not proof of an in-game transition unless confirmed by a subsequent HUD sample.',
            'OD_PLAYCOVER_TRACE=1 currently logs HUD resource gauges only for Remielle, Phoenix, and Velina plus Velina special_published; non-Velina special_ready, ultimate_ready, energy, other agent gauges, and target anomaly OCR states are not emitted in hud_observed.',
        ],
    }

    if preset_replay_block is not None:
        report['preset_replay'] = preset_replay_block

    return report
