from __future__ import annotations

import threading
from contextvars import ContextVar
from threading import Lock
from typing import ClassVar

from one_dragon.base.conditional_operation.atomic_op import AtomicOp
from one_dragon.base.conditional_operation.operation_def import OperationDef


class AtomicWait(AtomicOp):
    OP_NAME: ClassVar[str] = '等待秒数'

    def __init__(self, op_def: OperationDef) -> None:
        wait_seconds = op_def.wait_seconds
        if op_def.data is not None and len(op_def.data) > 0:
            wait_seconds = float(op_def.data[0])
        AtomicOp.__init__(self, op_name=f'{AtomicWait.OP_NAME} {wait_seconds:.2f}')
        self.wait_seconds: float = wait_seconds
        self._lock: Lock = Lock()
        self._stop_event: threading.Event = threading.Event()
        self._direct_waits: set[threading.Event] = set()
        self._execution_stop: ContextVar[threading.Event | None] = ContextVar(
            'wait_stop', default=None
        )

    def _take_event(self) -> threading.Event:
        event, self._stop_event = self._stop_event, threading.Event()
        return event

    def for_execution(self) -> _WaitExecution:
        """Reserve cancellation before submitting the worker, including for a reused leaf."""
        with self._lock:
            return _WaitExecution(self, self._take_event())

    def execute(self) -> None:
        event = self._execution_stop.get()
        if event is not None:
            event.wait(timeout=self.wait_seconds)
            return

        # Direct calls share stop() on the original operation. A later call
        # must not reset the signal while an earlier caller is waking up.
        with self._lock:
            event = self._take_event()
            self._direct_waits.add(event)
        try:
            event.wait(timeout=self.wait_seconds)
        finally:
            with self._lock:
                self._direct_waits.remove(event)

    def stop(self) -> None:
        with self._lock:
            for event in self._direct_waits:
                event.set()


class _WaitExecution(AtomicOp):
    """Keep the original wait and its clock binding while isolating concurrent runs."""

    def __init__(self, operation: AtomicWait, stop_event: threading.Event) -> None:
        super().__init__(operation.op_name)
        self._operation = operation
        self._stop_event = stop_event

    def execute(self) -> None:
        token = self._operation._execution_stop.set(self._stop_event)
        try:
            self._operation.execute()
        finally:
            self._operation._execution_stop.reset(token)

    def stop(self) -> None:
        self._stop_event.set()
