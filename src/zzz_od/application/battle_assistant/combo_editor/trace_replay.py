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


def _prompt_targets_by_action(targets: object) -> dict[str, str]:
    """Normalize recognized prompt targets to native action value -> agent name."""
    normalized: dict[str, str] = {}
    for prefix, agent_name in _iter_prompt_targets(targets):
        for action in PromptAction:
            if action.observation_prefix == prefix and action.value not in normalized:
                normalized[action.value] = agent_name
                break
    return normalized


def _prompt_rejection_timing(fields: Mapping[str, Any]) -> dict[str, Any]:
    """Return prompt timing fields, falling back from the top level to guard then preflight."""
    guard = fields.get('guard') if isinstance(fields.get('guard'), dict) else {}
    preflight = fields.get('preflight') if isinstance(fields.get('preflight'), dict) else {}
    result: dict[str, Any] = {}
    for key in (
        'checked_at',
        'trigger_captured_at',
        'offer_captured_at',
        'offer_age_ms',
        'team_observed_at',
        'team_last_touch_at',
        'team_age_ms',
    ):
        value = fields.get(key)
        if value is None:
            value = guard.get(key)
        if value is None:
            value = preflight.get(key)
        if value is None and key == 'offer_captured_at':
            value = fields.get('captured_at')
        result[key] = value
    return result


def _match_chain_window_by_offer(
    chain_window_records: Sequence[dict[str, Any]], offer_captured_at: float | None
) -> dict[str, Any] | None:
    """Find the newest Chain window containing this exact offer capture time."""
    if offer_captured_at is None:
        return None
    for window in reversed(chain_window_records):
        if any(
            offer_at is not None and abs(offer_captured_at - offer_at) <= 0.000001
            for offer_at in window['offer_times']
        ):
            return window
    return None


def _chain_controller_ack(chain_inputs: Sequence[Mapping[str, Any]]) -> bool | None | str:
    """Summarize controller write acknowledgement without treating it as game confirmation."""
    if not chain_inputs:
        return 'no_write'
    if any(item.get('acknowledged') is True for item in chain_inputs):
        return True
    if any(item.get('acknowledged') is None for item in chain_inputs):
        return None
    return False


def _chain_disposition(controller_ack: bool | None | str) -> str:
    if controller_ack == 'no_write':
        return 'skipped_no_write'
    if controller_ack is True:
        return 'input_acknowledged'
    if controller_ack is False:
        return 'write_unacknowledged'
    return 'write_unconfirmed'


def _chain_window_public(window: Mapping[str, Any]) -> dict[str, Any]:
    """Copy the stable report representation of one Chain selector window."""
    controller_ack = _chain_controller_ack(window['chain_inputs'])
    return {
        'first_offer_line': window['first_offer_line'],
        'first_offer_at': window['first_offer_at'],
        'last_offer_at': window['last_offer_at'],
        'offer_count': window['offer_count'],
        'targets': dict(window['targets']),
        'rejections': list(window['rejections']),
        'cleared_at': window['cleared_at'],
        'hud_resumed_at': window['hud_resumed_at'],
        'resumed_front': window['resumed_front'],
        'recovery_source': window['recovery_source'],
        'chain_inputs': list(window['chain_inputs']),
        'controller_ack': controller_ack,
        'disposition': _chain_disposition(controller_ack),
        'prompt_hud_outcome': window['prompt_hud_outcome'],
        'prompt_hud_at': window['prompt_hud_at'],
    }


