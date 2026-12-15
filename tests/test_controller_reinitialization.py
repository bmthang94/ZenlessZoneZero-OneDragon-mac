import threading
from types import SimpleNamespace

import zzz_od.controller.zzz_pc_controller as pc
from one_dragon.base.config.game_account_config import GamePlatformEnum
from one_dragon.base.controller.pc_controller_base import PcControllerBase
from zzz_od.context.zzz_context import ZContext


def test_fresh_pc_initialization_and_reinitialization_through_context_init(monkeypatch) -> None:
    ctx = object.__new__(ZContext)
    ctx._controller_lock = threading.Lock()
    ctx._controller_shutting_down = False
    ctx._controller_init_claim = None
    ctx.controller = None
    assert ctx._controller is None
    ctx._init_lock = threading.Lock()
    ctx._application_registered = True
    ctx.game_account_config = SimpleNamespace(platform=GamePlatformEnum.PC.value.value)
    ctx.game_config = object()
    ctx.env_config = SimpleNamespace(screenshot_method='fake', is_debug=False, is_gh_proxy=False)
    ctx.project_config = SimpleNamespace(screen_standard_width=1920, screen_standard_height=1080)
    ctx.keyboard_mouse_controller = object()
    ctx.screen_loader = SimpleNamespace(reload=lambda: None)
    ctx.run_context = SimpleNamespace(check_and_update_all_run_record=lambda index: None)
    ctx.current_instance_idx = 1
    ctx.push_service = SimpleNamespace(init_push_channels=lambda: None)
    ctx._get_win_title = lambda: 'fake title'
    ctx.init_ocr = lambda: None
    ctx._load_plugin_screens = lambda: None
    ctx.reload_instance_config = lambda: None
    ctx.init_for_application = lambda: None
    ctx.init_others = lambda: None
    ctx._start_btn_listener = lambda: None
    made = []

    class Candidate:
        def __init__(self, **kwargs):
            self.options = kwargs
            self.title = None
            self.closed = 0
            made.append(self)

        def set_window_title(self, title):
            self.title = title

        def cleanup_after_app_shutdown(self):
            self.closed += 1
            return True

        is_game_window_ready = True

    monkeypatch.setattr(pc, 'ZPcController', Candidate)
    ctx.init()
    assert ctx.ready_for_application and len(made) == 1
    assert ctx.controller is made[0] and made[0].title == 'fake title'
    assert made[0].options == {
        'game_config': ctx.game_config, 'screenshot_method': 'fake',
        'standard_width': 1920, 'standard_height': 1080,
        'keyboard_mouse_controller': ctx.keyboard_mouse_controller,
    }
    ctx.init()
    assert ctx.ready_for_application and len(made) == 2
    assert ctx.controller is made[1] and made[0].closed == 1 and made[1].closed == 0


def test_missing_backing_field_is_treated_as_initial_none(monkeypatch) -> None:
    ctx = object.__new__(ZContext)
    ctx._controller_lock = threading.Lock()
    ctx.game_account_config = SimpleNamespace(platform=GamePlatformEnum.PC.value.value)
    ctx.game_config = object()
    ctx.env_config = SimpleNamespace(screenshot_method=None)
    ctx.project_config = SimpleNamespace(screen_standard_width=1920, screen_standard_height=1080)
    ctx.keyboard_mouse_controller = None
    ctx._get_win_title = lambda: 'fake'

    class Candidate:
        def __init__(self, **kwargs):
            pass

        def set_window_title(self, title):
            pass

        is_game_window_ready = True

    monkeypatch.setattr(pc, 'ZPcController', Candidate)
    ctx.init_controller()
    assert isinstance(ctx.controller, Candidate)


