import time
from abc import abstractmethod
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import ContextVar
from dataclasses import dataclass
from functools import cached_property, partial
from threading import Event, Lock
from typing import TYPE_CHECKING

from one_dragon.base.conditional_operation.atomic_op import AtomicOp
from one_dragon.base.conditional_operation.execution_info import ExecutionInfo
from one_dragon.base.conditional_operation.loader import ConditionalOperatorLoader
from one_dragon.base.conditional_operation.operation_def import OperationDef
from one_dragon.base.conditional_operation.operation_executor import (
    OperationExecutor,
)
from one_dragon.base.conditional_operation.scene import Scene
from one_dragon.base.conditional_operation.state_cal_tree import StateCalNode
from one_dragon.base.conditional_operation.state_record_service import (
    ObservationRecord,
    StateRecordService,
)
from one_dragon.base.conditional_operation.state_recorder import StateRecord
from one_dragon.base.debug.debug_trace_bus import (
    DebugTraceBus,
    DecisionTraceItem,
    TimelineTraceItem,
)
from one_dragon.thread.atomic_int import AtomicInt
from one_dragon.utils import thread_utils
from one_dragon.utils.i18_utils import gt
from one_dragon.utils.log_utils import log

if TYPE_CHECKING:
    from one_dragon.base.operation.run_input_admission import (
        RunInputAdmission,
        RunInputToken,
    )

# 当前运行的场景一个 打断的新场景一个 处理事件更新状态一个
_od_conditional_op_executor = ThreadPoolExecutor(thread_name_prefix='od_conditional_op', max_workers=4)
_normal_input_token: ContextVar['RunInputToken | None'] = ContextVar('normal_input_token', default=None)


@dataclass(frozen=True)
class _QueuedTrigger:
    run_stop: Event
    record: StateRecord
    deferred: bool
    preemption: '_ManagedPreemption | None' = None


@dataclass(eq=False)
class _ManagedPreemption:
    run_stop: Event
    executor: OperationExecutor
    ticket: Future[None]
    claim: object | None
    placeholder: Future[bool]
    ready: bool = False


