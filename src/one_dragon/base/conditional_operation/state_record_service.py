from __future__ import annotations

from abc import ABC, abstractmethod
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from threading import Lock
from typing import TYPE_CHECKING

from one_dragon.base.conditional_operation.state_recorder import (
    StateRecord,
    StateRecorder,
)
from one_dragon.utils import thread_utils

if TYPE_CHECKING:
    from one_dragon.base.conditional_operation.operator import ConditionalOperator


_state_record_service_executor = ThreadPoolExecutor(thread_name_prefix='od_state_record_service', max_workers=16)


class ObservationRecord(StateRecord):
    """Identify the states that must be read from one complete batch."""

    related_states: frozenset[str]


class StateRecordService(ABC):

    def __init__(self) -> None:
        self.op_list: set[ConditionalOperator] = set()
        self._write_lock = Lock()
        self._generation: int = 0
        self._batch_generation: ContextVar[int] = ContextVar('batch_generation')
        self._observed_states: frozenset[str] = frozenset()
        self._observation_version: int = 0
        self._publishing: int = 0
        self._incomplete: bool = False
        self._last_records: dict[str, tuple[StateRecord, int]] = {}

    def is_current_event(
        self, record: StateRecord, states: set[str], now: float, *, deferred: bool
    ) -> bool:
        """Check the original publication, including time spent queued before its callback."""
        recorder = self.get_state_recorder(record.state_name)
        with self._write_lock:
            latest = self._last_records.get(record.state_name)
            if latest is None:
                # A direct operator callback need not publish to the service.
                return not deferred
            current, version = latest
            if current is not record or recorder is None or recorder.last_record_time <= 0:
                return False
            if not deferred and (
                version == self._observation_version or self._observed_states.isdisjoint(states)
            ):
                return True
            # Reassess within the default native state window. The scene
            # still enforces any shorter explicit condition.
            return (
                recorder.last_record_time == record.trigger_time
                and 0 <= now - record.trigger_time <= 1
            )

    def observation_version(self, states: set[str]) -> int | None:
        """A matching version before and after a read excludes overlapping writes."""
        with self._write_lock:
            if self._observed_states.isdisjoint(states):
                return 0
            if self._publishing or self._incomplete:
                return None
            return self._observation_version

    def invalidate_pending_updates(self) -> None:
        """Discard pending writes at a run boundary unless another operator still needs them."""
        with self._write_lock:
            if not any(op.is_running for op in self.op_list.copy()):
                self._generation += 1
                self._observation_version += 1
                # Restarting an operator directly does not reset its recorders.
                # Only a complete replacement can make partial writes usable.
                self._incomplete = self._incomplete or self._publishing > 0
                self._publishing = 0

    def register_operator(self, op: ConditionalOperator):
        """
        注册一个操作器

        Args:
            op: 操作器
        """
        self.op_list.add(op)

    def unregister_operator(self, op: ConditionalOperator):
        """
        注销一个操作器

        Args:
            op: 操作器
        """
        if op in self.op_list:
            self.op_list.remove(op)

    @abstractmethod
    def get_state_recorder(self, state_name: str) -> StateRecorder | None:
        """
        获取状态记录器

        Args:
            state_name: 状态名称

        Returns:
            状态记录器
        """
        pass

    def update_state(self, state_record: StateRecord) -> None:
        """
        更新一个状态
        更新后触发 操作器相应的动作
        """
        self.batch_update_states([state_record])

    def batch_update_states(self, state_records: list[StateRecord]) -> None:
        """
        批量更新多个状态
        更新后触发 操作器相应的动作
        """
        # Bind the callbacks before writing. A stop can separate any two writes.
        generation = self._generation
        callbacks = [op.batch_update_states for op in self.op_list.copy()]
        observation = next((r for r in state_records if isinstance(r, ObservationRecord)), None)
        if observation is not None:
            with self._write_lock:
                if generation != self._generation:
                    return
                self._observed_states = observation.related_states
                self._publishing += 1
        complete = False
        token = self._batch_generation.set(generation)
        try:
            for state_record in state_records:
                self._update_state_recorder(state_record)
            complete = True
        finally:
            self._batch_generation.reset(token)
            if observation is not None:
                with self._write_lock:
                    if generation == self._generation:
                        self._publishing -= 1
                        self._incomplete = not complete
                        self._observation_version += 1

        if generation != self._generation:
            return
        for callback in callbacks:
            future = _state_record_service_executor.submit(callback, state_records)
            future.add_done_callback(thread_utils.handle_future_result)

    def _update_state_recorder(self, new_record: StateRecord) -> StateRecorder | None:
        """
        更新一个状态记录

        Args:
            new_record: 新的状态记录

        Returns:
            更新后的状态记录器
        """
        recorder = self.get_state_recorder(new_record.state_name)
        if recorder is None:
            return None

        # Only serialize the mutation with a change of generation. A delayed
        # batch must not restore a flag or clear a newer record after a restart.
        with self._write_lock:
            if self._batch_generation.get(self._generation) != self._generation:
                return None
            self._last_records[new_record.state_name] = (new_record, self._observation_version)
            if new_record.is_clear:
                recorder.clear_state_record()
            else:
                recorder.update_state_record(new_record)
                if recorder.mutex_list is not None:
                    for mutex_state in recorder.mutex_list:
                        mutex_recorder = self.get_state_recorder(mutex_state)
                        if mutex_recorder is None:
                            continue
                        mutex_recorder.clear_state_record()

        return recorder

    @staticmethod
    def after_app_shutdown() -> None:
        """
        整个脚本运行结束后的清理
        """
        _state_record_service_executor.shutdown(wait=False, cancel_futures=True)
