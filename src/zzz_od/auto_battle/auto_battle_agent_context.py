from __future__ import annotations

import os
import tempfile
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from enum import Enum, auto
from pathlib import Path
from typing import TYPE_CHECKING

import cv2
from cv2.typing import MatLike

from one_dragon.base.conditional_operation.state_record_service import ObservationRecord
from one_dragon.base.conditional_operation.state_recorder import (
    StateRecord,
    StateRecorder,
)
from one_dragon.base.screen.screen_area import ScreenArea
from one_dragon.utils import cal_utils, cv2_utils
from one_dragon.utils.i18_utils import gt
from one_dragon.utils.log_utils import log
from zzz_od.auto_battle.agent_state import agent_state_checker
from zzz_od.auto_battle.agent_state.agent_state_checker import PlayCoverSpecialTrace
from zzz_od.auto_battle.auto_battle_state import BattleStateEnum
from zzz_od.controller.button_dispatch import playcover_trace_enabled, trace_playcover
from zzz_od.game_data.agent import (
    Agent,
    AgentEnum,
    AgentStateCheckWay,
    AgentStateDef,
    AgentTypeEnum,
    CommonAgentStateEnum,
)

if TYPE_CHECKING:
    from one_dragon.base.geometry.rectangle import Rect
    from zzz_od.auto_battle.auto_battle_operator import AutoBattleOperator
    from zzz_od.auto_battle.playcover_prompts import (
        AssistHudRefresh,
        PlayCoverCaptureTiming,
    )
    from zzz_od.context.zzz_context import ZContext

_battle_agent_context_executor = ThreadPoolExecutor(thread_name_prefix='od_battle_agent_context', max_workers=16)

_AGENT_LIST_DIFF_SECONDS: float = 30.0  # 名单持续对不上这个时长就重新全量识别 太短会在换人换位的过渡期反复全量
_VELINA_HUD_TRACE_INTERVAL: float = 2.0
_SPECIAL_TRACE_INTERVAL: float = 1.0
_SPECIAL_TRACE_CROP_LIMIT: int = 6


class AgentCheckResult(Enum):
    OBSERVED = auto()
    INTERVAL = auto()
    BUSY = auto()
    REJECTED = auto()


_agent_state_check_method: dict[AgentStateCheckWay, Callable] = {
    AgentStateCheckWay.COLOR_RANGE_CONNECT: agent_state_checker.check_cnt_by_color_range,
    AgentStateCheckWay.COLOR_RANGE_EXIST: agent_state_checker.check_exist_by_color_range,
    AgentStateCheckWay.BACKGROUND_GRAY_RANGE_LENGTH: agent_state_checker.check_length_by_background_gray,
    AgentStateCheckWay.FOREGROUND_GRAY_RANGE_LENGTH: agent_state_checker.check_length_by_foreground_gray,
    AgentStateCheckWay.FOREGROUND_COLOR_RANGE_LENGTH: agent_state_checker.check_length_by_foreground_color,
    AgentStateCheckWay.TEMPLATE_NOT_FOUND: agent_state_checker.check_template_not_found,
    AgentStateCheckWay.TEMPLATE_FOUND: agent_state_checker.check_template_found,
    AgentStateCheckWay.COLOR_CHANNEL_MAX_RANGE_EXIST: agent_state_checker.check_exist_by_color_channel_max_range,
    AgentStateCheckWay.COLOR_CHANNEL_EQUAL_RANGE_CONNECT: agent_state_checker.check_cnt_by_color_channel_equal_range,
}


class FrontReadiness(ObservationRecord):
    """Mark a team update so an older frame cannot overwrite a later switch."""

    # Include the previous front, which the new front clears through mutual
    # exclusion. Quick Assist is a separate observation of a target prompt.
    related_states = frozenset({
        *(f'前台-{entry.value.agent_name}' for entry in AgentEnum),
        *(f'前台-{entry.value}' for entry in AgentTypeEnum if entry != AgentTypeEnum.UNKNOWN),
        '前台-能量', '前台-特殊技可用', '前台-终结技可用',
        *(f'后台-{entry.value.agent_name}' for entry in AgentEnum),
        *(f'后台-1-{entry.value.agent_name}' for entry in AgentEnum),
        *(f'后台-2-{entry.value.agent_name}' for entry in AgentEnum),
        BattleStateEnum.STATUS_SPECIAL_READY.value,
        BattleStateEnum.STATUS_ULTIMATE_READY.value,
        BattleStateEnum.STATUS_OBSERVED_HUD.value,
    })

    def __init__(self, button: BattleStateEnum, timestamp: float, ready: bool) -> None:
        super().__init__(button.value, timestamp, is_clear=not ready)


class AgentInfo:

    def __init__(self, agent: Agent | None, energy: int = 0,
                 special_ready: bool = False,
                 ultimate_ready: bool = False,
                 matched_template_id: str | None = None):
        self.agent: Agent = agent
        self.matched_template_id: str | None = matched_template_id  # 上次成功匹配的模板ID
        self.energy: int = energy  # 能量
        self.special_ready: bool = special_ready  # 特殊技
        self.ultimate_ready: bool = ultimate_ready  # 终结技