class ConditionalOperator(ConditionalOperatorLoader):

    def __init__(
        self,
        sub_dir: list[str],
        template_name: str,
        operation_template_sub_dir: list[str],
        state_handler_template_sub_dir: list[str],
        state_record_service: StateRecordService,
        read_from_merged: bool = True,
    ):
        ConditionalOperatorLoader.__init__(
            self,
            sub_dir=sub_dir,
            template_name=template_name,
            operation_template_sub_dir=operation_template_sub_dir,
            state_handler_template_sub_dir=state_handler_template_sub_dir,
            read_from_merged=read_from_merged,
        )
        self.state_record_service: StateRecordService = state_record_service

        self.trigger_2_scene: dict[str, Scene] = {}  # 需要状态触发的场景处理
        self.normal_scene: Scene | None = None  # 不需要状态触发的场景处理
        self.last_trigger_time: dict[int, float] = {}  # 各场景最后一次的触发时间

        self.is_running: bool = False  # 整体是否正在运行
        self.current_execution_info: ExecutionInfo | None = None  # 当前的执行信息
        self.running_executor: OperationExecutor | None = None  # 正在运行的任务
        self.running_executor_cnt: AtomicInt = AtomicInt()  # 统计有

        self._inited: bool = False
        self._task_lock: Lock = Lock()
        self._run_stop: Event = Event()
        self._task_future: Future[bool] | None = None
        self._pending_triggers: dict[str, StateRecord] = {}
        self._managed_preemption: _ManagedPreemption | None = None
        self._input_admission: RunInputAdmission | None = None
        self._input_token: RunInputToken | None = None

    def init(self) -> None:
        """
        完整的初始化流程 可重复调用
        """
        self._inited = False

        self.dispose()
        self.load()
        self.build()
        self.state_record_service.register_operator(self)

        self._inited = True

    def build(self) -> None:
        """
        根据配置数据 构建操作器
        需要先调用  self.load() 加载配置文件
        """
        self.dispose()  # 先把旧的清除掉
        self.trigger_2_scene = {}
        self.normal_scene = None
        self.last_trigger_time = {}

        for scene in self.scenes:
            scene.build(
                state_recorder_getter=self.state_record_service.get_state_recorder,
                op_getter=self.get_atomic_op,
            )
            if len(scene.triggers) > 0:
                for trigger in scene.triggers:
                    self.trigger_2_scene[trigger] = scene
            else:
                self.normal_scene = scene

    def dispose(self) -> None:
        """
        销毁操作器
        """
        self.stop_running()
        self.state_record_service.unregister_operator(self)

    @abstractmethod
    def get_atomic_op(self, op_def: OperationDef) -> AtomicOp:
        """
        获取原子操作 由具体子类实现
        """
        pass

    def start_running_async(self) -> bool:
        """
        异步开始运行
        :return:
        """
        if not self._inited:
            log.error(gt('未完成初始化 无法运行', model='log'))
            return False
        with self._task_lock:
            if self.is_running:
                return False
            managed_start = (self._input_token is not None
                             and getattr(self, '_managed_stop_token', None) is self._input_token)
            request = getattr(self, '_managed_start_request', None) if managed_start else None
            if request is not None:
                request.check_final_start()
                if not self._input_admission.is_open(self._input_token):
                    return False

            self.state_record_service.invalidate_pending_updates()
            if request is not None:
                with request.lock:
                    if not self._input_admission.is_open(self._input_token):
                        return False
                    request.check_final_start()
                    self._run_stop = request.stopped
                    self.is_running = True
                    if self._run_stop.is_set():
                        self.is_running = False
                        return False
            else:
                self._run_stop = Event()
                self.is_running = True
            if self.normal_scene is not None:
                run_stop, input_token = self._run_stop, self._input_token
                managed = input_token is not None and getattr(self, '_managed_stop_token', None) is input_token
                lease = self._input_admission.acquire_lifetime(input_token) if managed else None
                if managed and lease is None:
                    self._end_run()
                    return False

                def run_normal() -> None:
                    context_token = _normal_input_token.set(input_token)
                    try:
                        self._normal_scene_loop(run_stop)
                    finally:
                        _normal_input_token.reset(context_token)

                try:
                    handoff = getattr(self, '_managed_handoff', None) if managed else None
                    future = (_od_conditional_op_executor.submit(run_normal) if handoff is None
                              else handoff.submit_worker(_od_conditional_op_executor, run_normal))
                except Exception:
                    if lease is not None:
                        lease.release(failed=True)
                    self._end_run()
                    raise
                if lease is not None:
                    lease.until_done(future)
                future.add_done_callback(thread_utils.handle_future_result)
        return True

    def _normal_scene_loop(self, run_stop: Event | None = None) -> None:
        input_token = _normal_input_token.get()
        if run_stop is None:
            run_stop = self._run_stop
        normal_scene_id = id(self.normal_scene)
        while True:
            future = None
            idle = False
            with self._task_lock:
                if not self.is_running or run_stop is not self._run_stop:
                    return
                now = time.time()
                elapsed = now - self.last_trigger_time.get(normal_scene_id, 0)
                cooldown = self.normal_scene.interval_seconds - elapsed
                if self._task_future is None and cooldown <= 0:
                    info, idle = self._match_scene(self.normal_scene, now)
                    if info is not None:
                        log.debug(gt('当前场景 主循环 当前条件 {expr_display}', model='log').format(expr_display=info.expr_display))
                        info.priority = self.normal_scene.priority
                        self._emit_debug_decision(
                            trigger="主循环",
                            expression=info.expr_display,
                            status="MATCHED",
                            execution_info=info,
                        )
                        future = self._start_task(info, normal_scene_id, now)

            if future is not None:
                future.add_done_callback(self._on_task_done)
            elif idle and self.is_running and run_stop is self._run_stop:
                self._on_normal_scene_idle(now, input_token)

            if cooldown > 0:
                if run_stop.wait(cooldown):
                    return
            else:
                time.sleep(0.02)

    def _match_scene(self, scene: Scene, now: float) -> tuple[ExecutionInfo | None, bool]:
        """Return a stable first match. A partial observation must not cause an idle attack."""
        version = self.state_record_service.observation_version(scene.usage_states)
        if version is None:
            return None, False
        info = scene.match_execution(now)
        if version != self.state_record_service.observation_version(scene.usage_states):
            return None, False
        return info, info is None

    def _on_normal_scene_idle(self, trigger_time: float, input_token: 'RunInputToken | None' = None) -> None:
        """
        无触发场景匹配时的空闲回调
        :param trigger_time: 本次匹配的触发时间
        """
        pass

    def _trigger_scene(
        self, state_name: str, run_stop: Event | _QueuedTrigger | None = None
    ) -> None:
        queued = run_stop if isinstance(run_stop, _QueuedTrigger) else None
        if queued is not None:
            run_stop = queued.run_stop
        if run_stop is None:
            run_stop = self._run_stop
        preemption_to_start: _ManagedPreemption | None = None
        with self._task_lock:
            if not self.is_running or run_stop is not self._run_stop:
                return
            preemption = getattr(self, '_managed_preemption', None)
            if queued is not None and queued.preemption is not None and queued.preemption is not preemption:
                return
            if preemption is not None:
                if queued is not None and queued.preemption is None:
                    candidate = self.trigger_2_scene.get(state_name)
                    if candidate is not None and self.state_record_service.is_current_event(
                        queued.record, candidate.usage_states, time.time(), deferred=True
                    ):
                        self._pending_triggers[state_name] = queued.record
                if not preemption.ready:
                    return
                records, self._pending_triggers = self._pending_triggers, {}
                self._managed_preemption = None
                if self.running_executor is preemption.executor:
                    self.running_executor = None
                if self._task_future is preemption.placeholder:
                    self._task_future = None
                self.running_executor_cnt.set(0)
                selected: tuple[str, StateRecord, Scene] | None = None
                for name, record in records.items():
                    candidate = self.trigger_2_scene.get(name)
                    if candidate is None or not self.state_record_service.is_current_event(
                        record, candidate.usage_states, time.time(), deferred=True
                    ):
                        continue
                    if selected is None or selected[2].priority is None or (
                        candidate.priority is not None and candidate.priority > selected[2].priority
                    ):
                        selected = name, record, candidate
                if selected is None:
                    return
                state_name, record, _ = selected
                queued = _QueuedTrigger(run_stop, record, True)
            scene = self.trigger_2_scene.get(state_name)
            if scene is None:
                return
            trigger_scene_id = id(scene)

            trigger_time: float = time.time()  # 这里不应该使用事件发生时间 而是应该使用当前的实际操作时间
            last_trigger_time = self.last_trigger_time.get(trigger_scene_id, 0)
            if trigger_time - last_trigger_time < scene.interval_seconds:  # 冷却时间没过 不触发
                return

            new_execution_info, stable_miss = self._match_scene(scene, trigger_time)
            unstable = new_execution_info is None and not stable_miss
            if queued is not None:
                if not self.state_record_service.is_current_event(
                    queued.record, scene.usage_states, time.time(), deferred=queued.deferred or unstable
                ):
                    return
                if unstable:
                    self._pending_triggers[state_name] = queued.record
                    return
            # 若new_execution_info为空，即无匹配state，则不打断当前运行
            if new_execution_info is None:
                return
            new_execution_info.priority = scene.priority

            # Keep the last executor for display, but only a live task has priority.
            if self.running_executor is not None and self.running_executor.running:
                old_priority = self.current_execution_info.priority
                if old_priority is not None and (
                    scene.priority is None or scene.priority <= old_priority
                ):
                    return

            managed = (self._input_token is not None
                       and getattr(self, '_managed_stop_token', None) is self._input_token)
            if managed and self.running_executor is not None:
                if queued is None:
                    return
                self._pending_triggers[state_name] = queued.record
                executor = self.running_executor
                ticket, claim = executor.claim_managed_stop()
                placeholder: Future[bool] = Future()
                preemption_to_start = _ManagedPreemption(run_stop, executor, ticket, claim, placeholder)
                self._managed_preemption = preemption_to_start
                self._task_future = placeholder
            else:
                self._stop_running_task()

                log.debug(gt('当前场景 {state_name} 当前条件 {expr_display}', model='log').format(state_name=state_name, expr_display=new_execution_info.expr_display))
                self._emit_debug_decision(
                    trigger=state_name,
                    expression=new_execution_info.expr_display,
                    status="TRIGGERED",
                    execution_info=new_execution_info,
                )

                new_execution_info.trigger = state_name
                future = self._start_task(new_execution_info, trigger_scene_id, trigger_time)

        # An already finished future runs this callback on the registering thread.
        if preemption_to_start is not None:
            self._start_managed_preemption(preemption_to_start)
        else:
            future.add_done_callback(self._on_task_done)

    def _start_managed_preemption(self, preemption: _ManagedPreemption) -> None:
        token = self._input_token
        admission = self._input_admission

        def fail_locked() -> None:
            if token is not None and admission is not None:
                admission.record_failure(token)
            if self.running_executor is preemption.executor:
                self.running_executor = None
            if self._task_future is preemption.placeholder:
                self._task_future = None
            self.running_executor_cnt.set(0)
            self._end_run()

        def idle_completed(idle: Future[bool]) -> None:
            if not idle.result():
                return
            with self._task_lock:
                if (getattr(self, '_managed_preemption', None) is not preemption
                        or not self.is_running or self._run_stop is not preemption.run_stop):
                    return
                if (token is None or admission is None or self._input_token is not token
                        or self._input_admission is not admission or admission.failed(token)
                        or not admission.is_open(token)):
                    fail_locked()
                    return
                if not admission.resume(token):
                    fail_locked()
                    return
                preemption.ready = True
                if not self._pending_triggers:
                    self._managed_preemption = None
                    if self.running_executor is preemption.executor:
                        self.running_executor = None
                    if self._task_future is preemption.placeholder:
                        self._task_future = None
                    self.running_executor_cnt.set(0)
                    return
                state_name, record = next(iter(self._pending_triggers.items()))
            try:
                self._submit_trigger(state_name, _QueuedTrigger(preemption.run_stop, record, True, preemption))
            except BaseException:
                with self._task_lock:
                    if getattr(self, '_managed_preemption', None) is preemption:
                        fail_locked()
                raise

        def completed(ticket: Future[None]) -> None:
            try:
                ticket.result()
            except BaseException:
                with self._task_lock:
                    if getattr(self, '_managed_preemption', None) is preemption:
                        fail_locked()
                return
            if token is None or admission is None:
                return
            idle = admission.wait_preemption_idle(token, lambda callback: _od_conditional_op_executor.submit(callback))
            idle.add_done_callback(idle_completed)

        preemption.ticket.add_done_callback(completed)
        if preemption.claim is not None:
            try:
                _od_conditional_op_executor.submit(preemption.executor.finish_managed_claim, preemption.claim)
            except BaseException as exc:
                preemption.executor.fail_managed_claim(preemption.claim, exc)

    def _submit_trigger(self, state_name: str, trigger: _QueuedTrigger) -> None:
        token = self._input_token
        managed = token is not None and getattr(self, '_managed_stop_token', None) is token
        lease = self._input_admission.acquire_lifetime(token) if managed else None
        if managed and lease is None:
            return
        try:
            handoff = getattr(self, '_managed_handoff', None) if managed else None
            def action() -> None:
                self._trigger_scene(state_name, trigger)
            future = (_od_conditional_op_executor.submit(action) if handoff is None
                      else handoff.submit_worker(_od_conditional_op_executor, action))
        except BaseException:
            if lease is not None:
                lease.release(failed=True)
            raise
        if lease is not None:
            lease.until_done(future)
        future.add_done_callback(thread_utils.handle_future_result)

    def _start_task(
        self, info: ExecutionInfo, scene_id: int, trigger_time: float
    ) -> Future[bool]:
        """Publish a single owner under the task lock only after submission succeeds."""
        managed = (self._input_token is not None
                   and getattr(self, '_managed_stop_token', None) is self._input_token)
        executor = OperationExecutor(info.op_list, trigger_time, self._input_admission, self._input_token,
                                     managed_cleanup=managed)
        if managed:
            executor.input_handoff = getattr(self, '_managed_handoff', None)
        try:
            future = executor.run_async()
        except Exception:
            self._end_run()
            self.running_executor = None
            raise
        self.current_execution_info = info
        self.running_executor = executor
        self.last_trigger_time[scene_id] = trigger_time
        self._task_future = future
        self.running_executor_cnt.set(1)
        return future

    def _end_run(self) -> None:
        self._pending_triggers.clear()
        self._managed_preemption = None
        if self.is_running:
            self.is_running = False
            self.state_record_service.invalidate_pending_updates()
        self._run_stop.set()

    def stop_running(self) -> None:
        with self._task_lock:
            # Release can publish state. Keep the run occupied until it finishes
            # so a concurrent resume cannot hold the session lock waiting for us.
            try:
                self._stop_running_task()
            finally:
                self._end_run()

    def stop_running_managed(self) -> Future[None] | None:
        with self._task_lock:
            executor = self.running_executor
            self.running_executor = None
            self._task_future = None
            self.running_executor_cnt.set(0)
            self._end_run()
        if executor is not None:
            return executor.stop_managed()
        return None

    def _stop_running_task(self) -> None:
        """Release the previous task before permitting another scene to dispatch."""
        if self.running_executor is None:
            return
        try:
            self.running_executor.stop()
        except Exception:
            self._end_run()
            raise
        finally:
            self.running_executor = None
            self._task_future = None
            self.running_executor_cnt.set(0)

    def _on_task_done(self, future: Future[bool]) -> None:
        with self._task_lock:
            if future is not self._task_future:
                return
            self._task_future = None
            self.running_executor_cnt.set(0)
            if future.cancelled() or future.exception() is not None:
                self._end_run()
                self.running_executor = None

    @cached_property
    def usage_states(self) -> set[str]:
        """
        获取使用的状态 需要init之后使用
        Returns:
            set[str]: 当前操作器所用到的全部状态
        """
        states: set[str] = set()
        if self.normal_scene is not None:
            states = states.union(self.normal_scene.usage_states)
        if self.trigger_2_scene is not None:
            for event_id, scene in self.trigger_2_scene.items():
                states.add(event_id)
                states = states.union(scene.usage_states)
        return states

    @property
    def batch_update_states(self) -> Callable[[list[StateRecord]], None]:
        # The record service queues this bound callback before it runs on a worker.
        return partial(self._batch_update_states, self._run_stop)

    def _batch_update_states(
        self, run_stop: Event, state_records: list[StateRecord]
    ) -> None:
        """
        批量更新多个状态后的回调
        然后看是否需要触发对应的场景 清除状态的不进行触发
        只触发优先级最高的一个
        多个相同优先级时 随机触发一个
        没有场景需要触发时 判断是否符合当前运行指令的打断 如果符合 则打断
        :param state_records: 状态记录列表
        :return:
        """
        if not self.is_running or run_stop is not self._run_stop:
            return

        top_priority_scene: Scene | None = None
        top_priority_record: StateRecord | None = None

        # A completed observation already has a generation-bound callback.
        # Drain pending events once, under the same lock as admission, even
        # when the entire publication happened during the original match.
        pending: dict[str, StateRecord] = {}
        if any(isinstance(record, ObservationRecord) for record in state_records):
            with self._task_lock:
                if not self.is_running or run_stop is not self._run_stop:
                    return
                if getattr(self, '_managed_preemption', None) is None:
                    pending, self._pending_triggers = self._pending_triggers, {}
            if pending:
                state_records = [*state_records, *pending.values()]

        for state_record in state_records:
            state_name = state_record.state_name
            state_recorder = self.state_record_service.get_state_recorder(state_name)
            if state_recorder is None:
                continue
            if state_record.is_clear:
                continue

            # 找优先级最高的场景
            scene = self.trigger_2_scene.get(state_name)
            if scene is None:
                continue
            if pending.get(state_name) is state_record and not self.state_record_service.is_current_event(
                state_record, scene.usage_states, time.time(), deferred=True
            ):
                continue

            replace = False
            if top_priority_scene is None or top_priority_scene.priority is None:
                replace = True
            elif scene.priority is None:  # 可随意打断
                pass
            elif scene.priority > top_priority_scene.priority:  # 新触发场景优先级更高
                replace = True

            if replace:
                top_priority_scene = scene
                top_priority_record = state_record

        # A deferred trigger must not suppress the new frame's interrupt check.
        deferred = (
            top_priority_record is not None
            and pending.get(top_priority_record.state_name) is top_priority_record
        )
        interrupt_preemption: _ManagedPreemption | None = None
        if top_priority_record is None or deferred:
            # 没有场景需要触发 看是否需要打断当前操作
            with self._task_lock:
                if not self.is_running or run_stop is not self._run_stop:
                    return
                interrupt: bool = False
                snapshot: list[str] = []
                if (self.running_executor is not None and self.running_executor.running
                        and self.current_execution_info.interrupt_cal_tree is not None):
                    now = time.time()
                    tree = self.current_execution_info.interrupt_cal_tree
                    version = self.state_record_service.observation_version(tree.usage_states)
                    if (version is not None and tree.in_time_range(now)
                            and version == self.state_record_service.observation_version(tree.usage_states)):
                        interrupt = True
                        snapshot = self._state_snapshot(self.current_execution_info.interrupt_cal_tree, now)
                        log.debug(gt('复合中断条件满足，执行中断\n%(v)s', model='log'), {'v': '\n'.join(snapshot)})
                if interrupt:
                    managed = (self._input_token is not None
                               and getattr(self, '_managed_stop_token', None) is self._input_token)
                    if managed and self.running_executor is not None:
                        executor = self.running_executor
                        ticket, claim = executor.claim_managed_stop()
                        placeholder: Future[bool] = Future()
                        interrupt_preemption = _ManagedPreemption(run_stop, executor, ticket, claim, placeholder)
                        self._managed_preemption = interrupt_preemption
                        self._task_future = placeholder
                    else:
                        self._stop_running_task()
                    bus = self._get_debug_trace_bus()
                    if bus is not None and bus.enabled:
                        bus.add_decision(
                            DecisionTraceItem(
                                source=self.__class__.__name__,
                                trigger="中断",
                                expression="复合中断条件满足",
                                operation=self._op_list_summary(self.current_execution_info),
                                status="执行中断",
                            )
                        )
                    self._emit_debug_timeline(
                        category="decision",
                        title="触发中断",
                        detail=' ; '.join(snapshot),
                        level="WARNING",
                    )

        if interrupt_preemption is not None:
            self._start_managed_preemption(interrupt_preemption)

        if top_priority_record is not None:
            trigger = _QueuedTrigger(run_stop, top_priority_record, deferred)
            self._submit_trigger(top_priority_record.state_name, trigger)

    @staticmethod
    def _state_snapshot(cal_tree: StateCalNode, now: float) -> list[str]:
        """
        把中断条件涉及的状态当前值与距今时间列出来 每行一个状态
        :param cal_tree: 中断条件树
        :param now: 当前时间
        :return: 形如 [蕾米埃尔-虚曜]  v=1  t=0.02s 的行
        """
        lines: list[str] = []
        shown_states: set[str] = set()
        for recorder in cal_tree.usage_recorders:
            # 同一个状态会被父级和子级的中断条件各引用一次 按状态名去重 只保留一行
            if recorder.state_name in shown_states:
                continue
            shown_states.add(recorder.state_name)

            value = '-' if recorder.last_value is None else recorder.last_value
            if recorder.last_record_time == -1:
                time_desc = '-'
            else:
                time_desc = f'{now - recorder.last_record_time:.2f}s'
            lines.append(f'[{recorder.state_name}]  v={value}  t={time_desc}')
        return lines

    def _emit_debug_decision(
        self,
        trigger: str,
        expression: str,
        status: str,
        execution_info: ExecutionInfo,
    ) -> None:
        bus = self._get_debug_trace_bus()
        if bus is None or not bus.enabled:
            return

        op_name = self._op_list_summary(execution_info)
        bus.add_decision(
            DecisionTraceItem(
                source=self.__class__.__name__,
                trigger=trigger,
                expression=expression,
                operation=op_name,
                status=status,
            )
        )
        bus.add_timeline(
            TimelineTraceItem(
                category="decision",
                title=trigger,
                detail=f"{expression} -> {op_name} [{status}]",
                level="INFO",
            )
        )

    def _emit_debug_timeline(
        self,
        category: str,
        title: str,
        detail: str,
        level: str,
    ) -> None:
        bus = self._get_debug_trace_bus()
        if bus is None or not bus.enabled:
            return
        bus.add_timeline(
            TimelineTraceItem(
                category=category,
                title=title,
                detail=detail,
                level=level,
            )
        )

    @staticmethod
    def _op_list_summary(execution_info: ExecutionInfo) -> str:
        names = [getattr(op, "op_name", "-") for op in execution_info.op_list[:3]]
        if len(execution_info.op_list) > 3:
            names.append("...")
        return " | ".join(str(i) for i in names) if names else "-"

    def _get_debug_trace_bus(self) -> DebugTraceBus | None:
        """从当前或嵌套上下文获取调试 trace 总线。"""
        owner = getattr(self, "ctx", None)
        if owner is not None:
            if hasattr(owner, "debug_trace_bus"):
                return owner.debug_trace_bus
            nested = getattr(owner, "ctx", None)
            if nested is not None and hasattr(nested, "debug_trace_bus"):
                return nested.debug_trace_bus
        return None

    @staticmethod
    def after_app_shutdown() -> None:
        """
        整个脚本运行结束后的清理
        """
        _od_conditional_op_executor.shutdown(wait=False, cancel_futures=True)
