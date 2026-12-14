from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import cv2
import numpy as np
from cv2.typing import MatLike

from one_dragon.base.geometry.rectangle import Rect
from one_dragon.utils import cv2_utils

if TYPE_CHECKING:
    from one_dragon.base.screen.template_info import TemplateInfo
    from zzz_od.context.zzz_context import ZContext
    from zzz_od.game_data.agent import AgentStateDef


_PLAYCOVER_SPECIAL_RECT = Rect(1350, 833, 1498, 981)
_PLAYCOVER_SPECIAL_SIZE: tuple[int, int] = (106, 119)
_PLAYCOVER_SPECIAL_SHAPE_THRESHOLD: float = 0.95
_PLAYCOVER_SPECIAL_COLOR_THRESHOLD: float = 0.97
_PLAYCOVER_SPECIAL_GLYPH_THRESHOLD: float = 0.95
_PLAYCOVER_SPECIAL_COLOR_DELTA: int = 20
_PLAYCOVER_SPECIAL_GLYPH_DELTA: int = 40


@dataclass(slots=True)
class PlayCoverSpecialTrace:
    fields: dict[str, object] = field(default_factory=dict)
    crop: MatLike | None = None


def _playcover_special_srgb_scores(
    button: MatLike, artwork: MatLike, colored: MatLike,
) -> tuple[float, float]:
    """Match the bright blue and red regions of sRGB capture separately."""
    red, _, blue = artwork.astype(np.int16).transpose(2, 0, 1)
    blue_region = colored & (blue >= 195) & (blue - red >= 60)
    red_region = colored & (red >= 186) & (red - blue >= 90)
    if not blue_region.any() or not red_region.any():
        return 0.0, 0.0

    # sRGB captures retain the bright blue and raise the red highlights while
    # reducing green by different amounts in the two regions. Compare the
    # aligned pixels against those brightness and saturation ranges.
    seen_red, seen_green, seen_blue = button.astype(np.int16).transpose(2, 0, 1)
    blue_matches = (
        (np.abs(seen_blue - blue - 9) <= 15)
        & (np.abs(seen_red - red) <= 30)
        & (seen_green >= 0.38 * blue) & (seen_green <= 0.46 * blue)
    )
    red_matches = (
        (np.abs(seen_red - red - 42) <= 14)
        & (np.abs(seen_blue - blue) <= 12)
        & (seen_green >= 0.21 * red) & (seen_green <= 0.31 * red)
    )
    return float(blue_matches[blue_region].mean()), float(red_matches[red_region].mean())


