---
name: zzz-od-dev-cv-method
description: Use when adding a computer vision pipeline step or a target-state interpretation method in Zenless Zone Zero OneDragon. Reuse existing steps for new recognition pipelines whenever possible.
metadata:
  version: "1.1.0"
  author: OneDragon-Anything
  tags: "zzz, one-dragon, cv, image-analysis, development"
---

# Adding a Computer Vision Method

## When to use it

Extend this layer when existing pipeline steps or target-state interpretations cannot express what the runtime needs. Use zzz-od-dev-debug-automation to locate an unknown recognition failure before changing the detector.

| Need | Where to make the change | Examples |
|---|---|---|
| Add an image-processing step | `src/one_dragon/base/cv_process/steps/` and `CvService.available_steps` | Color filtering, morphology, contour filtering, template matching |
| Add a target-state interpretation method | `src/zzz_od/game_data/target_state.py` and `TargetStateChecker` | Convert contour width to a percentage or OCR text to a number |

To build a new recognition pipeline, first try composing existing steps in the Image Analysis tool and saving the configuration under `assets/image_analysis_pipelines/*.yml`.

## 1. CV pipeline structure

- `CvStep` is the base class for an individual step.
- `CvPipeline` runs steps in order.
- `CvPipelineContext` passes data between steps.
- `CvService` loads, saves, and runs pipelines and maintains the step registry.

```text
src/one_dragon/base/cv_process/
├── cv_step.py
├── cv_pipeline.py
├── cv_service.py
└── steps/
    ├── __init__.py
    ├── step_filter_by_rgb.py
    ├── step_find_contours.py
    └── ...
```

Save pipeline configurations at the following path.

```text
assets/image_analysis_pipelines/<pipeline_name>.yml
```

Call a pipeline from application code like this.

```python
cv_result = self.ctx.cv_service.run_pipeline(
    'pipeline_name',
    screen,
    debug_mode=False,
    timeout=1.0,
)
```

## 2. Common `CvPipelineContext` fields

| Field | Purpose |
|---|---|
| `source_image` | Original input image, read-only |
| `display_image` | Mutable image for the current step to process or display |
| `mask_image` | Binary mask for contour detection or later interpretation |
| `contours` | Current list of contours |
| `match_result` | Template-matching result |
| `ocr_result` | OCR result |
| `crop_offset` | Upper-left offset of the current crop relative to the original image |
| `analysis_results` | Text output from the analysis |
| `error_str` / `success` | Pipeline success or failure status |

Account for `crop_offset` when reporting coordinates. For contours from a cropped image, use `context.get_absolute_rects()` or add the offset explicitly to obtain absolute coordinates.

## 3. Add a `CvStep`

### 3.1 Create the step file

Add `step_extract_red_channel.py` under `src/one_dragon/base/cv_process/steps/`.

```python
import numpy as np

from one_dragon.base.cv_process.cv_step import CvPipelineContext, CvStep


class CvStepExtractRedChannel(CvStep):

    def __init__(self):
        CvStep.__init__(self, '提取红色通道')

    def get_params(self) -> dict:
        return {}

    def _execute(self, context: CvPipelineContext, **kwargs) -> None:
        red_channel = context.display_image[:, :, 0]
        height, width = red_channel.shape
        new_image = np.zeros((height, width, 3), dtype=np.uint8)
        new_image[:, :, 0] = red_channel
        context.display_image = new_image
        context.analysis_results.append('已提取红色通道')
```

Pipelines receive RGB images, so the red channel is at index `0`. For offline images read with `cv2.imread`, first convert with `cv2.cvtColor(img, cv2.COLOR_BGR2RGB)`.

### 3.2 Expose parameters

Return the parameter definitions that the UI can configure from `get_params()`.

```python
def get_params(self) -> dict:
    return {
        'threshold': {
            'type': 'int',
            'default': 127,
            'label': '阈值',
            'tooltip': '保留大于该值的像素',
        },
        'draw_result': {
            'type': 'bool',
            'default': True,
            'label': '绘制结果',
        },
    }

def _execute(
    self,
    context: CvPipelineContext,
    threshold: int = 127,
    draw_result: bool = True,
    **kwargs,
) -> None:
    ...
```

See `step_threshold.py`, `step_filter_by_rgb.py`, `step_find_contours.py`, `step_template_matching.py`, and `step_ocr.py` for existing parameter types.

### 3.3 Export the step class

