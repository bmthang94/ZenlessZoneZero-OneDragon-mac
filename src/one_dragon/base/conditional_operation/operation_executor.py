from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor, wait
from threading import Lock
from typing import TYPE_CHECKING

from one_dragon.base.conditional_operation.atomic_op import AtomicOp
from one_dragon.base.operation.run_input_admission import (
    RunInputRevoked,
    bind_run_input,
)
from one_dragon.utils import thread_utils

if TYPE_CHECKING:
    from one_dragon.base.operation.input_handoff import InputHandoff
    from one_dragon.base.operation.run_input_admission import (
        RunInputAdmission,
        RunInputLease,
        RunInputToken,
    )

# 当前执行1个 新的打断1个 即理论最多2个同时运行
_od_op_task_executor = ThreadPoolExecutor(thread_name_prefix='_od_op_task_executor', max_workers=4)


class _ManagedStop(BaseException):
    def __init__(self, ticket: Future[None], lease: RunInputLease,
                 current: AtomicOp | None, pending: list[AtomicOp]) -> None:
        self.ticket = ticket
        self.lease = lease
        self.current = current
        self.pending = pending


class OperationExecutor:

    input_handoff: InputHandoff | None = None

    def __init__(
        self,
        op_list: list[AtomicOp],
        trigger_time: float,
        input_admission: RunInputAdmission | None = None,
        input_token: RunInputToken | None = None,
        managed_cleanup: bool = False,
    ):
        """
        指令执行器 用于管理如何执行/终止一串指令
        """
        self.op_list: list[AtomicOp] = op_list
        self.trigger_time: float = trigger_time  # 触发时间
        self._input_admission: RunInputAdmission | None = input_admission
        self._input_token: RunInputToken | None = input_token
        self._input_revoked: bool = False
        self._managed_cleanup: bool = managed_cleanup
        self._cleanup_ticket: Future[None] | None = None

        self.running: bool = False
        self._current_op: AtomicOp | None = None  # 当前执行的指令
        self._worker: Future[bool | None] | None = None
        self._failure: Exception | None = None
        self._async_ops: list[AtomicOp] = []  # 执行过异步操作
        self._op_lock: Lock = Lock()  # 操作锁 用于保证stop里的一定是最后执行的op

    def run_async(self) -> Future[bool]:
        self._failure = None
        self.running = True
        lifetime = None
        if self._managed_cleanup and self._input_admission is not None and self._input_token is not None:
            lifetime = self._input_admission.acquire_lifetime(self._input_token)
            if lifetime is None:
                self.running = False
                raise RunInputRevoked('The input run is no longer open')
        try:
            handoff = self.input_handoff
            future = (_od_op_task_executor.submit(self._run) if handoff is None
                      else handoff.submit_worker(_od_op_task_executor, self._run))
        except Exception:
            if lifetime is not None:
                lifetime.release(failed=True)
            self.running = False
            if self._input_admission is not None and self._input_token is not None:
                self._input_admission.record_failure(self._input_token)
            raise
        if lifetime is not None:
            lifetime.until_done(future, false_is_failure=False)
        if self._input_admission is not None and self._input_token is not None:
            admission, token = self._input_admission, self._input_token

            def record_outcome(result: Future[bool]) -> None:
                try:
                    failed = result.cancelled() or (result.result() is False and not self._input_revoked)
                except BaseException:
                    failed = True
                if failed:
                    admission.record_failure(token)

            future.add_done_callback(record_outcome)
        future.add_done_callback(thread_utils.handle_future_result)
        return future

    def _run(self) -> bool:
        try:
            return self._run_body()
        except _ManagedStop as claim:
            self._finish_managed_stop(claim)
            if self._failure is not None:
                raise self._failure from None
            return False

    def _run_body(self) -> bool:
        try:
            for operation in self.op_list:
                with self._op_lock:
                    if not self.running:
                        return False
                    prepare = getattr(type(operation), 'for_execution', None)
                    current = operation if prepare is None else prepare(operation)
                    handoff = self.input_handoff
                    lease = None
                    if self._input_admission is not None:
                        if self._input_token is None:
                            self._stop_ops()
                            return False
                        lease = self._input_admission.acquire(self._input_token)
                        if lease is None:
                            self._input_revoked = True
                            self._stop_ops()
                            return False
                    def execute_current(current: AtomicOp = current) -> bool | None:
                        if self._input_admission is None or self._input_token is None:
                            return current.execute()
                        try:
                            with bind_run_input(self._input_admission, self._input_token):
                                return current.execute()
                        except RunInputRevoked:
                            self._input_revoked = True
                            return None

                    try:
                        worker = (_od_op_task_executor.submit(execute_current) if handoff is None
                                  else handoff.submit_worker(_od_op_task_executor, execute_current))
                    except BaseException:
                        if lease is not None:
                            lease.release(failed=True)
                        raise
                    if lease is not None:
                        lease.until_done(worker)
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
                    if (self._managed_cleanup and self._input_admission is not None
                            and self._input_token is not None and not self._input_admission.is_open(self._input_token)):
                        self._input_revoked = True
                    if self._input_revoked:
                        self._stop_ops()
                        return False
                    if not self.running:
                        return False
                    if result is False:
                        if self._managed_cleanup and self._input_admission is not None and self._input_token is not None:
                            self._input_admission.record_failure(self._input_token)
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
                if self._managed_cleanup and self._input_admission is not None and self._input_token is not None:
                    self._input_admission.record_failure(self._input_token)
                if self.running:
                    self._stop_ops()
            raise

    def _stop_ops(self) -> None:
        """Attempt every release once, including earlier asynchronous presses."""
        if self._managed_cleanup:
            claim = self._claim_managed_stop()
            if claim is not None:
                raise claim
            return
        current, pending = self._claim_stop_ops()
        self._release_stop_ops(current, pending)

    def _claim_managed_stop(self) -> _ManagedStop | None:
        if self._cleanup_ticket is not None:
            return None
        if self._input_admission is None or self._input_token is None:
            raise RuntimeError('Managed cleanup has no input owner')
        lease = self._input_admission.retain_cleanup(self._input_token)
        if lease is None:
            raise RuntimeError('Managed cleanup belongs to a superseded run')
        self._input_admission.pause(self._input_token)
        ticket: Future[None] = Future()
        self._cleanup_ticket = ticket
        current, pending = self._claim_stop_ops()
        return _ManagedStop(ticket, lease, current, pending)

    def _finish_managed_stop(self, claim: _ManagedStop) -> None:
        try:
            self._release_stop_ops(claim.current, claim.pending)
        except BaseException as exc:
            claim.lease.release(failed=True)
            claim.ticket.set_exception(exc)
        else:
            claim.lease.release()
            claim.ticket.set_result(None)

    def _claim_stop_ops(self) -> tuple[AtomicOp | None, list[AtomicOp]]:
        self.running = False
        current, self._current_op = self._current_op, None
        pending, self._async_ops = self._async_ops, []
        self._worker = None
        if current is not None and not current.async_op:
            pending.insert(0, current)
        return current, pending

    def _release_stop_ops(self, current: AtomicOp | None, pending: list[AtomicOp]) -> None:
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

    def stop_managed(self) -> Future[None]:
        ticket, claim = self.claim_managed_stop()
        if claim is not None:
            self._finish_managed_stop(claim)
        return ticket

    def claim_managed_stop(self) -> tuple[Future[None], _ManagedStop | None]:
        with self._op_lock:
            if self._cleanup_ticket is not None:
                return self._cleanup_ticket, None
            self._input_revoked = True
            claim = self._claim_managed_stop()
            return claim.ticket, claim

    def finish_managed_claim(self, claim: _ManagedStop) -> None:
        self._finish_managed_stop(claim)

    def fail_managed_claim(self, claim: _ManagedStop, error: BaseException) -> None:
        claim.lease.release(failed=True)
        claim.ticket.set_exception(error)

    def stop(self) -> bool:
        """Return whether the task had already finished before cancellation."""
        with self._op_lock:
            if self._failure is not None:
                raise self._failure
            if not self.running:
                return True
            worker = self._worker
            current, pending = self._claim_stop_ops()
            self._release_stop_ops(current, pending)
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
