"""A single native action guarded by a recent detection at execution time."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from threading import TIMEOUT_MAX, Event, RLock
from typing import TYPE_CHECKING, Any

from one_dragon.base.conditional_operation.atomic_op import AtomicOp
from one_dragon.base.conditional_operation.operation_def import OperationDef
from zzz_od.auto_battle.atomic_op.btn_quick_assist import AtomicBtnQuickAssist
from zzz_od.auto_battle.atomic_op.btn_switch_agent import AtomicBtnSwitchAgent
from zzz_od.auto_battle.atomic_op.wait import AtomicWait
from zzz_od.auto_battle.auto_battle_state import BattleStateEnum as Battle
from zzz_od.controller.button_dispatch import ButtonDispatch
from zzz_od.game_data.agent import AgentEnum

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from zzz_od.auto_battle.auto_battle_context import AutoBattleContext

# Bound how long a single missing prompt can delay the rest of a matched leaf.
MAX_WAIT_SECONDS = 5.0
_SIGNALS = (
    Battle.STATUS_QUICK_ASSIST_READY.value,
    Battle.STATUS_SPECIAL_READY.value,
    Battle.STATUS_ULTIMATE_READY.value,
)
_ATTACKS = (
    Battle.BTN_SWITCH_NORMAL_ATTACK.value,
    Battle.BTN_SWITCH_SPECIAL_ATTACK.value,
)
_SWITCHES = (
    Battle.BTN_SWITCH_NEXT.value,
    Battle.BTN_SWITCH_PREV.value,
    AtomicBtnSwitchAgent.OP_NAME,
)


@dataclass(frozen=True)
class ConditionalStepSpec:
    state: str
    mode: str
    timeout: float
    operation: dict[str, Any]


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('Remove duplicate operation fields.')
    return result


def _positive(value: Any) -> bool:
    return type(value) in (int, float) and 0 < value <= TIMEOUT_MAX


def _check_action(
    action: dict[str, Any], state: str, team_names: Sequence[str]
) -> None:
    name = action.get('op_name')
    if name == AtomicWait.OP_NAME:
        if set(action) != {'op_name', 'seconds'} or not _positive(action['seconds']):
            raise ValueError(
                'Use only a positive finite seconds value for a fixed wait.'
            )
        return

    fields = {'op_name', 'post_delay'}
    if name in _ATTACKS:
        if 'way' in action:
            fields.add('way')
        if action.get('way') == '按下':
            fields.add('press')
            if not _positive(action.get('press')):
                raise ValueError('Enter a positive finite press duration.')
        elif action.get('way', '点按') != '点按':
            raise ValueError('Choose a tap or a timed press.')
    elif name == AtomicBtnQuickAssist.OP_NAME:
        if state != Battle.STATUS_QUICK_ASSIST_READY.value:
            raise ValueError('Quick Assist requires its own prompt.')
    elif name in _SWITCHES:
        agents = {entry.value.agent_name for entry in AgentEnum}
        if (
            not isinstance(team_names, (list, tuple))
            or not 2 <= len(team_names) <= 3
            or not all(isinstance(item, str) and item in agents for item in team_names)
            or len(set(team_names)) != len(team_names)
        ):
            raise ValueError('Select a team of two or three distinct agents to switch.')
        if name == AtomicBtnSwitchAgent.OP_NAME:
            fields.add('agent_name')
            if action.get('agent_name') not in team_names:
                raise ValueError('Select a switch target on the team.')
    else:
        raise ValueError('Choose one supported attack, assist, switch or fixed wait.')
    if set(action) != fields or action.get('post_delay') != 0.1:
        raise ValueError('Use post_delay 0.1 and remove extra fields including repeat.')


def parse_conditional_step(
    operation: dict[str, Any], team_names: Sequence[str]
) -> ConditionalStepSpec:
    """Validate the entire native wrapper, including its one JSON operation."""
    if (
        not isinstance(operation, dict)
        or set(operation) != {'op_name', 'data'}
        or operation['op_name'] != 'conditional_step'
    ):
        raise ValueError('Use only op_name conditional_step and data.')
    data = operation['data']
    if (
        not isinstance(data, list)
        or len(data) != 4
        or not all(isinstance(part, str) for part in data)
    ):
        raise ValueError(
            'Supply four strings for state, mode, timeout and JSON action.'
        )
    state, mode, seconds, encoded = data
    if state not in _SIGNALS:
        raise ValueError('Choose the Quick Assist, Special or Ultimate ready signal.')
    if mode == 'skip' and seconds == '0':
        timeout = 0.0
    elif mode == 'wait':
        try:
            timeout = float(seconds)
        except ValueError as exc:
            raise ValueError('Enter a numeric wait timeout.') from exc
        if not 0 < timeout <= MAX_WAIT_SECONDS:
            raise ValueError(
                f'Wait must be positive and at most {MAX_WAIT_SECONDS:g} seconds.'
            )
    else:
        raise ValueError(
            'Choose skip with timeout "0" or wait with a positive timeout.'
        )
    try:
        action = json.loads(encoded, object_pairs_hook=_unique_fields)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ValueError('Encode one operation as a JSON object.') from exc
    if not isinstance(action, dict):
        raise ValueError('Encode one operation as a JSON object.')
    _check_action(action, state, team_names)
    return ConditionalStepSpec(state, mode, timeout, action)


class AtomicConditionalStep(AtomicOp):
    """A stop is permanent for this execution, even before the worker starts."""

    def __init__(
        self,
        context: AutoBattleContext,
        spec: ConditionalStepSpec,
        started_at: Callable[[], float],
    ) -> None:
        super().__init__('conditional_step')
        self.spec: ConditionalStepSpec = spec
        self._context: AutoBattleContext = context
        self._started_at: Callable[[], float] = started_at
        self._cancelled: Event = Event()
        self._lock: RLock = RLock()
        self._held: AtomicOp | None = None
        self._release_error: Exception | None = None

    def for_execution(self) -> AtomicConditionalStep:
        return AtomicConditionalStep(self._context, self.spec, self._started_at)

    def _ready(self) -> bool:
        # A recent detection does not prove that the prompt remains visible.
        service = self._context.state_record_service
        states = {self.spec.state}
        version = service.observation_version(states)
        if version is None:
            return False
        recorder = service.get_state_recorder(self.spec.state)
        if recorder is None:
            return False
        timestamp = recorder.last_record_time
        return (
            timestamp > 0
            and timestamp >= self._started_at()
            and 0 <= time.time() - timestamp <= 1
            and version == service.observation_version(states)
        )

    def execute(self) -> bool | None:
        deadline = time.monotonic() + self.spec.timeout
        while not self._cancelled.is_set():
            if self.spec.mode == 'wait' and time.monotonic() >= deadline:
                return
            if self._ready():
                dispatched = self._dispatch(deadline)
                if dispatched is None:
                    return False
                if dispatched:
                    return
            if self.spec.mode == 'skip':
                return
            self._cancelled.wait(min(0.01, max(0.0, deadline - time.monotonic())))

    def _can_start(self, deadline: float) -> bool:
        # Lookup itself can outlast the deadline. Only admission is time-limited.
        return (
            self._ready()
            and not self._cancelled.is_set()
            and (self.spec.mode == 'skip' or time.monotonic() < deadline)
        )

    def _dispatch(self, deadline: float) -> bool | None:
        # False preserves the wait deadline if admission failed. None ends the
        # enclosing sequence when an admitted action was rejected.
        action = self.spec.operation.copy()
        if action['op_name'] == AtomicWait.OP_NAME:
            if not self._can_start(deadline):
                return False
            self._cancelled.wait(action['seconds'])
            return True
        # Own both ends of a continuous native press. A blocking timed controller
        # call cannot be locked across stop, and an unlocked call can start after it.
        duration = action.pop('press', None)
        delay = action.pop('post_delay')
        inner = self._context.atomic_op_factory.get_atomic_op(OperationDef(action))
        try:
            with self._lock:
                if not self._can_start(deadline):
                    return False
                if duration is not None:
                    self._held = inner
                with ButtonDispatch(self._cancelled).bind():
                    if inner.execute() is False:
                        return None
            if duration is not None:
                self._cancelled.wait(duration)
        finally:
            with self._lock:
                # Once stop wakes this worker, the cancelling caller owns release.
                if not self._cancelled.is_set():
                    try:
                        self._release()
                    except Exception as exc:
                        # Stop can arrive before the worker publishes its failure.
                        self._release_error = exc
                        raise
        self._cancelled.wait(delay)
        return True

    def _release(self) -> None:
        if self._held is not None:
            held, self._held = self._held, None
            held.stop()

    def signal_stop(self) -> None:
        """Reach the child's input checks even while it owns the release lock."""
        self._cancelled.set()

    def stop(self) -> None:
        self.signal_stop()
        with self._lock:
            if self._release_error is not None:
                error, self._release_error = self._release_error, None
                raise error
            self._release()