def check_playcover_front_special(
    ctx: ZContext, screen: MatLike, trace: PlayCoverSpecialTrace | None = None,
) -> int:
    """Recognize the enabled Special artwork in the normalized touch layout."""
    rect = _PLAYCOVER_SPECIAL_RECT
    if trace is not None:
        trace.fields.update(
            roi=(rect.x1, rect.y1, rect.x2, rect.y2),
            template='battle/btn_special_attack_playcover',
            thresholds=(_PLAYCOVER_SPECIAL_SHAPE_THRESHOLD, _PLAYCOVER_SPECIAL_COLOR_THRESHOLD,
                        _PLAYCOVER_SPECIAL_GLYPH_THRESHOLD),
            rgb_deltas=(_PLAYCOVER_SPECIAL_COLOR_DELTA, _PLAYCOVER_SPECIAL_GLYPH_DELTA),
        )
    if screen.shape[0] < rect.y2 or screen.shape[1] < rect.x2:
        if trace is not None:
            trace.fields['decision'] = 'roi_outside_frame'
        return 0
    image = cv2_utils.crop_image_only(screen, rect)
    if trace is not None and screen.shape == (1080, 1920, 3):
        trace.crop = image
    template = ctx.template_loader.get_template('battle', 'btn_special_attack_playcover')
    if trace is not None:
        trace.fields.update(
            template_rgb=None if template is None or template.raw is None else template.raw.shape,
            template_mask=None if template is None or template.mask is None else template.mask.shape,
        )
    if template is None or template.raw is None or template.mask is None:
        if trace is not None:
            trace.fields['decision'] = 'template_unavailable'
        return 0

    # The normalized PlayCover viewport stretches the circular artwork.
    raw = cv2.resize(template.raw, _PLAYCOVER_SPECIAL_SIZE, interpolation=cv2.INTER_AREA)
    mask = cv2.resize(template.mask, _PLAYCOVER_SPECIAL_SIZE, interpolation=cv2.INTER_NEAREST)
    match = cv2_utils.match_template(
        image, raw, _PLAYCOVER_SPECIAL_SHAPE_THRESHOLD, mask=mask, ignore_inf=True,
    ).max
    if match is None:
        if trace is not None:
            scores = cv2.matchTemplate(image, raw, cv2.TM_CCOEFF_NORMED, mask=mask)
            finite = np.isfinite(scores)
            if finite.any():
                y, x = np.unravel_index(np.argmax(np.where(finite, scores, -np.inf)), scores.shape)
                trace.fields.update(
                    shape_score=round(float(scores[y, x]), 5),
                    candidate=(rect.x1 + int(x), rect.y1 + int(y)),
                    decision='shape_below_threshold',
                )
            else:
                trace.fields['decision'] = 'no_finite_shape_score'
        return 0

    if trace is not None:
        trace.fields.update(
            shape_score=round(float(match.confidence), 5),
            candidate=(rect.x1 + match.x, rect.y1 + match.y),
        )
    width, height = _PLAYCOVER_SPECIAL_SIZE
    button = image[match.y:match.y + height, match.x:match.x + width]
    brightness = raw.max(axis=2)
    colored = (mask > 0) & (np.ptp(raw, axis=2) >= 64) & (brightness >= 140)
    center = np.s_[height // 2 - 14:height // 2 + 15, width // 2 - 13:width // 2 + 14]
    dark_glyph = (mask[center] > 0) & (brightness[center] < 50)
    if not colored.any() or not dark_glyph.any():
        if trace is not None:
            trace.fields['decision'] = 'template_mask_empty'
        return 0

    # Check absolute color and the dark center to reject dimming and overlays.
    difference = np.abs(button.astype(np.int16) - raw).max(axis=2)
    color_matches = (difference[colored] <= _PLAYCOVER_SPECIAL_COLOR_DELTA).mean()
    glyph_matches = (difference[center][dark_glyph] <= _PLAYCOVER_SPECIAL_GLYPH_DELTA).mean()
    glyph_ok = glyph_matches >= _PLAYCOVER_SPECIAL_GLYPH_THRESHOLD
    color_match = 'template_rgb' if color_matches >= _PLAYCOVER_SPECIAL_COLOR_THRESHOLD else None
    if color_match is None and glyph_ok:
        blue_score, red_score = _playcover_special_srgb_scores(button, raw, colored)
        if min(blue_score, red_score) >= _PLAYCOVER_SPECIAL_COLOR_THRESHOLD:
            color_match = 'srgb_artwork'
        if trace is not None:
            trace.fields.update(srgb_blue_score=round(blue_score, 5), srgb_red_score=round(red_score, 5))

    if trace is not None:
        trace.fields.update(
            color_score=round(float(color_matches), 5),
            color_match=color_match,
            glyph_score=round(float(glyph_matches), 5),
            decision='color_below_threshold' if color_match is None else
            'glyph_below_threshold' if not glyph_ok else 'ready',
        )
    return int(color_match is not None and glyph_ok)


def get_template(ctx: ZContext, state_def: AgentStateDef,
                 total: int | None = None, pos: int | None = None) -> TemplateInfo | None:
    """
    获取对应的角色状态模版
    :param ctx: 上下文
    :param state_def: 角色状态定义
    :param total: 总角色数量
    :param pos: 角色位置 从1开始
    :return:
    """
    if total is None or pos is None:
        template_id = state_def.template_id
    else:
        if total == 2 and pos == 2:  # 只有22位置比较特殊
            template_id = f'{state_def.template_id}_{total}_{pos}'
        else:
            template_id = f'{state_def.template_id}_3_{pos}'
    template = ctx.template_loader.get_template('agent_state', template_id)
    return template


def check_cnt_by_color_range(
        ctx: ZContext,
        screen: MatLike,
        state_def: AgentStateDef,
        total: int | None = None,
        pos: int | None = None
) -> int:
    """
    在指定区域内，按颜色判断连通块有多少个
    :param ctx: 上下文
    :param screen: 游戏画面
    :param state_def: 角色状态定义
    :param total: 总角色数量
    :param pos: 角色位置 从1开始
    :return:
    """
    template = get_template(ctx, state_def, total, pos)
    if template is None:
        return 0
    part = cv2_utils.crop_image_only(screen, template.get_template_rect_by_point())
    to_check = cv2.bitwise_and(part, part, mask=template.mask)

    mask = filter_by_color(to_check, state_def)
    mask = cv2_utils.dilate(mask, 2)
    # cv2_utils.show_image(mask, wait=0)

    # 查找连通区域
    num_labels, labels, stats, centroids = cv2.connectedComponentsWithStats(mask, connectivity=8)

    # 统计连通区域数量
    count = 0
    for i in range(1, num_labels):
        if stats[i, cv2.CC_STAT_AREA] >= state_def.connect_cnt:
            count += 1

    return count


def check_playcover_voidflare(ctx: ZContext, screen: MatLike, state_def: AgentStateDef, pos: int) -> int:
    """Count the three Voidflare pips in Remielle's normalized PlayCover HUD."""
    template = get_template(ctx, state_def, total=3, pos=pos)
    if template is None or len(template.point_list) != 6:
        return -1

    height, width = screen.shape[:2]
    count = 0
    for index, (start, end) in enumerate(zip(template.point_list[::2], template.point_list[1::2], strict=True)):
        if not (0 <= start.x <= end.x < width and 0 <= start.y <= end.y < height):
            return -1
        pip = screen[start.y:end.y + 1, start.x:end.x + 1]
        legacy = filter_by_color(pip, state_def)
        hsv = cv2.cvtColor(pip, cv2.COLOR_RGB2HSV)
        # The steady pink core is more saturated in sRGB and shifts toward blue
        # in captures using the display profile. Count only inside each pip.
        playcover = cv2.inRange(hsv, (142, 45, 188), (154, 160, 255))
        pink = cv2.countNonZero(cv2.bitwise_or(legacy, playcover))
        if pos != 1:
            count += int(pink >= 2)
            continue

        # The point rectangles on the front HUD include the pip's body.
        # A filled pip has a pink core, and a depleted pip shows a dark blue-gray body.
        area = hsv.shape[0] * hsv.shape[1]
        if pink * 2 >= area and count == index:
            count += 1
        elif pink or cv2.countNonZero(cv2.inRange(hsv, (104, 12, 35), (125, 100, 115))) * 2 < area:
            return -1
    return count


def check_playcover_reserve_radiance(ctx: ZContext, screen: MatLike, state_def: AgentStateDef, pos: int) -> int:
    """Measure the reserve Radiance fill, or require a visible empty trough."""
    template = get_template(ctx, state_def, total=3, pos=pos)
    if template is None:
        return -1
    rect = template.get_template_rect_by_point()
    if rect is None:
        return -1
    # In slot 2 both rims lie outside the configured strip. Slot 3 includes
    # the right rim in its strip and has a different left-edge shape.
    first_reserve = pos == 2
    area = Rect(rect.x1 - 2, rect.y1, rect.x2 + 4, rect.y2) if first_reserve else rect
    height, width = screen.shape[:2]
    if not (0 <= area.x1 < area.x2 <= width and 0 <= area.y1 < area.y2 <= height):
        return -1

    hsv = cv2.cvtColor(cv2_utils.crop_image_only(screen, area), cv2.COLOR_RGB2HSV)
    if first_reserve:
        left_rim, right_edge = hsv[:, :2], hsv[:, -4:]
        if not (left_rim[:, 0, 2] >= 195).any() or not (100 <= left_rim[0, 1, 2] <= 145):
            return -1
        if cv2.countNonZero(cv2.inRange(right_edge, (97, 6, 170), (118, 38, 255))) < 3:
            return -1
        hsv = hsv[:, 2:-4]
        # This slot retains a pale pink highlight at low saturation, including
        # in the display profile. The empty interior starts off nearly gray.
        pink = cv2.inRange(hsv, (133, 4, 175), (155, 180, 255))
        trough = cv2.inRange(hsv, (108, 10, 35), (132, 70, 92)).any(axis=0)
        empty_start = ((hsv[:, :4, 2] >= 35) & (hsv[:, :4, 2] <= 92)).all()
        tail_end = rect.width
        left_limit = 2
    else:
        if not cv2.inRange(hsv[:, -1:], (105, 8, 100), (135, 75, 180)).any():
            return -1
        pink = cv2.inRange(hsv, (137, 40, 180), (155, 177, 255))
        trough = cv2.inRange(hsv, (108, 12, 35), (130, 70, 92)).any(axis=0)
        empty_start = trough[:4].all()
        tail_end = rect.width - 1
        left_limit = 1

    filled = np.flatnonzero(pink.any(axis=0))
    if filled.size:
        extent = int(filled[-1]) + 1
        # Expect a left-aligned strip. Small gaps can occur at the separators.
        if filled.size < 2 or filled[0] > left_limit or extent - filled.size > 3:
            return -1
        if np.count_nonzero(~trough[extent + 2:tail_end]) > 3:
            return -1
        return extent * state_def.max_length // rect.width

    # Absence of pink alone cannot distinguish depletion from a missing HUD.
    # The empty blue-gray interior is dark, with a brighter rim on the right.
    if empty_start and np.count_nonzero(trough) >= rect.width - 5:
        return 0
    return -1


def check_exist_by_color_range(
        ctx: ZContext,
        screen: MatLike,
        state_def: AgentStateDef,
        total: int | None = None,
        pos: int | None = None
) -> int:
    """
    在指定区域内，按颜色判断是否有出现
    :param ctx: 上下文
    :param screen: 游戏画面
    :param state_def: 角色状态定义
    :param total: 总角色数量
    :param pos: 角色位置 从1开始
    :return 存在返回1 不存在返回0
    """
    cnt = check_cnt_by_color_range(ctx, screen, state_def, total, pos)
    return 1 if cnt > 0 else 0


def check_length_by_background_gray(
        ctx: ZContext,
        screen: MatLike,
        state_def: AgentStateDef,
        total: int | None = None,
        pos: int | None = None
) -> int:
    """
    在指定区域内，按背景的灰度色来反推横条的长度
    :param ctx: 上下文
    :param screen: 游戏画面
    :param state_def: 角色状态定义
    :param total: 总角色数量
    :param pos: 角色位置 从1开始
    :return: 0~100
    """
    template = get_template(ctx, state_def, total, pos)
    if template is None:
        return 0
    part = cv2_utils.crop_image_only(screen, template.get_template_rect_by_point())
    # 模版需要保证高度是1
    to_check = part

    gray = cv2.cvtColor(to_check, cv2.COLOR_RGB2GRAY).mean(axis=0)
    mask = (gray >= state_def.lower_color) & (gray <= state_def.upper_color)
    bg_mask_idx = np.where(mask)
    fg_mask_idx = np.where(~mask)
    total_cnt = len(gray)

    bg_left = np.min(bg_mask_idx, initial=total_cnt+1)
    bg_right = np.max(bg_mask_idx, initial=0)

    lg_left = np.min(fg_mask_idx, initial=total_cnt+1)
    lg_right = np.max(fg_mask_idx, initial=0)

    # 有一些条 中间是有分隔的 这部分有可能被认为前景色
    # 所以如果前景色的左边如果能找到背景色 说明这个是分隔条
    if bg_left < lg_left:  # 用背景色来判断长度
        bg_cnt = bg_right - bg_left + 1

        if bg_cnt < 0:
            bg_cnt = 0
        if bg_cnt > total_cnt:
            bg_cnt = total_cnt

        fg_cnt = total_cnt - bg_cnt
    else:  # 用前景色来判断长度
        fg_cnt = lg_right - lg_left + 1

        if fg_cnt < 0:
            fg_cnt = 0
        if fg_cnt > total_cnt:
            fg_cnt = total_cnt

    return int(fg_cnt * 100.0 / total_cnt)


def check_length_by_foreground_gray(
        ctx: ZContext,
        screen: MatLike,
        state_def: AgentStateDef,
        total: int | None = None,
        pos: int | None = None
) -> int:
    """Measure bar length, or return -1 when there are no usable columns."""
    template = get_template(ctx, state_def, total, pos)
    if template is None:
        return -1
    part = cv2_utils.crop_image_only(screen, template.get_template_rect_by_point())
    if part.size == 0:
        return -1
    gray = cv2.cvtColor(part, cv2.COLOR_RGB2GRAY).mean(axis=0)
    if state_def.split_color_range is not None:
        split_mask = (gray >= state_def.split_color_range[0]) & (gray <= state_def.split_color_range[1])
        gray = gray[~split_mask]
        if gray.size == 0:
            return -1

    mask = (gray >= state_def.lower_color) & (gray <= state_def.upper_color)
    mask_idx = np.where(mask)
    total_cnt = len(gray)

    left = np.min(mask_idx, initial=total_cnt+1)
    right = np.max(mask_idx, initial=0)
    fg_cnt = right - left + 1

    if fg_cnt < 0:
        fg_cnt = 0
    if fg_cnt > total_cnt:
        fg_cnt = total_cnt

    return int(fg_cnt * state_def.max_length / total_cnt)


def check_length_by_foreground_color(
        ctx: ZContext,
        screen: MatLike,
        state_def: AgentStateDef,
        total: int | None = None,
        pos: int | None = None
) -> int:
    """
    在指定区域内，按前景色(彩色)来计算横条的长度
    :param ctx: 上下文
    :param screen: 游戏画面
    :param state_def: 角色状态定义
    :param total: 总角色数量
    :param pos: 角色位置 从1开始
    :return: 0~100
    """
    template = get_template(ctx, state_def, total, pos)
    if template is None:
        return 0
    part = cv2_utils.crop_image_only(screen, template.get_template_rect_by_point())
    to_check = part

    mask = filter_by_color(to_check, state_def)
    # 查找所有非零（白色）像素的坐标
    white_pixels_coords = cv2.findNonZero(mask)

    if white_pixels_coords is None:
        # 如果没有找到任何白色像素，则长度为0
        fg_cnt = 0
    else:
        # 使用 boundingRect 计算所有非零像素的最小外接矩形
        _, _, w, _ = cv2.boundingRect(white_pixels_coords)
        fg_cnt = w # 我们需要的长度就是这个矩形的宽度

    total_cnt = part.shape[1] # 裁剪区域的总宽度，即横条可能达到的最大水平长度

    # 边界检查
    if fg_cnt < 0:
        fg_cnt = 0
    # 这里的 total_cnt 已经是宽度，所以 fg_cnt 应该与宽度比较
    if fg_cnt > total_cnt:
        fg_cnt = total_cnt

    return int(fg_cnt * state_def.max_length / total_cnt)


def check_template_not_found(
        ctx: ZContext,
        screen: MatLike,
        state_def: AgentStateDef,
        total: int | None = None,
        pos: int | None = None
) -> int:
    """
    在指定区域内，找不到对应模板
    :param ctx: 上下文
    :param screen: 游戏画面
    :param state_def: 角色状态定义
    :param total: 总角色数量
    :param pos: 角色位置 从1开始
    :return: 找不到对应模板返回1 否则返回0
    """
    template = get_template(ctx, state_def, total, pos)
    if template is None:
        return False
    to_check = cv2_utils.crop_image_only(screen, template.get_template_rect_by_point())
    mrl = cv2_utils.match_template(source=to_check, template=template.raw, mask=template.mask,
                                   threshold=state_def.template_threshold)

    return 1 if mrl.max is None else 0


def check_template_found(
        ctx: ZContext,
        screen: MatLike,
        state_def: AgentStateDef,
        total: int | None = None,
        pos: int | None = None
) -> int:
    """
    在指定区域内，找到对应模板
    :param ctx: 上下文
    :param screen: 游戏画面
    :param state_def: 角色状态定义
    :param total: 总角色数量
    :param pos: 角色位置 从1开始
    :return: 找不到对应模板返回1 否则返回0
    """
    template = get_template(ctx, state_def, total, pos)
    if template is None:
        return False
    to_check = cv2_utils.crop_image_only(screen, template.get_template_rect_by_point())
    mrl = cv2_utils.match_template(source=to_check, template=template.raw, mask=template.mask,
                                   threshold=state_def.template_threshold)

    return 1 if mrl.max is not None else 0


def check_cnt_by_color_channel_max_range(
        ctx: ZContext,
        screen: MatLike,
        state_def: AgentStateDef,
        total: int | None = None,
        pos: int | None = None
) -> int:
    """
    在指定区域内，按颜色通道的最大值判断连通块有多少个
    :param ctx: 上下文
    :param screen: 游戏画面
    :param state_def: 角色状态定义
    :param total: 总角色数量
    :param pos: 角色位置 从1开始
    :return:
    """
    template = get_template(ctx, state_def, total, pos)
    if template is None:
        return 0
    part = cv2_utils.crop_image_only(screen, template.get_template_rect_by_point())
    to_check = cv2.bitwise_and(part, part, mask=template.mask)

    r, g, b = cv2.split(to_check)
    max_channel = np.max(np.array([r, g, b]), axis=0)
    mask = cv2.inRange(max_channel, state_def.lower_color, state_def.upper_color)
    mask = cv2_utils.dilate(mask, 2)

    # 查找连通区域
    num_labels, labels, stats, centroids = cv2.connectedComponentsWithStats(mask, connectivity=8)

    # 统计连通区域数量
    count = 0
    for i in range(1, num_labels):
        if stats[i, cv2.CC_STAT_AREA] >= state_def.connect_cnt:
            count += 1

    return count


def check_exist_by_color_channel_max_range(
        ctx: ZContext,
        screen: MatLike,
        state_def: AgentStateDef,
        total: int | None = None,
        pos: int | None = None
) -> int:
    """
    在指定区域内，按颜色通道的最大值判断是否有出现
    :param ctx: 上下文
    :param screen: 游戏画面
    :param state_def: 角色状态定义
    :param total: 总角色数量
    :param pos: 角色位置 从1开始
    """
    cnt = check_cnt_by_color_channel_max_range(ctx, screen, state_def, total, pos)
    return 1 if cnt > 0 else 0


def check_cnt_by_color_channel_equal_range(
        ctx: ZContext,
        screen: MatLike,
        state_def: AgentStateDef,
        total: int | None = None,
        pos: int | None = None
) -> int:
    # 1. 获取模板并裁剪目标区域
    template = get_template(ctx, state_def, total, pos)
    if template is None:
        return 0
    part = cv2_utils.crop_image_only(screen, template.get_template_rect_by_point())
    to_check = cv2.bitwise_and(part, part, mask=template.mask)

    # 2. 分离并检查RGB三通道
    r, g, b = cv2.split(to_check)
    # 检查每个像素点的三个通道是否完全相等
    channel_equal = (r == g) & (g == b)

    # 3. 统计三通道相等的点的数量
    equal_points_count = np.sum(channel_equal)

    # 4. 返回结果
    return 1 if equal_points_count >= state_def.connect_cnt else 0


def check_exist_by_color_channel_equal_range(
        ctx: ZContext,
        screen: MatLike,
        state_def: AgentStateDef,
        total: int | None = None,
        pos: int | None = None
) -> int:
    """
    在指定区域内，按颜色通道相等性判断是否有出现
    :param ctx: 上下文
    :param screen: 游戏画面
    :param state_def: 角色状态定义
    :param total: 总角色数量
    :param pos: 角色位置 从1开始
    :return: 存在返回1 不存在返回0
    """
    # 直接返回check_cnt_by_color_channel_equal_range的结果
    # 因为它已经返回了1或0（当点数量大于等于阈值时返回1，否则返回0）
    return check_cnt_by_color_channel_equal_range(ctx, screen, state_def, total, pos)


def filter_by_color(
    image: MatLike,
    state_def: AgentStateDef,
    color_mode: str = 'auto'
) -> MatLike:
    """
    根据 state_def 中的颜色定义，对图像进行统一的颜色过滤。
    能正确处理HSV空间H通道的循环问题。
    :param image:       待过滤的图像 (RGB格式)
    :param state_def:   状态定义
    :param color_mode:  颜色模式 auto/rgb/hsv
    :return:            二值化的 mask 图像。白色为符合条件，黑色为不符合。
    """
    use_hsv = False
    use_rgb = False

    if color_mode == 'auto':
        if state_def.hsv_color is not None and state_def.hsv_color_diff is not None:
            use_hsv = True
        elif state_def.lower_color is not None and state_def.upper_color is not None:
            use_rgb = True
    elif color_mode == 'hsv':
        use_hsv = True
    elif color_mode == 'rgb':
        use_rgb = True

    if use_hsv:
        return cv2_utils.filter_by_color(
            image,
            mode='hsv',
            hsv_color=state_def.hsv_color,
            hsv_diff=state_def.hsv_color_diff
        )
    elif use_rgb:
        return cv2_utils.filter_by_color(
            image,
            mode='rgb',
            lower_rgb=state_def.lower_color,
            upper_rgb=state_def.upper_color
        )
    else:
        # 没有任何过滤条件，返回一个全白的mask，表示全部通过
        return np.full((image.shape[0], image.shape[1]), 255, dtype=np.uint8)
