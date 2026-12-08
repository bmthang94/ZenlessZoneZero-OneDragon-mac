---
name: zzz-od-dev-state-machine
description: Use when developing a OneDragon Operation or Application state machine. Define nodes, transition edges, round results, and screenshot timing.
metadata:
  version: "1.0.0"
  author: OneDragon-Anything
  tags: "zzz, one-dragon, operation, state-machine, development"
---

# Developing an Operation State Machine

Extend `ZOperation` for ordinary workflows (`src/zzz_od/operation/zzz_operation.py`) or `ZApplication` for complete applications (`src/zzz_od/application/zzz_application.py`). The underlying engine is `src/one_dragon/base/operation/operation.py`. Declare nodes with `operation_node` and edges with `node_from`. Each round returns an `OperationRoundResult`.

## 1. Minimal operation

```python
from one_dragon.base.operation.operation_edge import node_from
from one_dragon.base.operation.operation_node import operation_node
from one_dragon.base.operation.operation_round_result import OperationRoundResult
from zzz_od.context.zzz_context import ZContext
from zzz_od.operation.zzz_operation import ZOperation


class MyOperation(ZOperation):

    def __init__(self, ctx: ZContext):
        ZOperation.__init__(self, ctx, op_name='我的流程')

    @operation_node(name='入口', is_start_node=True)
    def start(self) -> OperationRoundResult:
        return self.round_success('下一步')

    @node_from(from_name='入口', status='下一步')
    @operation_node(name='处理')
    def do_work(self) -> OperationRoundResult:
        return self.round_success()
```

## 2. Nodes and edges

### `@operation_node`

| Parameter | Purpose |
|---|---|
| `name` | Stable node name, matched exactly by `node_from.from_name` |
| `is_start_node` | Marks the entry point. Use one per operation. |
| `node_max_retry_times` | Maximum retries at the node |
| `timeout_seconds` | Node timeout |
| `mute` | Suppresses excessive logging at high-frequency nodes |
| `save_status` | Saves the node status for later nodes |
| `screenshot_before_round` | Captures a screenshot before each round. Defaults to `True`. |

### `@node_from`

```python
@node_from(from_name='入口')                      # Enter on upstream success
@node_from(from_name='入口', success=False)       # Enter on upstream failure
@node_from(from_name='入口', status='指定状态')    # Match the upstream status exactly
@node_from(from_name='入口', success=True, status='指定状态')
```

Declare multiple `@node_from` decorators for multiple incoming edges to the same node.

## 3. Choose a round result

| Method | Effect | Typical use |
|---|---|---|
| `round_success(status=None)` | Completes the node and follows a matching edge. | Successful click, recognized target, or selected branch |
| `round_retry(status=None, wait=...)` | Stays at the node and consumes a retry. | A button is missing or a page is still loading |
| `round_wait(status=None, wait=...)` | Stays at the node and preserves the retry budget. | Polling, animation, or ongoing combat detection |
| `round_fail(status=None)` | Marks the node as failed. Without a matching failure edge, the operation fails. | Missing prerequisite or no viable action |

Use `round_retry` or `round_wait` to stay in a node. Use `round_wait` to wait for an external change without spending retries. Keep any `status` referenced by `@node_from(status=...)` stable.

## 4. Screenshot timing

`Operation.execute()` calls `_execute_one_round()` in its loop. Before invoking an `@operation_node` method with `screenshot_before_round=True` (the default), the engine calls `self.screenshot()`, updating `self.last_screenshot` and `self.last_screenshot_time`.

| Result | Next action | Automatic capture |
|---|---|---|
| `round_retry(...)` | Run the same node again and consume one retry. | Before the next round at that node, if enabled |
| `round_wait(...)` | Run the same node again and preserve retries. | Before the next round at that node, if enabled |
| `round_success(...)` | Follow a matching edge or finish successfully. | Before the next node's round if it exists and capture is enabled |
| `round_fail(...)` | Follow a matching failure edge or finish with failure. | Before the next node's round if it exists and capture is enabled |

The result determines whether another round runs. The capture takes place before the next node method executes.

### Captures within a single round

Within a node invocation, `self.last_screenshot` stays the same until explicitly refreshed.

```python
screen = self.screenshot()
```

Consecutive recognition calls use the same frame even after a click.