def _reconstructable_signals_for_team(team_names: Sequence[str]) -> set[str]:
    """Return native signals that OD_PLAYCOVER_TRACE=1 can reconstruct today."""
    supported = {
        *_HUD_GAUGE_MAP.values(),
        Battle.STATUS_QUICK_ASSIST_READY.value,
        Battle.STATUS_CHAIN_READY.value,
        Battle.STATUS_SPECIAL_READY.value,
        Battle.STATUS_OBSERVED_HUD.value,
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


def _hud_signals_from_fields(
    fields: Mapping[str, Any], team_names: Sequence[str] | None = None
) -> dict[str, int]:
    signals: dict[str, int] = {}
    front = fields.get('front')
    reserves = fields.get('reserves')
    valid_front = isinstance(front, str) and front in AGENTS
    reserve_ids = list(reserves) if isinstance(reserves, (list, tuple)) else []
    valid_reserves = all(isinstance(agent_id, str) and agent_id in AGENTS for agent_id in reserve_ids)
    if team_names is None:
        full_lineup = (
            valid_front
            and isinstance(reserves, (list, tuple))
            and valid_reserves
            and front not in reserve_ids
            and len(set(reserve_ids)) == len(reserve_ids)
        )
    else:
        ids_by_name = {agent_name: agent_id for agent_id, agent_name in AGENTS.items()}
        expected_ids = [ids_by_name[name] for name in team_names if name in ids_by_name]
        full_lineup = (
            valid_front
            and valid_reserves
            and front in expected_ids
            and len(reserve_ids) == len(expected_ids) - 1
            and len(set(reserve_ids)) == len(reserve_ids)
            and set(reserve_ids) == set(expected_ids) - {front}
        )
    if valid_front:
        signals[f'前台-{AGENTS[front]}'] = 1
    if isinstance(reserves, (list, tuple)):
        for slot_idx, agent_id in enumerate(reserve_ids, 1):
            if not isinstance(agent_id, str) or agent_id not in AGENTS:
                continue
            name = AGENTS[agent_id]
            signals[f'后台-{name}'] = 1
            if slot_idx in (1, 2):
                signals[f'后台-{slot_idx}-{name}'] = 1
    if full_lineup:
        signals[Battle.STATUS_OBSERVED_HUD.value] = 1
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
    skipped_chains: list[dict[str, Any]] = []
    chain_windows: list[dict[str, Any]] = []
    incomplete_chain_windows: list[dict[str, Any]] = []
    prompt_hud_outcomes: list[dict[str, Any]] = []
    active_chain_window: dict[str, Any] | None = None
    chain_window_records: list[dict[str, Any]] = []
    pending_chain_hud_window: dict[str, Any] | None = None
    latest_prompt_ack: dict[str, Any] | None = None
    chain_actions = {PromptAction.CHAIN_LEFT.value, PromptAction.CHAIN_RIGHT.value}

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
            hud_at_val = f.get('captured_at')
            hud_at = float(hud_at_val) if _is_number(hud_at_val) else None
            hud_front = f.get('front') if isinstance(f.get('front'), str) and f.get('front') else None
            if hud_at is not None and hud_front is not None:
                recovered_window = (
                    active_chain_window
                    if active_chain_window is not None
                    else pending_chain_hud_window
                )
                if (
                    recovered_window is not None
                    and recovered_window['hud_resumed_at'] is None
                    and recovered_window['last_offer_at'] is not None
                    and hud_at > recovered_window['last_offer_at']
                ):
                    recovered_window['closed'] = True
                    recovered_window['hud_resumed_at'] = hud_at
                    recovered_window['resumed_front'] = hud_front
                    recovered_window['recovery_source'] = 'hud_observed'
                    if active_chain_window is recovered_window:
                        active_chain_window = None
                    if pending_chain_hud_window is recovered_window:
                        pending_chain_hud_window = None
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
        elif ev.event == 'prompt_observed':
            targets_by_action = _prompt_targets_by_action(f.get('targets'))
            chain_targets = {
                action: target
                for action, target in targets_by_action.items()
                if action in chain_actions
            }
            if chain_targets:
                offer_at_val = f.get('captured_at')
                offer_at = float(offer_at_val) if _is_number(offer_at_val) else ts
                if active_chain_window is None or active_chain_window['closed']:
                    active_chain_window = {
                        'first_offer_line': ev.line_number,
                        'first_offer_at': offer_at,
                        'last_offer_at': offer_at,
                        'offer_count': 1,
                        'targets': dict(chain_targets),
                        'rejections': [],
                        'chain_inputs': [],
                        'offer_times': [offer_at],
                        'cleared_at': None,
                        'hud_resumed_at': None,
                        'resumed_front': None,
                        'recovery_source': None,
                        'closed': False,
                        'prompt_hud_outcome': None,
                        'prompt_hud_at': None,
                    }
                    chain_window_records.append(active_chain_window)
                    pending_chain_hud_window = None
                else:
                    last_offer_at = active_chain_window['last_offer_at']
                    if last_offer_at is not None and offer_at is not None:
                        active_chain_window['last_offer_at'] = max(last_offer_at, offer_at)
                    elif offer_at is not None:
                        active_chain_window['last_offer_at'] = offer_at
                    active_chain_window['offer_count'] += 1
                    active_chain_window['targets'].update(chain_targets)
                    active_chain_window['offer_times'].append(offer_at)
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
            input_window = None
            if f.get('action') in chain_actions:
                input_offer_val = f.get('captured_at')
                if _is_number(input_offer_val):
                    input_window = _match_chain_window_by_offer(
                        chain_window_records, float(input_offer_val)
                    )
                elif active_chain_window is not None and not active_chain_window['closed']:
                    input_window = active_chain_window
                if input_window is not None:
                    input_window['chain_inputs'].append(
                        {
                            'line': ev.line_number,
                            'action': f.get('action'),
                            'target': f.get('target'),
                            'outcome': outcome,
                            'acknowledged': acked,
                        }
                    )
            if acked is True:
                sent_at = None
                for time_key in ('submitted_at', 'attempted_at'):
                    sent_val = f.get(time_key)
                    if _is_number(sent_val):
                        sent_at = float(sent_val)
                        break
                latest_prompt_ack = {
                    'action': f.get('action'),
                    'target': f.get('target'),
                    'sent_at': sent_at,
                    'input_window': input_window if f.get('action') in chain_actions else None,
                }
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
        elif ev.event == 'prompt_hud':
            hud_capture_val = f.get('captured_at')
            hud_captured_at = float(hud_capture_val) if _is_number(hud_capture_val) else ts
            prompt_hud_outcomes.append(
                {
                    'line': ev.line_number,
                    'target': f.get('target'),
                    'front': f.get('front'),
                    'outcome': f.get('outcome'),
                    'captured_at': hud_captured_at,
                }
            )
            hud_target = f.get('target')
            sent_at = latest_prompt_ack.get('sent_at') if latest_prompt_ack is not None else None
            if (
                latest_prompt_ack is not None
                and isinstance(hud_target, str)
                and bool(hud_target)
                and hud_target == latest_prompt_ack['target']
                and _is_number(hud_capture_val)
                and _is_number(sent_at)
                and float(hud_capture_val) > float(sent_at)
            ):
                input_window = latest_prompt_ack['input_window']
                if input_window is not None:
                    input_window['prompt_hud_outcome'] = f.get('outcome')
                    input_window['prompt_hud_at'] = float(hud_capture_val)
                latest_prompt_ack = None
        elif ev.event == 'prompt_rejected':
            reason = str(f.get('reason', 'unknown'))
            prompt_rejection_counts[reason] += 1
            rejection = {
                'line': ev.line_number,
                'phase': f.get('phase'),
                'reason': reason,
                'action': f.get('action'),
                'target': f.get('target'),
                'trigger': f.get('trigger'),
                **_prompt_rejection_timing(f),
            }
            if isinstance(f.get('preflight'), dict):
                rejection['preflight'] = dict(f['preflight'])
            if isinstance(f.get('guard'), dict):
                rejection['guard'] = dict(f['guard'])
            prompt_rejections.append(rejection)
            is_chain_rejection = (
                f.get('action') in chain_actions
                or f.get('trigger') == Battle.STATUS_CHAIN_READY.value
            )
            if is_chain_rejection and active_chain_window is not None:
                active_chain_window['rejections'].append(dict(rejection))
        elif ev.event == 'chain_offer_cleared':
            cleared_val = f.get('captured_at')
            cleared_at = float(cleared_val) if _is_number(cleared_val) else ts
            offer_val = f.get('offer_captured_at')
            offer_ref = float(offer_val) if _is_number(offer_val) else None
            cleared_window = (
                _match_chain_window_by_offer(chain_window_records, offer_ref)
                if offer_ref is not None
                else active_chain_window
            )
            if cleared_window is not None and (
                cleared_window['last_offer_at'] is None
                or cleared_at is None
                or cleared_at >= cleared_window['last_offer_at']
            ):
                was_active = cleared_window is active_chain_window
                if cleared_window['cleared_at'] is None:
                    cleared_window['cleared_at'] = cleared_at
                cleared_window['closed'] = True
                if was_active:
                    active_chain_window = None
                if cleared_window['hud_resumed_at'] is None and (
                    was_active or active_chain_window is None
                ):
                    if (
                        pending_chain_hud_window is None
                        or pending_chain_hud_window is cleared_window
                        or cleared_window['first_offer_line'] >= pending_chain_hud_window['first_offer_line']
                    ):
                        pending_chain_hud_window = cleared_window
        elif ev.event == 'chain_hud_resumed':
            resumed_val = f.get('captured_at')
            resumed_at = float(resumed_val) if _is_number(resumed_val) else None
            offer_val = f.get('offer_captured_at')
            offer_ref = float(offer_val) if _is_number(offer_val) else None
            resumed_window = (
                _match_chain_window_by_offer(chain_window_records, offer_ref)
                if offer_ref is not None
                else (pending_chain_hud_window or active_chain_window)
            )
            if (
                resumed_window is not None
                and resumed_at is not None
                and (
                    resumed_window['last_offer_at'] is None
                    or resumed_at > resumed_window['last_offer_at']
                )
            ):
                resumed_window['closed'] = True
                if (
                    resumed_window['hud_resumed_at'] is None
                    or resumed_at <= resumed_window['hud_resumed_at']
                ):
                    resumed_window['hud_resumed_at'] = resumed_at
                    resumed_window['resumed_front'] = (
                        f.get('front') if isinstance(f.get('front'), str) else None
                    )
                    resumed_window['recovery_source'] = 'chain_hud_resumed'
                if active_chain_window is resumed_window:
                    active_chain_window = None
                if pending_chain_hud_window is resumed_window:
                    pending_chain_hud_window = None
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

    for window in chain_window_records:
        public_window = _chain_window_public(window)
        if window['closed']:
            chain_windows.append(public_window)
            if public_window['controller_ack'] is not True:
                skipped_chains.append(dict(public_window))
        else:
            incomplete_chain_windows.append(
                {
                    'status': 'open_at_eof',
                    'cleared_at': None,
                    'hud_resumed_at': None,
                    'resumed_front': None,
                    'recovery_source': None,
                    'controller_ack': public_window['controller_ack'],
                    'prompt_hud_outcome': public_window['prompt_hud_outcome'],
                    'prompt_hud_at': public_window['prompt_hud_at'],
                    'first_offer_line': public_window['first_offer_line'],
                    'first_offer_at': public_window['first_offer_at'],
                    'last_offer_at': public_window['last_offer_at'],
                    'offer_count': public_window['offer_count'],
                    'targets': public_window['targets'],
                    'rejections': public_window['rejections'],
                    'chain_inputs': public_window['chain_inputs'],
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
                latest_hud_signals = _hud_signals_from_fields(ev.fields, preview.team_names)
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
                        **serialize_step_result(preview, expanded, res, step_idx, observed_signals=step_signals),
                    }
                )
            elif (
                ev.event == 'chain_hud_resumed'
                and isinstance(ev.fields.get('front'), str)
                and ev.fields['front'] in AGENTS
            ):
                latest_hud_sim_ts = sim_ts
                latest_hud_signals = _hud_signals_from_fields(ev.fields, preview.team_names)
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
                        **serialize_step_result(preview, expanded, res, step_idx, observed_signals=step_signals),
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
                    touch_at = ev.fields.get('team_last_touch_at')
                    for k, v in latest_hud_signals.items():
                        if k == Battle.STATUS_OBSERVED_HUD.value:
                            if (
                                _is_number(touch_at)
                                and _is_number(team_obs)
                                and float(team_obs) > 0
                                and float(touch_at) >= float(team_obs)
                            ):
                                continue
                            prompt_signals[k] = (
                                (team_age, v) if team_age is not None else (base_hud_age, v)
                            )
                        elif team_age is not None and k.startswith(('前台-', '后台-')):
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
                            **serialize_step_result(
                                preview, expanded, res, step_idx, observed_signals=prompt_signals
                            ),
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
        'skipped_chains': skipped_chains,
        'chain_windows': chain_windows,
        'incomplete_chain_windows': incomplete_chain_windows,
        'prompt_hud_outcomes': prompt_hud_outcomes,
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