class TeamInfo:

    def __init__(self, agent_names: list[str] | None = None):
        self.agent_list: list[AgentInfo] = []

        self.should_check_all_agents: bool = agent_names is None  # 是否应该检查所有角色
        self.agent_list_diff_since: float = 0  # 名单开始持续不一致的时间 0 表示还没开始计
        self.agent_count_max: int = 0  # 全量识别期间认到过的最多人数 用来识别残缺结果
        self.update_agent_lock = threading.Lock()
        self.observed_at: float = 0
        self.switched_at: float = 0
        self.last_touch_at: float = -1
        self.first_frame_after_switch: float = 0
        self.predicted_front: Agent | None = None
        self.agent_update_time: float = 0  # 识别角色的更新时间

        if agent_names is not None:
            for agent_name in agent_names:
                for agent_enum in AgentEnum:
                    if agent_name == agent_enum.value.agent_name:
                        self.agent_list.append(AgentInfo(agent_enum.value))
                        break
        self.confirmed_agent_count: int = len(self.agent_list)

    def update_agent_list(self,
                          current_agent_list: list[tuple[Agent, str | None]],
                          energy_list: list[int],
                          special_list: list[int],
                          ultimate_list: list[int],
                          update_time: float,) -> bool:
        """
        更新角色列表
        :param current_agent_list: 新的角色列表及匹配的模板ID
        :param energy_list: 能量列表
        :param special_list: 特殊技列表
        :param ultimate_list: 终结技列表
        :param update_time: 更新时间
        :return: 本次是否更新了
        """
        with self.update_agent_lock:

            if update_time <= self.last_touch_at:
                return False
            same_as_confirmed: bool = self.is_same_agent_list(current_agent_list)

            if self.should_check_all_agents:
                current_count: int = len(current_agent_list)
                if current_count > self.agent_count_max:
                    # 认出了更多位子 说明之前的结果更不完整 以这次为准
                    self.agent_count_max = current_count
                if current_count < self.agent_count_max:
                    # 比认出过的最多人数还少 说明这次有后台位子没配上
                    # 拿这种残缺名单当基准 全量会提前结束 之后只查这几位 后台就再也认不出来
                    return False

                if same_as_confirmed:
                    # 名单跟已确认的一致 说明认准了 直接退出全量
                    self.should_check_all_agents = False
                    log.debug(gt('停止识别新角色', model='log'))
            else:
                if not same_as_confirmed:
                    if self.agent_list_diff_since == 0:
                        # 名单刚开始对不上 从这一轮开始计时
                        self.agent_list_diff_since = update_time
                    else:
                        diff_seconds = update_time - self.agent_list_diff_since
                        if diff_seconds >= _AGENT_LIST_DIFF_SECONDS:
                            self.should_check_all_agents = True
                            self.agent_list_diff_since = 0
                            self.agent_count_max = 0
                            log.warning(gt('代理人名单持续 %(v).1f 秒对不上，下一次识别重新全量识别所有角色', model='log'), {'v': diff_seconds})
                else:
                    self.agent_list_diff_since = 0

            if not self.should_check_all_agents and not same_as_confirmed:
                # 如果已经确定角色列表了 那识别出来的应该是一样的
                # 不一样的话 就不更新了
                return False

            all_none: bool = True
            for agent, _ in current_agent_list:
                if agent is not None:
                    all_none = False
                    break
            # 没有一个能识别到的话 也不更新
            if all_none:
                return False

            if update_time < self.agent_update_time:  # 可能是过时的截图 这时候不更新
                return False
            if self.observed_at <= self.switched_at < update_time:
                self.first_frame_after_switch = update_time
            self.observed_at = update_time
            self.agent_update_time = update_time

            # log.debug('当前角色列表 %s', [
            #     i.agent.agent_name if i.agent is not None else 'none'
            #     for i in self.agent_list
            # ])

            valid_count = sum(agent is not None for agent, _ in current_agent_list)
            self.confirmed_agent_count = max(self.confirmed_agent_count, valid_count)
            self.agent_list = []
            for i in range(len(current_agent_list)):
                agent, matched_template_id = current_agent_list[i]
                energy = energy_list[i] if i < len(energy_list) else 0
                special_ready = (special_list[i] if i < len(special_list) else 0) > 0
                ultimate_ready = (ultimate_list[i] if i < len(ultimate_list) else 0) > 0
                self.agent_list.append(AgentInfo(agent, energy, special_ready, ultimate_ready, matched_template_id))

            # log.debug('更新后角色列表 %s 更新时间 %.4f',
            #           [i.agent.agent_name if i.agent is not None else 'none' for i in self.agent_list],
            #           update_time)

            return True

    def is_same_agent_list(self, current_agent_list: list[tuple[Agent | None, str | None]]) -> bool:
        """
        是否跟原来的角色列表一致 忽略顺序
        :param current_agent_list:
        :return:
        """
        if self.agent_list is None or current_agent_list is None:
            return False
        if len(self.agent_list) != len(current_agent_list):
            return False
        old_agent_ids = [i.agent.agent_id for i in self.agent_list if i.agent is not None]
        new_agent_ids = [agent.agent_id for agent, _ in current_agent_list if agent is not None]
        if len(old_agent_ids) != len(new_agent_ids):
            return False

        return all(old_agent_id in new_agent_ids for old_agent_id in old_agent_ids)

    def request_check_all_agents(self) -> None:
        """
        请求下一次识别时重新全量匹配所有角色
        """
        with self.update_agent_lock:
            self.should_check_all_agents = True
            self.agent_list_diff_since = 0
            self.agent_count_max = 0

    def _predict_switch(self, agents: list[AgentInfo], update_time: float) -> None:
        self.agent_list = agents
        self.agent_update_time = self.switched_at = update_time
        self.predicted_front = agents[0].agent

    def next_agent_order(self) -> list[AgentInfo]:
        """Compute the intended rotation without changing the current team."""
        known = [info for info in self.agent_list if info.agent is not None]
        unknown = [AgentInfo(None) for info in self.agent_list if info.agent is None]
        return known[1:] + known[:1] + unknown

    def switch_next_agent(self, update_time: float) -> bool:
        with self.update_agent_lock:
            if update_time < self.agent_update_time or not self.agent_list:
                return False
            self._predict_switch(self.next_agent_order(), update_time)
            return True

    def switch_prev_agent(self, update_time: float) -> bool:
        """
        切换到上一个代理人
        :param update_time: 更新时间
        :return: 是否更新了代理人列表
        """
        with self.update_agent_lock:
            if update_time < self.agent_update_time:
                return False

            if self.agent_list is None or len(self.agent_list) == 0:
                return False
            not_none_agent_list = []
            none_cnt: int = 0
            for i in self.agent_list:
                if i.agent is None:
                    none_cnt += 1
                else:
                    not_none_agent_list.append(i)

            next_agent_list = []
            if len(not_none_agent_list) > 0:
                next_agent_list.append(not_none_agent_list[-1])
                for i in range(0, len(not_none_agent_list)-1):
                    next_agent_list.append(not_none_agent_list[i])

            for _ in range(none_cnt):
                next_agent_list.append(AgentInfo(None, 0))
            self._predict_switch(next_agent_list, update_time)

            # log.debug('切换上一个 更新后角色列表 %s 更新时间 %.4f',
            #           [ i.agent.agent_name if i.agent is not None else 'none' for i in self.agent_list],
            #           update_time)

            return True

    def get_agent_pos(self, agent: Agent) -> int:
        """
        获取指定代理人在队伍当前的位置
        :return: 如果存在就返回1~3 不存在就返回0
        """
        for i in range(len(self.agent_list)):
            if self.agent_list[i].agent is None:
                continue
            if self.agent_list[i].agent.agent_id == agent.agent_id:
                return i + 1
        return 0

    def get_agent_pos_by_name(self, agent_name: str) -> int:
        """
        根据代理人名称 获取指定代理人在队伍当前的位置
        :return: 如果存在就返回1~3 不存在就返回0
        """
        switch_agent = None
        for agent_enum in AgentEnum:
            if agent_enum.value.agent_name == agent_name:
                switch_agent = agent_enum.value
                break
        if switch_agent is None:
            return 0

        return self.get_agent_pos(switch_agent)


class CheckAgentState:

    def __init__(
        self, state: AgentStateDef, total: int | None = None, pos: int | None = None,
        special_trace: PlayCoverSpecialTrace | None = None,
    ) -> None:
        self.state: AgentStateDef = state
        self.total: int = total
        self.pos: int = pos
        self.special_trace: PlayCoverSpecialTrace | None = special_trace