```python
@operation_node(name='识别并点击', is_start_node=True)
def check_and_click(self) -> OperationRoundResult:
    # Use the frame captured before this round.
    result = self.round_by_find_area(self.last_screenshot, '画面', '按钮')
    if result.is_success:
        self.round_by_click_area('画面', '按钮')

    # This is still the pre-click frame.
    result = self.round_by_find_area(self.last_screenshot, '画面', '点击后出现的按钮')
    return self.round_retry('等待点击后界面刷新', wait=1)
```

Split the actions into two nodes or capture explicitly after the click.

```python
self.round_by_click_area('画面', '按钮')
self.screenshot()
return self.round_by_find_area(self.last_screenshot, '画面', '点击后出现的按钮')
```

### Recognition helpers

Most `round_by_find_area`, `round_by_find_and_click_area`, `round_by_goto_screen`, and `round_by_ocr...` helpers reuse `self.last_screenshot` when `screen=None`. Call `self.screenshot()` for an immediate refresh, or return `round_retry` or `round_wait` and let the next round capture it.

## 5. Common patterns

### 5.1 Branch after recognizing the entry screen

```python
@operation_node(name='画面识别', is_start_node=True)
def check_screen(self) -> OperationRoundResult:
    current = self.check_and_update_current_screen(self.last_screenshot)
    if current == '大世界':
        return self.round_success('已在大世界')
    if current == '菜单':
        return self.round_success('需要返回')
    return self.round_retry('未识别当前画面', wait=1)

@node_from(from_name='画面识别', status='需要返回')
@operation_node(name='返回大世界')
def back_to_world(self) -> OperationRoundResult:
    ...
```

### 5.2 Call a child Operation

```python
@operation_node(name='返回大世界', is_start_node=True)
def back_to_world(self) -> OperationRoundResult:
    op = BackToNormalWorld(self.ctx)
    return self.round_by_op_result(op.execute())
```

Extract common workflows into reusable operations and use their results through `round_by_op_result`.

### 5.3 Find and click a screen area

```python
@operation_node(name='点击按钮')
def click_button(self) -> OperationRoundResult:
    return self.round_by_find_and_click_area(
        self.last_screenshot,
        '快捷手册',
        '今日最大活跃度',
        success_wait=1,
        retry_wait=1,
    )
```

Area names come from `assets/game_data/screen_info/`. Check the screen YAML when adding or changing an area.

### 5.4 Poll at high frequency

```python
@operation_node(name='画面识别', mute=True)
def check_screen(self) -> OperationRoundResult:
    self.ctx.auto_battle_context.check_battle_state(self.last_screenshot)
    return self.round_wait(wait_round_time=self.ctx.battle_assistant_config.screenshot_interval)
```

Use `mute=True` so frequent polling logs do not bury errors.

### 5.5 Recover after failure

```python
@node_from(from_name='确认', success=False)
@operation_node(name='返回大世界')
def back_after_fail(self) -> OperationRoundResult:
    op = BackToNormalWorld(self.ctx)
    op.execute()
    return self.round_fail('确认失败，已尝试返回')
```

Use a failure branch to clean up the UI and surface the original operation failure.

## 6. Build an Application

Extend `ZApplication` and declare nodes as you would with `ZOperation`.

```python
from zzz_od.application.zzz_application import ZApplication


class MyApp(ZApplication):

    def __init__(self, ctx: ZContext):
        ZApplication.__init__(
            self,
            ctx=ctx,
            app_id=my_app_const.APP_ID,
            op_name=my_app_const.APP_NAME,
        )
```

An application also needs a factory, constants, optional configuration, and a run record. See `zzz-od-dev-plugin` for adding applications and plugins.

## 7. Checklist

- [ ] Node names match `@node_from(from_name=...)` exactly.
- [ ] Exactly one node sets `is_start_node=True`.
- [ ] Edge-matched `status` values use stable strings or constants.
- [ ] External waits use `round_wait`, and failed attempts use `round_retry`.
- [ ] Post-click recognition uses another node or calls `self.screenshot()` explicitly.
- [ ] Reusable flows run as child operations via `round_by_op_result`.
- [ ] High-frequency polling nodes use `mute=True`.
- [ ] Failure nodes return `round_fail` and surface material errors.
- [ ] Run `ruff check` on the changed files.
