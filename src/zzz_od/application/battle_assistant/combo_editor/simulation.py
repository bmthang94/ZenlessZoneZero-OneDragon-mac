"""Evaluate isolated snapshots through native first-match handlers without Qt."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from functools import partial
from math import isfinite
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

from one_dragon.base.conditional_operation.loader import ConditionalOperatorLoader
from one_dragon.base.conditional_operation.scene import Scene
from one_dragon.base.conditional_operation.state_recorder import (
    StateRecord,
    StateRecorder,
)
from one_dragon.utils.i18_utils import gt
from zzz_od.application.battle_assistant.combo_editor.presentation import (
    Path,
    Preset,
    action_label,
    node_at,
    rule_number,
    section_label,
    signal_label,
)
from zzz_od.application.battle_assistant.combo_editor.rules import expand_preset
from zzz_od.auto_battle.atomic_op.conditional_step import parse_conditional_step
from zzz_od.auto_battle.auto_battle_context import AutoBattleContext

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

    from one_dragon.base.conditional_operation.execution_info import ExecutionInfo
    from one_dragon.base.conditional_operation.state_handler import StateHandler
    from zzz_od.context.zzz_context import ZContext

_EPOCH = 1_800_000_000.0


@dataclass
class Result:
    scene: int | None = None
    path: Path = ()
    checks: dict[Path, str] = field(default_factory=dict)
    operations: list[Preset] = field(default_factory=list)
    attempts: list[str] = field(default_factory=list)
    message: str = ''


class Preview:
    """Simulate completed idle decisions, advancing only configured durations."""

    def __init__(self, data: Preset) -> None:
        source = deepcopy(data)
        loader = ConditionalOperatorLoader(
            ['auto_battle'],
            '',
            ['auto_battle_operation'],
            ['auto_battle_state_handler'],
        )
        self.scenes: list[Scene] = [Scene(item) for item in source.get('scenes', [])]
        teams = source.get('team_list') or []
        self.team_names: list[str] = teams[0] if len(teams) == 1 else []
        loader.scenes = self.scenes
        loader.validate()

        self._recorders: dict[str, StateRecorder] = {}
        self._last_run: dict[int, float] = {}
        self.flags: dict[str, StateRecorder] = {}
        self.clock: float = _EPOCH
        # Construct native atomic operations so unsupported operations fail before
        # preview. The context has no controller and execution is never invoked.
        context = AutoBattleContext(cast('ZContext', SimpleNamespace()))
        factory = partial(
            context.atomic_op_factory.get_atomic_op, team_names=self.team_names
        )
        for scene in self.scenes:
            scene.build(self._recorder, factory)
            for operation in self._operations(scene.handlers):
                if operation.get('op_name') == 'conditional_step':
                    self._recorder(
                        parse_conditional_step(operation, self.team_names).state
                    )
        self.signals: set[str] = set().union(
            *(scene.usage_states for scene in self.scenes)
        )
        self.signals.update(self._recorders)

    @staticmethod
    def _operations(handlers: list[StateHandler]) -> Iterator[Preset]:
        for handler in handlers:
            yield from Preview._operations(handler.sub_handlers)
            yield from (op.original_data for op in handler.operations)

    def _recorder(self, name: str) -> StateRecorder:
        if name not in self._recorders:
            self._recorders[name] = StateRecorder(name)
        return self._recorders[name]

    def reset(self) -> None:
        self.flags.clear()
        self.clock = _EPOCH
        self._last_run.clear()

    def step(
        self, signals: dict[str, tuple[float, int]], events: list[str] | None
    ) -> Result:
        for name, recorder in self._recorders.items():
            recorder.reset_to_initial()
            if name in signals:
                age, value = signals[name]
                recorder.update_state_record(StateRecord(name, self.clock - age, value))
            elif name in self.flags:
                flag = self.flags[name]
                recorder.last_record_time = flag.last_record_time
                recorder.last_value = flag.last_value

        selected = None
        if events is None:
            selected = next(
                (i for i, scene in enumerate(self.scenes) if not scene.triggers), None
            )
        else:
            # Match native record order and priority before checking cooldown or
            # conditions. An event does not fall through to lower-priority scenes.
            for event in events:
                for index, scene in enumerate(self.scenes):
                    if event not in scene.triggers:
                        continue
                    priority = (
                        self.scenes[selected].priority if selected is not None else None
                    )
                    if priority is None or (
                        scene.priority is not None and scene.priority > priority
                    ):
                        selected = index

        if selected is None:
            return Result(message=gt('No eligible scene for this step.'))
        result = Result(scene=selected)
        scene = self.scenes[selected]
        if self.clock - self._last_run.get(selected, 0) < scene.interval_seconds:
            result.message = gt('The selected scene is on cooldown.')
            self.clock = self._last_run[selected] + scene.interval_seconds + 0.000001
            return result

        originals = []
        for index, handler in enumerate(scene.handlers):
            self._observe_handler(handler, (selected, index), result, originals)
        try:
            matched = scene.match_execution(self.clock)
        finally:
            for handler, original in originals:
                handler.match_execution = original
        if matched is None:
            result.message = gt('No matching leaf. This step tried no inputs.')
            self.clock += scene.interval_seconds
            return result

        result.message = gt('First matching leaf selected.')
        self._last_run[selected] = self.clock
        for op in result.operations:
            result.attempts.append(self._attempt(op, self._last_run[selected]))
        # A routine tick waits for its configured interval before checking again.
        if events is None:
            self.clock += scene.interval_seconds
        return result

    def _observe_handler(
        self,
        handler: StateHandler,
        path: Path,
        result: Result,
        originals: list[tuple[StateHandler, object]],
    ) -> None:
        original = handler.match_execution

        def traced(now: float) -> ExecutionInfo | None:
            passes = handler.state_cal_tree.in_time_range(now)
            result.checks[path] = gt('Matched') if passes else gt('False')
            execution = original(now)
            if passes and execution is None:
                result.checks[path] = gt('No matching child')
            if execution is not None and not handler.sub_handlers:
                result.path = path
                result.operations = [op.original_data for op in handler.operations]
            return execution

        originals.append((handler, original))
        handler.match_execution = traced
        for index, child in enumerate(handler.sub_handlers):
            self._observe_handler(child, (*path, index), result, originals)

    def _attempt(self, op: Preset, started: float) -> str:
        if op.get('op_name') == 'conditional_step':
            guard = parse_conditional_step(op, self.team_names)
            recorded = self._recorders[guard.state].last_record_time
            if recorded >= started and 0 <= self.clock - recorded <= 1:
                return self._attempt(guard.operation, started)
            action = action_label(guard.operation)
            signal = signal_label(guard.state)
            if guard.mode == 'wait':
                self.clock += guard.timeout
                return gt(
                    'Timed out after {seconds:g} s waiting for {signal}. Skipped {action}.'
                ).format(
                    seconds=guard.timeout,
                    signal=signal,
                    action=action,
                )
            return gt('Skipped {action}. No recent {signal} in this sequence.').format(
                action=action,
                signal=signal,
            )
        self._apply(op)
        return action_label(op, self.team_names)

    def _apply(self, op: Preset) -> None:
        name = op.get('op_name', '')
        if name in ('设置状态', '清除状态'):
            states = (
                op['data'][:1]
                if 'data' in op
                else (op.get('state_list') or [op.get('state')])
            )
            for state in states:
                recorder = self.flags.setdefault(state, StateRecorder(state))
                if name == '清除状态':
                    recorder.clear_state_record()
                else:
                    data = op.get('data', [])
                    recorder.update_state_record(
                        StateRecord(
                            state,
                            self.clock
                            + (
                                float(data[1])
                                if len(data) > 1
                                else op.get('seconds', 0)
                            ),
                            int(data[2]) if len(data) > 2 else op.get('value'),
                            value_to_add=op.get('add'),
                            trigger_time_add=op.get('seconds_add'),
                        )
                    )
        elif name == '等待秒数':
            self.clock += float(op.get('data', [op.get('seconds', 0)])[0])
        else:
            # Native timed holds and delays are deterministic. Game frame timing,
            # input success, and detected agent changes stay outside the preview.
            self.clock += (
                op.get('pre_delay', 0)
                + (op.get('press') or 0)
                + op.get('post_delay', 0)
            ) * op.get('repeat', 1)


def _normalize_signal_entry(
    raw: object, name: str
) -> tuple[float, int] | None:
    if raw is None or raw is False:
        return None
    if raw is True:
        return (0.0, 1)
    if type(raw) is int:
        return (0.0, raw)
    if isinstance(raw, list) and len(raw) == 2:
        age, value = raw
        if type(age) in (int, float) and isfinite(age) and age >= 0 and type(value) is int:
            return (float(age), value)
        raise ValueError(f'signals.{name}: [age, value] requires nonnegative age and integer value.')
    if isinstance(raw, dict):
        age = raw.get('age', 0.0)
        value = raw.get('value', 1)
        if type(value) is bool:
            if not value:
                return None
            value = 1
        if type(age) not in (int, float) or not isfinite(age) or age < 0:
            raise ValueError(f'signals.{name}.age: enter a finite nonnegative number.')
        if type(value) is not int:
            raise ValueError(f'signals.{name}.value: enter an integer.')
        return (float(age), value)
    raise ValueError(f'signals.{name}: unsupported signal value {raw!r}.')


def _parse_step_payload(
    item: object, index: int, events_override: list[str] | None
) -> tuple[dict[str, tuple[float, int]], list[str] | None, float]:
    if not isinstance(item, dict):
        raise ValueError(f'state step {index}: expected a JSON object.')
    if 'signals' in item or 'events' in item or 'advance' in item:
        allowed = {'signals', 'events', 'advance'}
        extra = set(item) - allowed
        if extra:
            raise ValueError(
                f'state step {index}: unexpected keys {", ".join(sorted(map(str, extra)))}.'
            )
        raw_signals = item.get('signals') or {}
        if not isinstance(raw_signals, dict):
            raise ValueError(f'state step {index}.signals: expected an object.')
        raw_events = item.get('events')
        if raw_events is not None and (
            not isinstance(raw_events, list)
            or not all(isinstance(e, str) and e for e in raw_events)
        ):
            raise ValueError(f'state step {index}.events: expected a list of signal names.')
        advance = item.get('advance', 0.0)
        if type(advance) not in (int, float) or not isfinite(advance) or advance < 0:
            raise ValueError(f'state step {index}.advance: enter a nonnegative number of seconds.')
        events = events_override if events_override is not None else raw_events
    else:
        raw_signals = item
        events = events_override
        advance = 0.0

    parsed_signals: dict[str, tuple[float, int]] = {}
    for key, val in raw_signals.items():
        if not isinstance(key, str) or not key:
            raise ValueError(f'state step {index}: signal names must be non-empty strings.')
        normalized = _normalize_signal_entry(val, key)
        if normalized is not None:
            parsed_signals[key] = normalized
    return parsed_signals, events, float(advance)


def serialize_step_result(
    preview: Preview,
    expanded: Preset,
    result: Result,
    step_index: int,
    observed_signals: Mapping[str, tuple[float, int]] | None = None,
) -> dict[str, Any]:
    """Convert one Preview.step Result into a JSON-serializable report."""
    scene_data = (
        expanded['scenes'][result.scene]
        if result.scene is not None and result.scene < len(expanded.get('scenes', []))
        else None
    )
    leaf = node_at(expanded, result.path) if result.path else None
    active_flags: dict[str, dict[str, Any]] = {}
    for flag_name, rec in sorted(preview.flags.items()):
        if rec.last_record_time > 0:
            active_flags[flag_name] = {
                'age_seconds': round(preview.clock - rec.last_record_time, 6),
                'value': rec.last_value,
            }
    observed_serialized = {
        name: {'age_seconds': age, 'value': value}
        for name, (age, value) in sorted((observed_signals or {}).items())
        if not name.startswith('自定义-')
    }
    checks_serialized = {
        '.'.join(str(part + 1) for part in path): status
        for path, status in result.checks.items()
    }
    return {
        'step': step_index,
        'matched': bool(result.path),
        'scene': result.scene,
        'scene_label': section_label(scene_data) if scene_data is not None else None,
        'triggers': list(scene_data.get('triggers', [])) if scene_data is not None else [],
        'priority': scene_data.get('priority') if scene_data is not None else None,
        'path': list(result.path),
        'rule_number': rule_number(result.path) if result.path else None,
        'debug_name': leaf.get('debug_name') if leaf is not None else None,
        'states': leaf.get('states', '') if leaf is not None else None,
        'message': result.message,
        'operations': deepcopy(result.operations),
        'attempts': list(result.attempts),
        'active_flags': active_flags,
        'observed_signals': observed_serialized,
        'checks': checks_serialized,
    }


def run_simulation(
    preset: Mapping[str, Any],
    state_payload: object,
    *,
    events_override: list[str] | None = None,
) -> dict[str, Any]:
    """Run single-step or multi-step headless simulation on a native preset."""
    expanded = expand_preset(dict(preset))
    preview = Preview(expanded)
    if isinstance(state_payload, list):
        raw_steps = state_payload
    elif isinstance(state_payload, dict) and 'steps' in state_payload:
        if set(state_payload) != {'steps'} or not isinstance(state_payload['steps'], list):
            raise ValueError('state.steps: supply {"steps": [...]} with a non-empty list.')
        raw_steps = state_payload['steps']
    else:
        raw_steps = [state_payload]
    if not raw_steps:
        raise ValueError('state: supply at least one simulation step.')

    results: list[dict[str, Any]] = []
    for idx, raw_step in enumerate(raw_steps, 1):
        signals, events, advance = _parse_step_payload(raw_step, idx, events_override)
        if advance > 0:
            preview.clock += advance
        step_res = preview.step(signals, events)
        results.append(
            serialize_step_result(preview, expanded, step_res, idx, observed_signals=signals)
        )

    if len(results) == 1:
        return {**results[0], 'steps': results}
    return {
        'step_count': len(results),
        'matched_count': sum(1 for item in results if item['matched']),
        'final_step': results[-1],
        'steps': results,
    }