@dataclass(frozen=True, slots=True)
class _HudSample:
    captured_at: float
    slots: tuple[str | None, ...]
    voidflare: int | None
    windbloom: int | None
    special_detected: bool | None
    special_published: bool | None
    radiance: int | None = None
    pyre: int | None = None
    ascension: int | None = None

    def fields(self, now: float) -> dict[str, object]:
        front = self.slots[0] if self.slots else None
        fields = {
            'captured_at': self.captured_at,
            'age_ms': round((now - self.captured_at) * 1000),
            'front': front,
            'reserves': self.slots[1:],
            'voidflare': self.voidflare,
            'windbloom': self.windbloom,
            'special_detected': self.special_detected,
            'special_published': self.special_published,
        }
        if front == 'phoenix':
            fields.update(radiance=self.radiance, pyre=self.pyre, ascension=self.ascension)
        elif front == 'remielle' or (front == 'velina' and len(self.slots) > 1 and self.slots[1] == 'remielle'):
            fields['radiance'] = self.radiance
        return fields


class AutoBattleAgentContext:

    def __init__(self, ctx: ZContext):
        self.ctx: ZContext = ctx
        self.team_info: TeamInfo = TeamInfo()
        self._trace_hud_sample: _HudSample | None = None
        self._trace_hud_logged_at: float = 0.0
        self._next_special_trace_at: float = 0.0
        self._special_trace_dir: Path | None = None
        self._special_trace_crop_index: int = 0

        # 识别锁 保证每种类型只有1实例在进行识别
        self._check_agent_lock = threading.Lock()

        # 识别区域 先读取出来 不要每次用的时候再读取
        self.area_agent_3_1: ScreenArea | None = None
        self.area_agent_3_2: ScreenArea | None = None
        self.area_agent_3_3: ScreenArea | None = None
        self.area_agent_2_2: ScreenArea | None = None

        # PlayCover 触控布局下 代理人状态区与桌面布局不一致 识别前先归一化到桌面坐标
        self._playcover_hud_rect: Rect | None = None
        self._standard_hud_rect: Rect | None = None

        # 识别间隔
        self._check_agent_interval: float = 0.5

        # 上一次识别的时间
        self._last_check_agent_time: float = 0
        self._last_ultimate_time: float = 0  # 上次释放终结技的时间

    def init_screen_area(self) -> None:
        # 识别区域 先读取出来 不要每次用的时候再读取
        self.area_agent_3_1: ScreenArea = self.ctx.screen_loader.get_area('战斗画面', '头像-3-1')
        self.area_agent_3_2: ScreenArea = self.ctx.screen_loader.get_area('战斗画面', '头像-3-2')
        self.area_agent_3_3: ScreenArea = self.ctx.screen_loader.get_area('战斗画面', '头像-3-3')
        self.area_agent_2_2: ScreenArea = self.ctx.screen_loader.get_area('战斗画面', '头像-2-2')

        self._playcover_hud_rect = self.ctx.screen_loader.get_area('战斗画面', '代理人状态-PlayCover').rect
        self._standard_hud_rect = self.ctx.screen_loader.get_area('战斗画面', '代理人状态-标准布局').rect

    def init_auto_op(
            self,
            auto_op: AutoBattleOperator,
    ) -> None:
        """
        加载自动战斗操作器时的动作
        """
        self._check_agent_interval = auto_op.check_agent_interval

    def init_battle_agent_context(
            self,
    ) -> None:
        """
        自动战斗前的初始化
        """
        self.team_info: TeamInfo = TeamInfo()
        self._trace_hud_sample = None
        self._trace_hud_logged_at = 0.0
        self._next_special_trace_at = 0.0
        # 上一次识别的时间
        self._last_check_agent_time: float = 0

    def get_possible_agent_list(self) -> list[tuple[Agent, str | None]] | None:
        """
        获取用于匹配的候选角色列表
        """
        check_all: bool = False
        if self.team_info.should_check_all_agents or self.team_info.agent_list is None or len(self.team_info.agent_list) == 0:
            check_all = True
        else:
            for i in self.team_info.agent_list:
                if i.agent is None:
                    check_all = True
                    break
        if check_all:
            return [(agent_enum.value, None) for agent_enum in AgentEnum]
        else:
            return [(i.agent, i.matched_template_id) for i in self.team_info.agent_list if i.agent is not None]

    def check_agent_related(
        self, screen: MatLike, screenshot_time: float, *, timing: PlayCoverCaptureTiming | None = None,
        assist_refresh: AssistHudRefresh | None = None,
    ) -> AgentCheckResult:
        """Recognize the team and publish states with the screenshot timestamp."""
        if timing is not None:
            timing.mark('agent_start_ms')
        if not self._check_agent_lock.acquire(blocking=False):
            if timing is not None:
                timing.fields['agent_result'] = 'lock_busy'
                timing.mark('agent_end_ms')
            return AgentCheckResult.BUSY

        try:
            team = self.team_info
            if assist_refresh is None:
                if screenshot_time - self._last_check_agent_time < cal_utils.random_in_range(self._check_agent_interval):
                    if timing is not None:
                        timing.fields['agent_result'] = 'interval'
                    return AgentCheckResult.INTERVAL
                self._last_check_agent_time = screenshot_time
            elif screenshot_time <= self._last_check_agent_time or not assist_refresh.is_current():
                return AgentCheckResult.REJECTED

            capture_screen = screen
            if self.ctx.is_playcover_touch_ui is True:
                screen = self._normalize_playcover_hud(screen)

            screen_agent_list = self._check_agent_in_parallel(screen)
            if timing is not None:
                timing.mark('agent_portraits_done_ms')
                timing.fields['agent_portraits'] = sum(agent is not None for agent, _ in screen_agent_list)
            if assist_refresh is not None:
                actual_order = tuple(agent.agent_name for agent, _ in screen_agent_list if agent is not None)
                if (len(actual_order) != len(screen_agent_list) or actual_order != assist_refresh.team_order
                        or not assist_refresh.is_current()):
                    return AgentCheckResult.REJECTED
            elif self._should_force_check_all_agents(screen_agent_list):
                self.team_info.request_check_all_agents()
                self._last_check_agent_time = 0

            trace = None
            front = screen_agent_list[0][0] if screen_agent_list else None
            if (front is not None and front.agent_id == 'velina'
                    and screenshot_time >= self._next_special_trace_at and playcover_trace_enabled()):
                self._next_special_trace_at = screenshot_time + _SPECIAL_TRACE_INTERVAL
                trace = PlayCoverSpecialTrace({'route': 'not_evaluated', 'frame_shape': screen.shape})
            energy_state_list, special_state_list, ultimate_state_list, other_state_list = self._check_all_agent_state(
                screen, screenshot_time, screen_agent_list, trace,
            )
            if assist_refresh is not None:
                observed_gauges = {
                    record.state_name for record in other_state_list
                    if record.trigger_time == screenshot_time and record.value is not None and not record.is_clear
                }
                observed_gauges.update(
                    f'{name}-能量' for name, record in zip(assist_refresh.team_order, energy_state_list, strict=False)
                    if record is not None and record.trigger_time == screenshot_time and record.value is not None
                )
                if not assist_refresh.gauges <= observed_gauges or not assist_refresh.is_current():
                    return AgentCheckResult.REJECTED

            update_state_record_list = []
            # 尝试更新代理人列表 成功的话 更新状态记录
            team_observed = team.update_agent_list(
                    screen_agent_list,
                    [(i.value if i is not None else 0) for i in energy_state_list],
                    [(i.value if i is not None else 0) for i in special_state_list],
                    [(i.value if i is not None else 0) for i in ultimate_state_list],
                    screenshot_time)
            if team_observed:
                states = self._get_agent_state_records(screenshot_time, allow_auto_ultimate=assist_refresh is None)
                update_state_record_list.extend(states)
                update_state_record_list.extend(other_state_list)

            battle = self.ctx.auto_battle_context
            service = battle.state_record_service
            if assist_refresh is None:
                service.batch_update_states(update_state_record_list)
            else:
                with service.session_lock:
                    if (not team_observed or not states or team is not self.team_info
                            or not assist_refresh.is_current()):
                        return AgentCheckResult.REJECTED
                    service.batch_update_states(update_state_record_list)
            if timing is not None:
                timing.mark('agent_publish_done_ms')
                timing.fields['agent_result'] = 'team_observed' if team_observed else 'team_rejected'
            if (team_observed and front is not None and screenshot_time >= service.started_at
                    and getattr(battle.auto_op, 'has_targeted_prompts', False)):
                battle.confirm_playcover_prompt(front.agent_name, screenshot_time)
            special = special_state_list[0] if special_state_list else None
            if trace is not None:
                ready = service.latest_trace_record('维琳娜-特殊技可用')
                published = (
                    not ready.is_clear if ready is not None and ready.trigger_time == screenshot_time
                    and ready in update_state_record_list else None
                )
                self._log_special_trace(trace, capture_screen, screenshot_time, special, published)
            if team_observed and playcover_trace_enabled() and self.ctx.is_playcover_touch_ui is True:
                self._record_trace_hud(screen_agent_list, update_state_record_list, screenshot_time, special)
            return AgentCheckResult.OBSERVED if team_observed else AgentCheckResult.REJECTED
        except Exception:
            if timing is not None:
                timing.fields['agent_result'] = 'error'
            log.error(gt('识别画面角色失败', model='log'), exc_info=True)
            return AgentCheckResult.REJECTED
        finally:
            self._check_agent_lock.release()
            if timing is not None:
                timing.mark('agent_end_ms')

    def _log_special_trace(
        self, trace: PlayCoverSpecialTrace, screen: MatLike, captured_at: float, special: StateRecord | None,
        published: bool | None,
    ) -> None:
        lookup = getattr(getattr(self.ctx, 'controller', None), 'special_capture_trace', None)
        crop_path = None
        if trace.crop is not None and os.environ.get('OD_PLAYCOVER_SPECIAL_CROPS') == '1':
            crop_path = self._save_special_trace_crop(trace.crop)
        trace_playcover(
            'special_evaluation', captured_at=captured_at,
            age_ms=round((time.time() - captured_at) * 1000),
            capture=lookup(screen) if lookup is not None else None,
            detected=special.value if special is not None else None,
            published=published, crop_path=crop_path, **trace.fields,
        )

    def _save_special_trace_crop(self, crop: MatLike) -> str | None:
        """Write only the Special ROI to a private, bounded local directory."""
        try:
            if self._special_trace_dir is None:
                self._special_trace_dir = Path(tempfile.mkdtemp(prefix='od-playcover-special-'))
            index = self._special_trace_crop_index
            self._special_trace_crop_index = (index + 1) % _SPECIAL_TRACE_CROP_LIMIT
            path = self._special_trace_dir / f'special-{index}.png'
            if not cv2.imwrite(str(path), cv2.cvtColor(crop, cv2.COLOR_RGB2BGR)):
                log.warning('Could not write PlayCover Special trace crop')
                return None
            return str(path)
        except (OSError, cv2.error) as exc:
            log.warning('Could not write PlayCover Special trace crop (%s)', type(exc).__name__)
            return None

    def _record_trace_hud(
        self, agents: list[tuple[Agent | None, str | None]], readings: list[StateRecord],
        captured_at: float, special: StateRecord | None,
    ) -> None:
        values = {record.state_name: record.value for record in readings}
        front = agents[0][0] if agents else None
        velina_front = front is not None and front.agent_id == 'velina'
        special_detected = (
            special.value > 0
            if velina_front and special is not None and special.value is not None else None
        )
        special_published = None
        if velina_front:
            service = self.ctx.auto_battle_context.state_record_service
            front_record = service.latest_trace_record('前台-维琳娜')
            if front_record is None or front_record.trigger_time != captured_at or front_record not in readings:
                return
            ready = service.latest_trace_record('维琳娜-特殊技可用')
            if ready is not None and ready.trigger_time == captured_at and ready in readings:
                special_published = not ready.is_clear
        sample = _HudSample(
            captured_at, tuple(agent.agent_id if agent is not None else None for agent, _ in agents),
            values.get('蕾米埃尔-虚曜'), values.get('维琳娜-风华'),
            special_detected, special_published,
            radiance=values.get('蕾米埃尔-浮晖'), pyre=values.get('菲欧妮-燔焰'), ascension=values.get('菲欧妮-升变'),
        )
        previous, self._trace_hud_sample = self._trace_hud_sample, sample
        if (previous is None
                or sample.slots != previous.slots
                or sample.voidflare != previous.voidflare
                or sample.windbloom != previous.windbloom
                or sample.special_detected != previous.special_detected
                or sample.special_published != previous.special_published
                or (velina_front and captured_at - self._trace_hud_logged_at >= _VELINA_HUD_TRACE_INTERVAL)
                or self.team_info.first_frame_after_switch == captured_at):
            self._trace_hud_logged_at = captured_at
            trace_playcover('hud_observed', **sample.fields(time.time()))

    def trace_hud_fields(self, now: float) -> dict[str, object]:
        sample = self._trace_hud_sample
        team = self.team_info
        target = team.predicted_front if team.switched_at >= team.observed_at else None
        return {
            **(sample.fields(now) if sample is not None else {'captured_at': None}),
            'pending_target': target.agent_id if target is not None else None,
        }

    def _normalize_playcover_hud(self, screen: MatLike) -> MatLike:
        """
        PlayCover 触控布局的代理人状态区在画面左上角 尺寸与桌面布局不同
        把它缩放后写回桌面布局的位置 复用现成的头像与资源识别区域
        只在副本上修改 其他识别仍用原始画面坐标
        """
        src, dst = self._playcover_hud_rect, self._standard_hud_rect
        if src is None or dst is None:
            return screen
        normalized = screen.copy()
        normalized[dst.y1:dst.y2, dst.x1:dst.x2] = cv2.resize(
            screen[src.y1:src.y2, src.x1:src.x2], (dst.width, dst.height),
        )
        return normalized

    def _should_force_check_all_agents(self, screen_agent_list: list[tuple[Agent | None, str | None]]) -> bool:
        """
        当前处于战斗画面，但一个角色都识别不到时，下一次强制重新全量识别。
        这样可以兼容战斗内队伍循环切换的新模式，同时避免常驻全量识别带来的性能压力。
        """
        if self.team_info.should_check_all_agents:
            return False

        for agent, _ in screen_agent_list:
            if agent is not None:
                return False

        log.debug(gt('当前识别不到任何角色，下一次截图强制重新识别所有角色', model='log'))
        return True

    def _check_agent_in_parallel(self, screen: MatLike) -> list[tuple[Agent, str | None]]:
        """
        并发识别角色
        :return:
        """
        area_rect = [
            self.area_agent_3_1.rect,
            self.area_agent_3_2.rect,
            self.area_agent_3_3.rect,
            self.area_agent_2_2.rect
        ]
        area_img = [cv2_utils.crop_image_only(screen, rect) for rect in area_rect]

        possible_agents = self.get_possible_agent_list()

        result_agent_list: list[tuple[Agent | None, str | None]] = []
        future_list: list[Future | None] = []
        should_check: list[bool] = [True, False, False, False]

        if not self.team_info.should_check_all_agents:
            if len(self.team_info.agent_list) == 3:
                should_check[1] = True
                should_check[2] = True
            elif len(self.team_info.agent_list) == 2:
                should_check[3] = True
        else:
            for i in range(4):
                should_check[i] = True

        for i in range(4):
            if should_check[i]:
                future_list.append(_battle_agent_context_executor.submit(self._match_agent_in, area_img[i], i == 0, possible_agents, area_rect[i]))
            else:
                future_list.append(None)

        for future in future_list:
            if future is None:
                result_agent_list.append((None, None))
                continue
            try:
                result_agent, result_template_id = future.result()
                result_agent_list.append((result_agent, result_template_id))
            except Exception:
                log.error(gt('识别角色头像失败', model='log'), exc_info=True)
                result_agent_list.append((None, None))

        if result_agent_list[1][0] is not None and result_agent_list[2][0] is not None:  # 3人
            current_agent_list = result_agent_list[:3]
        elif result_agent_list[3][0] is not None:  # 2人
            current_agent_list = [result_agent_list[0], result_agent_list[3]]
        else:  # 1人
            current_agent_list = [result_agent_list[0]]

        return current_agent_list

    def _match_agent_in(
        self,
        img: MatLike,
        is_front: bool,
        possible_agents: list[tuple[Agent, str | None]],
        area_rect: Rect,
    ) -> tuple[Agent | None, str | None]:
        """
        在候选列表中匹配角色
        Args:
            img: 裁剪好的头像图片
            is_front: 识别的是否前台角色
            possible_agents: 需要识别的代理人列表
            area_rect: 头像裁剪区域，用于 overlay 识别框坐标偏移

        Returns:
            匹配命中的代理人和对应的皮肤模板
        """
        # 代理人和皮肤多了之后 容易有头像相似度高 因此需要匹配度最高的 见 issue #1695
        best_agent: Agent | None = None
        best_template_id: str | None = None
        best_confidence: float = 0

        prefix = "avatar_1_" if is_front else "avatar_2_"
        # 构造待匹配的模板列表
        # 1. 优先使用上次成功匹配的ID
        # 2. 其他所有可用的模板
        priority_list: list[list[tuple[Agent, str]]] = [[], []]
        for agent, specific_template_id in possible_agents:
            for t_id in agent.template_id_list:
                if specific_template_id is not None and t_id == specific_template_id:
                    priority_list[0].append((agent, t_id))
                else:
                    priority_list[1].append((agent, t_id))

        # 裁剪图匹配时设置 crop_offset，让 overlay 识别框坐标回到原图坐标系 见 crop_and_match_template_binary
        bus = getattr(self.ctx, 'debug_trace_bus', None)
        if bus is not None:
            bus.set_crop_offset(area_rect.x1, area_rect.y1)
        try:
            # 按优先级进行匹配
            for agent_template_list in priority_list:
                for agent, template_id in agent_template_list:
                    template_name = prefix + template_id
                    mrl = self.ctx.tm.match_template(img, "battle", template_name, threshold=0.8)
                    if mrl.max is None:
                        continue
                    if mrl.max.confidence < best_confidence:
                        continue

                    best_agent = agent
                    best_template_id = template_id
                    best_confidence = mrl.max.confidence

                if best_agent is not None:
                    return best_agent, best_template_id
        finally:
            if bus is not None:
                bus.reset_crop_offset()

        return None, None

    def _check_agent_state_in_parallel(
        self, screen: MatLike, screenshot_time: float, agent_state_list: list[CheckAgentState],
    ) -> list[StateRecord | None]:
        """
        并行识别多个角色状态
        :param screen: 游戏画面
        :param screenshot_time: 截图时间
        :param agent_state_list: 需要识别的状态列表
        :return:
        """
        future_list: list[Future] = []
        for state in agent_state_list:
            future_list.append(_battle_agent_context_executor.submit(self._check_agent_state, screen, screenshot_time, state))

        # The first three groups use fixed offsets, including unavailable readings.
        result_list: list[StateRecord | None] = [None] * len(future_list)
        for index, future in enumerate(future_list):
            try:
                result_list[index] = future.result()
            except Exception:
                log.error(gt('识别角色状态失败', model='log'), exc_info=True)

        return result_list

    def _check_agent_state(self, screen: MatLike, screenshot_time: float, to_check: CheckAgentState) -> StateRecord | None:
        """
        识别一个角色状态
        :param screen:
        :param screenshot_time:
        :param to_check: 需要识别的状态
        :return:
        """
        state = to_check.state
        trace = to_check.special_trace
        if self.ctx.is_playcover_touch_ui is True and state in (
            CommonAgentStateEnum.SPECIAL_31.value, CommonAgentStateEnum.SPECIAL_21.value,
        ):
            if trace is not None:
                trace.fields['route'] = 'playcover'
            value = agent_state_checker.check_playcover_front_special(self.ctx, screen, trace)
        elif (self.ctx.is_playcover_touch_ui is True and state.template_id == 'remielle_voidflare'
              and to_check.total == 3 and to_check.pos in (1, 2, 3)):
            value = agent_state_checker.check_playcover_voidflare(self.ctx, screen, state, to_check.pos)
            if value < 0 and to_check.pos in (1, 2):
                return StateRecord(state.state_name, screenshot_time, is_clear=True)
        elif (self.ctx.is_playcover_touch_ui is True and state.template_id == 'remielle_floating_radiance'
              and to_check.total == 3 and to_check.pos in (2, 3)):
            value = agent_state_checker.check_playcover_reserve_radiance(self.ctx, screen, state, to_check.pos)
            if value < 0:
                return StateRecord(state.state_name, screenshot_time, is_clear=True)
        else:
            if trace is not None:
                trace.fields['route'] = 'desktop'
            check_method = _agent_state_check_method[state.check_way]
            value = check_method(ctx=self.ctx, screen=screen, state_def=state, total=to_check.total, pos=to_check.pos)

        if value is not None and value > -1 and value >= state.min_value_trigger_state:
            # 对于切人-冷却和格挡破碎，值为0时视为清除信号
            should_clear = False
            if state.state_name in [CommonAgentStateEnum.SWITCH_BAN.value.state_name,
                                    CommonAgentStateEnum.GUARD_BREAK.value.state_name]:
                if value == 0:
                    should_clear = True

            return StateRecord(state.state_name, screenshot_time, value, is_clear=should_clear)

    def _check_all_agent_state(
        self, screen: MatLike, screenshot_time: float, screen_agent_list: list[tuple[Agent, str | None]],
        special_trace: PlayCoverSpecialTrace | None = None,
    ) -> tuple[list[StateRecord | None], list[StateRecord | None], list[StateRecord | None], list[StateRecord]]:
        """Return energy, Special and Ultimate by slot, then the observed optional states."""
        if screen_agent_list is None or len(screen_agent_list) == 0:
            return [], [], [], []

        total = len(screen_agent_list)
        to_check_list: list[CheckAgentState] = []

        # 能量、特殊技、终结技
        if total == 3:
            energy_state_list = [
                CommonAgentStateEnum.ENERGY_31.value,
                CommonAgentStateEnum.ENERGY_32.value,
                CommonAgentStateEnum.ENERGY_33.value,
            ]
            special_state_list = [
                CommonAgentStateEnum.SPECIAL_31.value,
                CommonAgentStateEnum.SPECIAL_32.value,
                CommonAgentStateEnum.SPECIAL_33.value,
            ]
            ultimate_state_list = [
                CommonAgentStateEnum.ULTIMATE_31.value,
                CommonAgentStateEnum.ULTIMATE_32.value,
                CommonAgentStateEnum.ULTIMATE_33.value,
            ]
        elif len(screen_agent_list) == 2:
            energy_state_list = [
                CommonAgentStateEnum.ENERGY_21.value,
                CommonAgentStateEnum.ENERGY_22.value,
            ]
            special_state_list = [
                CommonAgentStateEnum.SPECIAL_21.value,
                CommonAgentStateEnum.SPECIAL_22.value,
            ]
            ultimate_state_list = [
                CommonAgentStateEnum.ULTIMATE_21.value,
                CommonAgentStateEnum.ULTIMATE_22.value,
            ]
        else:
            energy_state_list = [CommonAgentStateEnum.ENERGY_21.value]
            special_state_list = [CommonAgentStateEnum.SPECIAL_31.value]
            ultimate_state_list = [CommonAgentStateEnum.ULTIMATE_31.value]

        for energy_state in energy_state_list:
            to_check_list.append(CheckAgentState(energy_state))

        for idx, special_state in enumerate(special_state_list):
            to_check_list.append(CheckAgentState(special_state, special_trace=special_trace if idx == 0 else None))

        for ultimate_state in ultimate_state_list:
            to_check_list.append(CheckAgentState(ultimate_state))

        # 角色独有状态
        for idx in range(total):
            agent, _ = screen_agent_list[idx]
            if agent is None:
                continue
            if agent.state_list is None or len(agent.state_list) == 0:
                continue
            for state in agent.state_list:
                to_check_list.append(CheckAgentState(state, total, idx + 1))

        # 格挡破碎
        to_check_list.append(CheckAgentState(CommonAgentStateEnum.GUARD_BREAK.value))
        # 切人-冷却
        to_check_list.append(CheckAgentState(CommonAgentStateEnum.SWITCH_BAN.value))

        # 血量扣减
        if len(screen_agent_list) == 3:
            state = CommonAgentStateEnum.LIFE_DEDUCTION_31.value
        else:
            state = CommonAgentStateEnum.LIFE_DEDUCTION_21.value
        to_check_list.append(CheckAgentState(state))

        all_state_result_list = self._check_agent_state_in_parallel(screen, screenshot_time, to_check_list)
        energy_len = len(energy_state_list)
        special_len = len(special_state_list)
        ultimate_len = len(ultimate_state_list)

        energy_result_list = all_state_result_list[:energy_len]
        special_result_list = all_state_result_list[energy_len:energy_len + special_len]
        ultimate_result_list = all_state_result_list[energy_len + special_len:energy_len + special_len + ultimate_len]
        other_result_list = [
            record for record in all_state_result_list[energy_len + special_len + ultimate_len:]
            if record is not None
        ]

        return energy_result_list, special_result_list, ultimate_result_list, other_result_list

    def finish_next_input(
        self, started: float, order: list[AgentInfo], *, touch: bool, check_agent: bool,
    ) -> list[StateRecord]:
        """Keep the intended target for guards even if a frame arrived during input."""
        team = self.team_info
        outdated_input = False
        # `order` references the AgentInfo objects captured before dispatch. A
        # scan replaces those objects even when it recognizes the same agents,
        # so identity is a precise in-flight roster-change signal.
        dispatched_ids = {id(info) for info in order if info.agent is not None}
        scan_replaced_team = False
        with team.update_agent_lock:
            current_ids = {id(info) for info in team.agent_list if info.agent is not None}
            scan_replaced_team = bool(dispatched_ids) and current_ids != dispatched_ids
            if touch:
                team.last_touch_at = max(team.last_touch_at, started)
            if team.switched_at > started:
                outdated_input = True
            elif team.observed_at > started:
                scan_replaced_team = True
                team.switched_at = started
                team.predicted_front = order[0].agent if order else None
                team.first_frame_after_switch = team.observed_at
            elif scan_replaced_team:
                # A scan that arrived while the input was in flight is more
                # authoritative than the intended rotation. It still is not a
                # post-input HUD observation; the clear records below enforce
                # that boundary separately.
                team.predicted_front = order[0].agent if order else None
                team.first_frame_after_switch = team.observed_at
            elif order:
                team._predict_switch(order, started)
            elif touch:
                team.agent_update_time = team.switched_at = started
                team.predicted_front = None

        if check_agent or touch:
            self._last_check_agent_time = 0
        if not touch:
            if outdated_input:
                return []
            return self._get_agent_state_records(started, switch=True)

        # Publish the invalidation under the battle session lock. The readiness
        # markers let the record service discard the entire older batch if a
        # post-input HUD was already published; an unpublished HUD follows it.
        return [
            FrontReadiness(BattleStateEnum.STATUS_SPECIAL_READY, started, False),
            FrontReadiness(BattleStateEnum.STATUS_ULTIMATE_READY, started, False),
            *(StateRecord(name, started, is_clear=True)
              for name in FrontReadiness.related_states if name.startswith(('前台-', '后台-'))),
            StateRecord(BattleStateEnum.STATUS_OBSERVED_HUD.value, started, is_clear=True),
        ]

    def switch_next_agent(self, update_time: float, update_state: bool = True, check_agent: bool = False) -> list[StateRecord]:
        """
        代理人列表 切换下一个
        :param update_time: 更新时间
        :param update_state: 是否更新状态
        :param check_agent: 下一次截图是否需要识别代理人。普通切人场景可能会切错人（目标代理人还没有离场 没法再次切上场） 需要尽量快识别截图来更正代理人
        """
        if self.team_info.switch_next_agent(update_time):
            if check_agent:
                self._last_check_agent_time = 0
            records = self._get_agent_state_records(update_time, switch=True)
            if update_state:
                self.ctx.auto_battle_context.state_record_service.batch_update_states(records)
            return records
        return []

    def switch_prev_agent(self, update_time: float, update_state: bool = True, check_agent: bool = False) -> list[StateRecord]:
        """
        代理人列表 切换上一个
        :param update_time: 更新时间
        :param update_state: 是否更新状态
        :param check_agent: 下一次截图是否需要识别代理人。普通切人场景可能会切错人（目标代理人还没有离场 没法再次切上场） 需要尽量快识别截图来更正代理人
        """
        if self.team_info.switch_prev_agent(update_time):
            if check_agent:
                self._last_check_agent_time = 0
            records = self._get_agent_state_records(update_time, switch=True)
            if update_state:
                self.ctx.auto_battle_context.state_record_service.batch_update_states(records)
            return records
        return []

    def quick_assist_position(self) -> int:
        """Resolve the prompt without predicting that its input succeeded."""
        # 由于快速支援没法固定是上一个或者下一个 因此要靠快速支援的识别结果来判断是哪个角色
        switch_agent: Agent | None = None
        latest_recorder: StateRecorder | None = None
        for agent_enum in AgentEnum:
            agent = agent_enum.value
            state_name = f'快速支援-{agent.agent_name}'
            state_recorder = self.ctx.auto_battle_context.state_record_service.get_state_recorder(state_name)
            if state_recorder is None or state_recorder.last_record_time <= 0:
                continue

            if latest_recorder is None or state_recorder.last_record_time > latest_recorder.last_record_time:
                latest_recorder = state_recorder
                switch_agent = agent

        return self.team_info.get_agent_pos(switch_agent) if switch_agent else 0

    def switch_quick_assist(self, update_time: float, update_state: bool = True) -> tuple[int, list[StateRecord]]:
        """
        切换到快速支援的角色
        :param update_time: 更新时间
        :param update_state: 是否更新状态
        :return:
        """
        target_agent_pos = self.quick_assist_position()
        if target_agent_pos == 2:  # 在下一个
            return target_agent_pos, self.switch_next_agent(update_time, update_state=update_state)
        elif target_agent_pos == 3:  # 在上一个
            return target_agent_pos, self.switch_prev_agent(update_time, update_state=update_state)
        else:
            return 0, []

    def chain_left(self, update_time: float, update_state: bool = True) -> list[StateRecord]:
        """
        连携技-左
        :return:
        """
        # 由于连携有邦布的存在 因此要特殊判断切换的角色
        chain_name_list = self.get_chain_name()

        # 没有识别到的情况 就默认使用上一个
        if len(chain_name_list) < 1:
            return self.switch_prev_agent(update_time, update_state=update_state)

        if chain_name_list[0] == '邦布':
            agent_name = chain_name_list[1]
        else:
            agent_name = chain_name_list[0]

        # 通过状态重构逻辑强制设置正确的角色状态
        states = self._force_reconstruct_agent_states(agent_name, update_time)

        if update_state:
            self.ctx.auto_battle_context.state_record_service.batch_update_states(states)

        return states

    def chain_right(self, update_time: float, update_state: bool = True) -> list[StateRecord]:
        """
        连携技-右
        :return:
        """
        # 由于连携有邦布的存在 因此要特殊判断切换的角色
        chain_name_list = self.get_chain_name()

        # 有识别到的情况 就默认使用上一个
        if len(chain_name_list) < 2:
            return self.switch_next_agent(update_time, update_state=update_state)

        if chain_name_list[1] == '邦布':
            agent_name = chain_name_list[0]
        else:
            agent_name = chain_name_list[1]

        # 通过状态重构逻辑强制设置正确的角色状态
        states = self._force_reconstruct_agent_states(agent_name, update_time)

        if update_state:
            self.ctx.auto_battle_context.state_record_service.batch_update_states(states)

        return states

    def get_chain_name(self) -> list[str]:
        """
        获取连携的名称
        :return:
        """
        result = []
        all_name_list = ['邦布'] + [agent_enum.value.agent_name for agent_enum in AgentEnum]
        for i in range(1, 3):
            target_name: str | None = None
            latest_recorder: StateRecorder | None = None
            for name in all_name_list:
                state_name = f'连携技-{i}-{name}'
                state_recorder = self.ctx.auto_battle_context.state_record_service.get_state_recorder(state_name)
                if state_recorder is None or state_recorder.last_record_time <= 0:
                    continue

                if latest_recorder is None or state_recorder.last_record_time > latest_recorder.last_record_time:
                    latest_recorder = state_recorder
                    target_name = name

            result.append(target_name)

        return result

    def switch_by_agent_name(self, agent_name: str, update_time: float, update_state: bool = True) -> tuple[int, list[StateRecord]]:
        """
        根据代理人名称进行切换
        :param agent_name:
        :param update_time:
        :param update_state:
        :return: 目标代理人的位置 切换导致的状态更新
        """
        switch_agent = None
        for agent_enum in AgentEnum:
            if agent_enum.value.agent_name == agent_name:
                switch_agent = agent_enum.value
                break
        if switch_agent is None:
            return 0, []

        target_agent_pos = self.team_info.get_agent_pos(switch_agent)
        if target_agent_pos == 2:  # 在下一个
            return target_agent_pos, self.switch_next_agent(update_time, update_state=update_state, check_agent=True)
        elif target_agent_pos == 3:  # 在上一个
            return target_agent_pos, self.switch_prev_agent(update_time, update_state=update_state, check_agent=True)
        else:
            return 0, []

    def _force_reconstruct_agent_states(self, new_front_agent_name: str, update_time: float) -> list[StateRecord]:
        """
        强制重构所有角色状态，确保前台角色状态绝对正确。
        这个方法会重排队伍列表，然后生成所有角色的状态。
        :param new_front_agent_name: 新前台角色的名称
        :param update_time: 更新时间
        :return: 需要应用的状态记录列表
        """
        with self.team_info.update_agent_lock:
            if not self.team_info.agent_list:
                return []

            # 如果目标已经是前台角色，则不进行任何操作
            if (self.team_info.agent_list[0].agent and
                    self.team_info.agent_list[0].agent.agent_name == new_front_agent_name):
                return []

            target_agent_info = None
            other_agent_infos = []
            # 找到目标角色，并将其余角色放入另一个列表
            for agent_info in self.team_info.agent_list:
                if agent_info.agent and agent_info.agent.agent_name == new_front_agent_name:
                    target_agent_info = agent_info
                else:
                    other_agent_infos.append(agent_info)

            # 如果没在队伍里找到目标角色，则不进行任何操作
            if target_agent_info is None:
                return []

            # 构建新的列表，目标角色在第一位
            if update_time < self.team_info.agent_update_time:
                return []
            self.team_info._predict_switch([target_agent_info] + other_agent_infos, update_time)

        # 使用通用的状态生成函数来创建所有更新记录
        return self._get_agent_state_records(update_time, switch=True)

    def readiness_since(self, execution_time: float) -> float:
        """A step following a switch needs a new frame of the intended front."""
        team = self.team_info
        with team.update_agent_lock:
            if not team.switched_at and team.predicted_front is None:
                return 0
            if team.observed_at <= team.switched_at or not team.agent_list:
                return float('inf')
            # A leaf may also have matched the predicted front before the first frame.
            if (execution_time <= team.first_frame_after_switch
                    and team.agent_list[0].agent != team.predicted_front):
                return float('inf')
            return team.observed_at

    def _get_agent_state_records(
        self, update_time: float, switch: bool = False, *, allow_auto_ultimate: bool = True,
    ) -> list[StateRecord]:
        """
        获取代理人相关的状态
        :param update_time:
        :param switch: 是否切换角色
        :return:
        """
        state_records = []
        team = self.team_info
        with team.update_agent_lock:
            if update_time < team.agent_update_time or (not switch and update_time <= team.last_touch_at):
                return []
            agents = team.agent_list
            switched_at = team.switched_at
            last_touch_at = team.last_touch_at
            confirmed_count = team.confirmed_agent_count
            observed = not switch and update_time == team.observed_at and update_time > switched_at
        battle_context = getattr(self.ctx, 'auto_battle_context', None)
        op = getattr(battle_context, 'auto_op', None)
        team_list = getattr(op, 'team_list', None)
        expected_names: tuple[str, ...] = ()
        if (
            isinstance(team_list, list)
            and len(team_list) == 1
            and isinstance(team_list[0], list)
            and all(isinstance(name, str) for name in team_list[0])
        ):
            expected_names = tuple(team_list[0])
        expected_count = len(expected_names) if expected_names else confirmed_count
        observed_ids = [info.agent.agent_id for info in agents if info.agent is not None]
        observed_names = {
            info.agent.agent_name for info in agents if info.agent is not None
        }
        full_observed_lineup = (
            bool(agents)
            and expected_count > 0
            and len(observed_ids) == len(agents) == expected_count
            and len(set(observed_ids)) == len(observed_ids)
            and (not expected_names or observed_names == set(expected_names))
        )
        observed_hud = observed and full_observed_lineup and update_time > last_touch_at
        state_records.append(
            StateRecord(
                BattleStateEnum.STATUS_OBSERVED_HUD.value,
                update_time,
                is_clear=not observed_hud,
            )
        )
        if not observed_hud and not switch:
            fresh_slot1 = (
                {agents[1].agent.agent_name}
                if len(agents) > 1 and agents[1].agent is not None else set()
            )
            fresh_slot2 = (
                {agents[2].agent.agent_name}
                if len(agents) > 2 and agents[2].agent is not None else set()
            )
            fresh_reserves = {
                info.agent.agent_name
                for info in agents[1:]
                if info.agent is not None
            }
            for entry in AgentEnum:
                agent_name = entry.value.agent_name
                if agent_name not in fresh_slot1:
                    state_records.append(StateRecord(f'后台-1-{agent_name}', update_time, is_clear=True))
                if agent_name not in fresh_slot2:
                    state_records.append(StateRecord(f'后台-2-{agent_name}', update_time, is_clear=True))
                if agent_name not in fresh_reserves:
                    state_records.append(StateRecord(f'后台-{agent_name}', update_time, is_clear=True))
        for i, agent_info in enumerate(agents):
            prefix = '前台-' if i == 0 else f'后台-{i}-'
            special_ready = observed and agent_info.agent is not None and agent_info.special_ready
            ultimate_ready = observed and agent_info.agent is not None and agent_info.ultimate_ready
            if i == 0 and not observed:
                # Invalidate the old buttons before publishing a predicted front.
                state_records.append(FrontReadiness(BattleStateEnum.STATUS_SPECIAL_READY, update_time, False))
                state_records.append(FrontReadiness(BattleStateEnum.STATUS_ULTIMATE_READY, update_time, False))

            # 需要识别到角色的状态
            agent = agent_info.agent
            if agent is not None:
                state_records.append(StateRecord(prefix + agent.agent_name, update_time))
                state_records.append(StateRecord(prefix + agent.agent_type.value, update_time))

                if i > 0:
                    state_records.append(StateRecord(f'后台-{agent.agent_name}', update_time))
                if i == 0 and switch:
                    state_records.append(StateRecord(f'切换角色-{agent.agent_name}', update_time))
                    state_records.append(StateRecord(f'切换角色-{agent.agent_type.value}', update_time))

                state_records.append(StateRecord(f'{agent.agent_name}-能量', update_time, agent_info.energy))

                # 只有距离上次切换超过0.3秒才更新终结技和特殊技状态，防止丢失
                if observed and update_time - switched_at >= 0.1:
                    state_records.append(StateRecord(f'{agent.agent_name}-终结技可用', update_time, is_clear=not ultimate_ready))
                    state_records.append(StateRecord(f'{agent.agent_name}-特殊技可用', update_time, is_clear=not special_ready))

            # 特殊技和终结技的按钮
            if i == 0 and observed:
                state_records.append(FrontReadiness(BattleStateEnum.STATUS_SPECIAL_READY, update_time, special_ready))
                state_records.append(FrontReadiness(BattleStateEnum.STATUS_ULTIMATE_READY, update_time, ultimate_ready))

                # 自动释放终结技逻辑
                if (allow_auto_ultimate and ultimate_ready and
                    self.ctx.auto_battle_context.auto_ultimate_enabled and
                    self.ctx.auto_battle_context.auto_op is not None and
                    self.ctx.auto_battle_context.auto_op.is_running):
                    # 前台角色终结技可用，且配置已开启，且自动战斗正在运行
                    if update_time - self._last_ultimate_time > 2.0:  # 冷却时间2秒，防止重复释放
                        agent_name = agent.agent_name if agent is not None else '未知角色'
                        log.info(gt('检测到前台角色 {agent_name} 终结技可用，增加状态[自定义-终结技被强制释放]', model='log').format(agent_name=agent_name))
                        state_records.append(StateRecord('自定义-终结技被强制释放', update_time, is_clear=False))
                        self._last_ultimate_time = update_time

            state_records.append(StateRecord(f'{prefix}能量', update_time, agent_info.energy))
            state_records.append(StateRecord(f'{prefix}特殊技可用', update_time, is_clear=not special_ready))
            state_records.append(StateRecord(f'{prefix}终结技可用', update_time, is_clear=not ultimate_ready))

        return state_records

    def after_app_shutdown(self) -> None:
        """
        App关闭后进行的操作 关闭一切可能资源操作
        """
        _battle_agent_context_executor.shutdown(wait=False, cancel_futures=True)


def _debug_check_agent_in_parallel():
    from one_dragon.utils import debug_utils
    screen = debug_utils.get_debug_image('517195536-d8b386c2-64bf-4261-8903-3a479af4661b')

    from zzz_od.context.zzz_context import ZContext
    ctx = ZContext()
    ctx.init()
    agent_context = AutoBattleAgentContext(ctx)
    agent_context.init_screen_area()
    agent_context.init_battle_agent_context()
    result_list = agent_context._check_agent_in_parallel(screen)
    print(result_list)
    import time
    agent_context.team_info.update_agent_list(result_list, [], [], [], time.time())
    agent_context.team_info.should_check_all_agents = False
    result_list = agent_context._check_agent_in_parallel(screen)
    print(result_list)


if __name__ == '__main__':
    _debug_check_agent_in_parallel()