def test_concurrent_controller_initialization_cleans_unused_candidate(monkeypatch) -> None:
    ctx = object.__new__(ZContext)
    ctx._controller_lock = threading.Lock()
    ctx.controller = SimpleNamespace(cleanup_after_app_shutdown=lambda: True)
    ctx.game_account_config = SimpleNamespace(platform=GamePlatformEnum.PC.value.value)
    ctx.game_config = object()
    ctx.env_config = SimpleNamespace(screenshot_method=None)
    ctx.project_config = SimpleNamespace(screen_standard_width=1920, screen_standard_height=1080)
    ctx.keyboard_mouse_controller = None
    ctx._get_win_title = lambda: 'fake'
    entered, proceed = threading.Event(), threading.Event()
    made = []
    errors = []

    class Candidate:
        def __init__(self, **kwargs):
            self.closed = 0
            made.append(self)
            if len(made) == 1:
                entered.set()
                assert proceed.wait(3)

        def set_window_title(self, title):
            pass

        def cleanup_after_app_shutdown(self):
            self.closed += 1
            return True

        is_game_window_ready = True

    monkeypatch.setattr(pc, 'ZPcController', Candidate)

    def initialize():
        try:
            ctx.init_controller()
        except Exception as exc:
            errors.append(exc)

    first = threading.Thread(target=initialize)
    first.start()
    try:
        assert entered.wait(3)
        second = threading.Thread(target=initialize)
        second.start()
        second.join(3)
        assert not second.is_alive()
    finally:
        proceed.set()
        first.join(3)
    assert not first.is_alive() and not errors
    assert len(made) == 2 and ctx.controller is made[1]
    assert made[0].closed == 1 and made[1].closed == 0


def test_deferred_shutdown_notifies_once_after_helper_close() -> None:
    controller = object.__new__(PcControllerBase)
    controller._mac_virtual_hid_lock = threading.Lock()
    controller._publication_gate = object()
    controller._mac_virtual_hid_closed = False
    events = []
    controller._mac_virtual_hid_mouse = SimpleNamespace(close=lambda: events.append('close'))
    controller.btn_controller = SimpleNamespace(reset=lambda: None)
    controller.screenshot_controller = SimpleNamespace(cleanup=lambda: None)
    capability = controller._publication_gate
    assert controller.cleanup_after_app_shutdown() is False
    assert controller.cleanup_after_app_shutdown() is False

    def finished(success: bool) -> None:
        assert controller._mac_virtual_hid_lock.acquire(blocking=False)
        controller._mac_virtual_hid_lock.release()
        events.append(('callback', success))

    controller.on_shutdown_complete(finished)
    assert controller.end_run_input_publication(capability) == 'shutdown'
    assert controller.end_run_input_publication(capability) == 'stale'
    assert events == ['close', ('callback', True)]


def test_deferred_reinitialization_continues_after_publication(monkeypatch) -> None:
    ctx = object.__new__(ZContext)
    ctx._controller_lock = threading.Lock()
    old = object.__new__(PcControllerBase)
    old._mac_virtual_hid_lock = threading.Lock()
    old._publication_gate = object()
    old._mac_virtual_hid_closed = False
    closed = []
    old._mac_virtual_hid_mouse = SimpleNamespace(close=lambda: closed.append(True))
    old.btn_controller = SimpleNamespace(reset=lambda: None)
    old.screenshot_controller = SimpleNamespace(cleanup=lambda: None)
    ctx.controller = old
    ctx.game_account_config = SimpleNamespace(platform=GamePlatformEnum.PC.value.value)
    ctx.game_config = object()
    ctx.env_config = SimpleNamespace(screenshot_method=None)
    ctx.project_config = SimpleNamespace(screen_standard_width=1920, screen_standard_height=1080)
    ctx.keyboard_mouse_controller = None
    ctx._get_win_title = lambda: 'fake'
    installed = threading.Event()

    class Candidate:
        def __init__(self, **kwargs):
            pass

        def set_window_title(self, title):
            pass

        @property
        def is_game_window_ready(self):
            installed.set()
            return True

    monkeypatch.setattr(pc, 'ZPcController', Candidate)
    capability = old._publication_gate
    ctx.init_controller()
    assert ctx.controller is old and not closed
    assert old.end_run_input_publication(capability) == 'shutdown'
    assert installed.wait(3)
    assert isinstance(ctx.controller, Candidate)
    assert closed == [True]