Update `src/one_dragon/base/cv_process/steps/__init__.py`.

```python
from .step_extract_red_channel import CvStepExtractRedChannel
```

### 3.4 Register the step with `CvService`

Update `src/one_dragon/base/cv_process/cv_service.py`.

```python
from one_dragon.base.cv_process.steps import (
    CvStepExtractRedChannel,
    ...
)

self.available_steps: Dict[str, Type[CvStep]] = {
    '提取红色通道': CvStepExtractRedChannel,
    ...
}
```

Use the exact name passed to `CvStep.__init__` as the registry key so saved pipelines can resolve the step when reloaded.

## 4. Debug and integrate the step

1. Start the GUI and open the Image Analysis tool.
2. Load a screenshot of the target.
3. Add the new step and adjust its parameters.
4. Save the pipeline to `assets/image_analysis_pipelines/<pipeline_name>.yml`.
5. Call `ctx.cv_service.run_pipeline('<pipeline_name>', image)` from application code.
6. Use fields such as `cv_result.is_success`, `cv_result.contours`, and `cv_result.ocr_result` to make application decisions.

Auto Battle typically schedules target-state checks through `DetectionTask`. Keep creation of expensive CV objects out of the high-frequency combat loop.

## 5. Add a target-state interpretation method

Add a `TargetCheckWay` when the existing pipeline already returns contours, OCR text, or template matches and you need a rule that turns those results into a state.

### 5.1 Add the enum value

Update `src/zzz_od/game_data/target_state.py`.

```python
class TargetCheckWay(Enum):
    MY_NEW_CHECK = 'my_new_check'
```

### 5.2 Register the handler with `TargetStateChecker`

Update `src/zzz_od/auto_battle/target_state/target_state_checker.py`.

```python
self._check_way_handlers = {
    TargetCheckWay.MY_NEW_CHECK: self._check_my_new_check,
    ...
}
```

### 5.3 Implement the handler

```python
def _check_my_new_check(
    self,
    cv_result: CvPipelineContext,
    state_def: TargetStateDef,
    _start_time: float,
) -> tuple | bool | None:
    if cv_result.check_timeout():
        return None

    params = state_def.check_params
    # Match with no value: return True
    # Match with a value: return True, value
    # Miss: return None if state_def.clear_on_miss else False
```

| Return value | Meaning |
|---|---|
| `True` | The state matched |
| `(True, value)` | The state matched, with a numeric value to record |
| `False` | The state did not match |
| `None` | No state update. Typical cases include a timeout or a miss with `clear_on_miss=True` |

### 5.4 Use the method in `DETECTION_TASKS`

```python
DetectionTask(
    task_id='my_task',
    pipeline_name='my_pipeline',
    interval=0,
    is_async=True,
    state_definitions=[
        TargetStateDef(
            '目标-我的状态',
            TargetCheckWay.MY_NEW_CHECK,
            {'min_count': 1},
            clear_on_miss=True,
        ),
    ],
)
```

## 6. Implementation considerations

- Process images as RGB and convert explicitly when a particular OpenCV API requires it.
- Prefer standard context fields such as `display_image`, `mask_image`, and `contours` over temporary custom attributes.
- Update `crop_offset` when cropping so later coordinates stay aligned.
- Account for performance and `timeout` in high-frequency flows. Auto Battle uses a one-second soft timeout by default.
- Use the project's existing executor to coordinate ONNX or GPU work across sessions. Avoid calling multiple sessions concurrently on your own.
- Compose existing `CvStep` classes when they can solve the problem.

### Check a recognition change against runtime frames

For a missed or false match, start with the existing pipeline and a frame captured independently of the template. Record the runtime crop, scale, mask, and score. Check whether the crop clips active pixels or includes neighboring controls before tuning a threshold. Run the same settings on close negatives such as locked or opposite-side controls and report both kinds of matches. Use `zzz-od-dev-template-color` when an existing mask needs a sampled color range.

## 7. Verification checklist

- [ ] The step file is in `src/one_dragon/base/cv_process/steps/`.
- [ ] `steps/__init__.py` exports the new class.
- [ ] `CvService.available_steps` registers the class under the exact step name.
- [ ] The Image Analysis tool shows the new step.
- [ ] `CvService.load_pipeline()` can reload the saved pipeline YAML.
- [ ] If you added a `TargetCheckWay`, `TargetStateChecker._check_way_handlers` registers it.
- [ ] Run `uv run --env-file .env ruff check <file>` on the changed files.
