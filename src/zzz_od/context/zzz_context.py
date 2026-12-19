from __future__ import annotations

from functools import cached_property

from one_dragon.base.operation.one_dragon_context import OneDragonContext
from one_dragon.base.operation.one_dragon_env_context import ONE_DRAGON_CONTEXT_EXECUTOR
from one_dragon.utils.i18_utils import gt
from one_dragon.utils.log_utils import log
from zzz_od.context.zzz_screen_context import ZScreenContext


class ZContext(OneDragonContext):

    def __init__(self,):

        OneDragonContext.__init__(self)

        self.screen_loader = ZScreenContext(lambda: self.is_playcover_touch_ui)

        # 后续所有用到自动战斗的 都统一设置到这个里面
        from zzz_od.auto_battle.auto_battle_context import AutoBattleContext
        self.auto_battle_context: AutoBattleContext = AutoBattleContext(self)

    @property
    def is_playcover_touch_ui(self) -> bool:
        return getattr(self.controller, 'touch_ui_enabled', False) is True

    #------------------- 需要懒加载的都使用 @cached_property -------------------#

    #------------------- 以下是 游戏/脚本级别的 -------------------#

    @cached_property
    def model_config(self):
        from zzz_od.config.model_config import ModelConfig
        return ModelConfig(self.repo_config)

    @cached_property
    def map_service(self):
        from zzz_od.game_data.map_area import MapAreaService
        return MapAreaService()

    @cached_property
    def compendium_service(self):
        from zzz_od.game_data.compendium import CompendiumService
        return CompendiumService()

    @cached_property
    def world_patrol_service(self):
        from zzz_od.application.world_patrol.world_patrol_service import (
            WorldPatrolService,
        )
        return WorldPatrolService(self)

    @cached_property
    def telemetry(self):
        from zzz_od.telemetry.telemetry_manager import TelemetryManager
        return TelemetryManager(self)

    @cached_property
    def lost_void(self):
        from zzz_od.application.hollow_zero.lost_void.context.lost_void_context import (
            LostVoidContext,
        )
        return LostVoidContext(self)

    @cached_property
    def withered_domain(self):
        from zzz_od.application.hollow_zero.withered_domain.withered_domain_context import (
            WitheredDomainContext,
        )
        return WitheredDomainContext(self)

    #------------------- 以下是 账号实例级别的 需要在 reload_instance_config 中刷新 -------------------#

    @cached_property
    def game_config(self):
        from zzz_od.config.game_config import GameConfig
        return GameConfig(self.current_instance_idx)

    @cached_property
    def team_config(self):
        from zzz_od.config.team_config import TeamConfig
        return TeamConfig(self.current_instance_idx)

    @cached_property
    def battle_assistant_config(self):
        from zzz_od.application.battle_assistant.battle_assistant_config import (
            BattleAssistantConfig,
        )
        return BattleAssistantConfig(self.current_instance_idx)

    def reload_instance_config(self) -> None:
        OneDragonContext.reload_instance_config(self)

        to_clear_props = [
            'game_config',
            'team_config',
            'battle_assistant_config',
        ]
        for prop in to_clear_props:
            if prop in self.__dict__:
                del self.__dict__[prop]

    def _get_win_title(self) -> str:
        """获取当前配置对应的窗口标题"""
        if self.game_account_config.use_custom_win_title:
            return self.game_account_config.custom_win_title
        from one_dragon.base.config.game_account_config import GameRegionEnum
        if self.game_account_config.game_region == GameRegionEnum.CN.value.value \
                or self.game_account_config.game_region == GameRegionEnum.CNB.value.value:
            return '绝区零'
        else:
            return 'ZenlessZoneZero'

    def on_switch_instance(self) -> None:
        """
        切换实例后更新 controller 的窗口标题和账号配置
        """
        from zzz_od.controller.zzz_pc_controller import ZPcController

        controller = self.controller
        if not isinstance(controller, ZPcController):
            return

        new_win_title = self._get_win_title()
        controller.set_window_title(new_win_title)
        controller.sync_game_config(self.game_config)

    def init_controller(self) -> None:
        from one_dragon.base.config.game_account_config import GamePlatformEnum
        if self.game_account_config.platform != GamePlatformEnum.PC.value.value:
            return
        with self._controller_lock:
            if getattr(self, '_controller_shutting_down', False):
                return
            claim = object()
            previous = getattr(self, '_controller', None)
            self._controller_init_claim = claim
            self._controller_init_error = None
        if previous is not None:
            try:
                cleaned = previous.cleanup_after_app_shutdown()
            except Exception:
                self._controller_init_failed(claim, 'controller_cleanup_failed')
                raise
            if cleaned is False:
                on_complete = getattr(previous, 'on_shutdown_complete', None)
                if on_complete is None:
                    self._controller_init_failed(claim, 'controller_cleanup_unavailable')
                    return
                try:
                    on_complete(lambda ok: self._resume_controller_init(claim, previous, ok))
                except Exception:
                    self._controller_init_failed(claim, 'controller_continuation_registration_failed')
                    raise
                return
        self._continue_controller_init(claim, previous)

    def _controller_init_failed(self, claim: object, reason: str) -> None:
        reported = False
        with self._controller_lock:
            if getattr(self, '_controller_init_claim', None) is claim:
                self._controller_init_claim = None
                self._controller_init_error = reason
                reported = True
        if reported:
            log.error('Controller initialization failed: %s', reason)

    def _resume_controller_init(self, claim: object, previous: object, cleaned: bool) -> None:
        if not cleaned:
            self._controller_init_failed(claim, 'controller_cleanup_failed')
            return
        with self._controller_lock:
            valid = (not getattr(self, '_controller_shutting_down', False)
                     and getattr(self, '_controller_init_claim', None) is claim
                     and getattr(self, '_controller', None) is previous)
        if not valid:
            return
        try:
            future = ONE_DRAGON_CONTEXT_EXECUTOR.submit(self._continue_controller_init, claim, previous)
        except Exception:
            self._controller_init_failed(claim, 'controller_continuation_unavailable')
            return

        def report(done) -> None:
            try:
                done.result()
            except Exception:
                log.exception('Deferred controller initialization failed')

        future.add_done_callback(report)

    def _continue_controller_init(self, claim: object, previous: object | None) -> None:
        with self._controller_lock:
            if (getattr(self, '_controller_shutting_down', False)
                    or getattr(self, '_controller_init_claim', None) is not claim
                    or getattr(self, '_controller', None) is not previous):
                return
        candidate = None
        installed = False
        try:
            from zzz_od.controller.zzz_pc_controller import ZPcController
            candidate = ZPcController(
                game_config=self.game_config,
                screenshot_method=self.env_config.screenshot_method,
                standard_width=self.project_config.screen_standard_width,
                standard_height=self.project_config.screen_standard_height,
                keyboard_mouse_controller=self.keyboard_mouse_controller,
            )
            candidate.set_window_title(self._get_win_title())
            with self._controller_lock:
                if (not getattr(self, '_controller_shutting_down', False)
                        and getattr(self, '_controller_init_claim', None) is claim
                        and getattr(self, '_controller', None) is previous):
                    self._controller = candidate
                    self._controller_init_claim = None
                    installed = True
            if not installed:
                return
            log.info(
                gt('游戏窗口检测: 已找到', model='log')
                if candidate.is_game_window_ready
                else gt('游戏窗口检测: 未找到', model='log')
            )
        except Exception:
            self._controller_init_failed(claim, 'controller_construction_failed')
            raise
        finally:
            if candidate is not None and not installed:
                try:
                    cleaned = candidate.cleanup_after_app_shutdown()
                except Exception:
                    with self._controller_lock:
                        self._controller_cleanup_error = 'unused_controller_cleanup_failed'
                    raise
                if cleaned is False:
                    with self._controller_lock:
                        self._controller_cleanup_error = 'unused_controller_cleanup_incomplete'
                    log.error('Unused controller cleanup did not complete')

    def init_for_application(self) -> None:
        self.map_service.reload()  # 传送需要用的数据
        self.compendium_service.reload()  # 快捷手册
        self.auto_battle_context.init_screen_area()  # 自动战斗相关的区域 依赖 ScreenLoader

    def init_others(self) -> None:
        # 本地禁用启动遥测，避免发送设备标识。
        pass

    def after_app_shutdown(self) -> None:
        """
        App关闭后进行的操作 关闭一切可能资源操作
        """
        self._begin_controller_shutdown()
        if hasattr(self, 'telemetry') and self.telemetry:
            self.telemetry.shutdown()

        # 上层清理依赖框架服务(如 StateRecordService)，必须先于框架清理
        self.withered_domain.after_app_shutdown()
        self.auto_battle_context.after_app_shutdown()

        from zzz_od.auto_battle.auto_battle_operator import AutoBattleOperator
        AutoBattleOperator.after_app_shutdown()

        OneDragonContext.after_app_shutdown(self)
