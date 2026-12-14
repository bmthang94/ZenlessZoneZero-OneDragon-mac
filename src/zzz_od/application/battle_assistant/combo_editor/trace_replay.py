"""Parse PlayCover trace logs and replay reconstructed snapshots through Preview."""

from __future__ import annotations

import ast
import re
from collections import Counter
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
    from collections.abc import Iterable, Mapping, Sequence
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


def _event_timestamp(ev: TraceEvent) -> float | None:
    for key in (
        'captured_at',
        'matched_at',
        'checked_at',
        'attempted_at',
        'written_at',
        'returned_at',
    ):
        val = ev.fields.get(key)
        if isinstance(val, (int, float)):
            return float(val)
    for nested_key in ('guard', 'preflight', 'display_hud'):
        nested = ev.fields.get(nested_key)
        if isinstance(nested, dict):
            for key in ('checked_at', 'captured_at'):
                val = nested.get(key)
                if isinstance(val, (int, float)):
                    return float(val)
    return None


def _reconstructable_signals_for_team(team_names: Sequence[str]) -> set[str]:
    """Return native signals that OD_PLAYCOVER_TRACE=1 can reconstruct today."""
    supported = {
        *_HUD_GAUGE_MAP.values(),
        Battle.STATUS_QUICK_ASSIST_READY.value,
        Battle.STATUS_CHAIN_READY.value,
        Battle.STATUS_SPECIAL_READY.value,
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
    prompt_rejections: list[dict[str, Any]] = []
    prompt_rejection_counts: Counter[str] = Counter()
    dodge_rejections: list[dict[str, Any]] = []
    dodge_guard_counts: Counter[str] = Counter()

    activity_timestamps: list[float] = []
    hud_timestamps: list[float] = []

    for ev in events:
        f = ev.fields
        ts = _event_timestamp(ev)
        if ev.event == 'hud_observed':
            if ts is not None:
                hud_timestamps.append(ts)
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
            acked = bool(f.get('acknowledged', outcome == 'acknowledged'))
            written = f.get('written_at')
            returned = f.get('returned_at')
            duration_ms = (
                round((float(returned) - float(written)) * 1000, 1)
                if isinstance(written, (int, float)) and isinstance(returned, (int, float))
                else None
            )
            if acked and ts is not None:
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
        elif ev.event == 'prompt_input':
            if ts is not None:
                activity_timestamps.append(ts)
            inputs.append(
                {
                    'line': ev.line_number,
                    'event': 'prompt_input',
                    'action': f.get('action'),
                    'target': f.get('target'),
                    'outcome': 'submitted',
                    'acknowledged': True,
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
                    'outcome': 'cancelled',
                    'acknowledged': False,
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

    report: dict[str, Any] = {
        'trace_file': str(trace_path),
        'total_lines': total_lines,
        'trace_events_count': len(events),
        'event_counts': dict(sorted(counts.items())),
        'hud_samples_count': len(hud_timestamps),
        'matched_rules': matched_rules,
        'inputs': inputs,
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
                ev.event == 'prompt_observed'
                and ev.fields.get('status') == 'recognized'
            ):
                targets = ev.fields.get('targets') or ()
                prompt_signals: dict[str, tuple[float, int]] = {}
                eval_clock = max(preview.clock, sim_ts)
                if latest_hud_sim_ts is not None and eval_clock >= latest_hud_sim_ts:
                    hud_age = eval_clock - latest_hud_sim_ts
                    for k, v in latest_hud_signals.items():
                        prompt_signals[k] = (hud_age, v)
                trigger_events: list[str] = []
                if isinstance(targets, (list, tuple)):
                    for pair in targets:
                        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                            continue
                        kind, target_name = pair
                        prefix = _PROMPT_OBSERVATION_PREFIX.get(str(kind))
                        if prefix is None or not isinstance(target_name, str):
                            continue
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

        report['preset_replay'] = {
            'missing_trace_signals': missing_signals,
            'replayed_step_count': len(replayed_steps),
            'matched_step_count': sum(1 for item in replayed_steps if item['matched']),
            'steps': replayed_steps,
        }

    return report
