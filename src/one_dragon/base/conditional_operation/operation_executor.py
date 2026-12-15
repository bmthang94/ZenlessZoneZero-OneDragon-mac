from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor, wait
from threading import Lock
from typing import TYPE_CHECKING

from one_dragon.base.conditional_operation.atomic_op import AtomicOp
from one_dragon.utils import thread_utils

if TYPE_CHECKING:
    from one_dragon.base.operation.input_handoff import InputHandoff

# 当前执行1个 新的打断1个 即理论最多2个同时运行
_od_op_task_executor = ThreadPoolExecutor(thread_name_prefix='_od_op_task_executor', max_workers=4)


class OperationExecutor:

    input_handoff: InputHandoff | None = None

    def __init__(
        self,
        op_list: list[AtomicOp],
        trigger_time: float,
    ):
        """
        指令执行器 用于管理如何执行/终止一串指令
        """
        self.op_list: list[AtomicOp] = op_list
        self.trigger_time: float = trigger_time  # 触发时间

        self.running: bool = False
        self._current_op: AtomicOp | None = None  # 当前执行的指令
        self._worker: Future[bool | None] | None = None
        self._failure: Exception | None = None
        self._async_ops: list[AtomicOp] = []  # 执行过异步操作
        self._op_lock: Lock = Lock()  # 操作锁 用于保证stop里的一定是最后执行的op

    def run_async(self) -> Future[bool]:
        self._failure = None
        self.running = True
        try:
            handoff = self.input_handoff
            future = (_od_op_task_executor.submit(self._run) if handoff is None
                      else handoff.submit_worker(_od_op_task_executor, self._run))
        except Exception:
            self.running = False
            raise
        future.add_done_callback(thread_utils.handle_future_result)
        return future

    def _run(self) -> bool:
        try:
            for operation in self.op_list:
                with self._op_lock:
                    if not self.running:
                        return False
                    prepare = getattr(type(operation), 'for_execution', None)
                    current = operation if prepare is None else prepare(operation)
                    handoff = self.input_handoff
                    worker = (_od_op_task_executor.submit(current.execute) if handoff is None
                              else handoff.submit_worker(_od_op_task_executor, current.execute))
                    self._current_op = current
                    self._worker = worker
                    if current.async_op:
                        self._async_ops.append(current)

                # Stop can return before a blocking native operation finishes.
                while not worker.done():
                    if not self.running:
                        worker.add_done_callback(thread_utils.handle_future_result)
                        return False
                    wait([worker], timeout=0.05)

                with self._op_lock:
                    result = worker.result()
                    if not self.running:
                        return False
                    if result is False:
                        self._stop_ops()
                        return False
                    self._worker = None
                    self._current_op = None

            with self._op_lock:
                finished = self.running
                self.running = False
                self._async_ops.clear()
                return finished
        except Exception as exc:
            with self._op_lock:
                self._failure = exc
                if self.running:
                    self._stop_ops()
            raise

    def _stop_ops(self) -> None:
        """Attempt every release once, including earlier asynchronous presses."""
        self.running = False
        current, self._current_op = self._current_op, None
        pending, self._async_ops = self._async_ops, []
        self._worker = None
        if current is not None and not current.async_op:
            pending.insert(0, current)
        errors: list[Exception] = []
        # A previous press may block in stop() on a resource held by the current
        # worker. Signal that worker first, without reordering the releases.
        if current is not None and current.async_op and len(pending) > 1:
            signal_stop = getattr(type(current), 'signal_stop', None)
            if signal_stop is not None:
                try:
                    signal_stop(current)
                except Exception as exc:
                    errors.append(exc)
        for operation in pending:
            try:
                operation.stop()
            except Exception as exc:
                errors.append(exc)
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise ExceptionGroup('Failed to stop operations', errors)

    def stop(self) -> bool:
        """Return whether the task had already finished before cancellation."""
        with self._op_lock:
            if self._failure is not None:
                raise self._failure
            if not self.running:
                return True
            worker = self._worker
            self._stop_ops()
            # A worker may have failed before the scheduler saw its completion.
            if worker is not None and worker.done():
                worker.result()
            return False

    @staticmethod
    def after_app_shutdown() -> None:
        """
        整个脚本运行结束后的清理
        """
        _od_op_task_executor.shutdown(wait=False, cancel_futures=True)
