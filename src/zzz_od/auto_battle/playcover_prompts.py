"""Recognize PlayCover combat prompts and bind one click to a fresh offer."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from enum import StrEnum
from functools import partial
from time import perf_counter_ns
from typing import TYPE_CHECKING

import cv2
import numpy as np

from one_dragon.base.geometry.point import Point
from one_dragon.base.geometry.rectangle import Rect
from one_dragon.utils import cv2_utils
from zzz_od.auto_battle.auto_battle_state import BattleStateEnum as Battle

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

    from cv2.typing import MatLike

    from one_dragon.base.conditional_operation.state_handler import StateHandler
    from one_dragon.base.matcher.match_result import MatchResult
    from one_dragon.base.screen.template_loader import TemplateLoader
    from zzz_od.game_data.agent import Agent


class PromptAction(StrEnum):
    ASSIST = '按键-快速支援'
    CHAIN_LEFT = Battle.BTN_CHAIN_LEFT.value
    CHAIN_RIGHT = Battle.BTN_CHAIN_RIGHT.value

    @property
    def observation_prefix(self) -> str:
        if self == PromptAction.ASSIST:
            return '快速支援'
        return '连携技-1' if self == PromptAction.CHAIN_LEFT else '连携技-2'


TARGETED_PROMPT_ACTIONS = frozenset(action.value for action in PromptAction)
PROMPT_MAX_AGE = 0.65
PROMPT_CONFIRM_SECONDS = 1.6
MISSED_CHAIN_HUD_MAX_AGE = 0.45
_MISSED_CHAIN_MAX_GAP = 3.0
_PROMPT_REARM_SECONDS = 0.15
_QUICK_RECT = Rect(1638, 632, 1810, 792)
_QUICK_CENTER = Point(1720, 709)
_QUICK_SIZE = (106, 125)
# The mobile cards stretch the square templates in the normalized 1920 × 1080 frame.
_CHAIN_CENTERS = (Point(421, 876), Point(1499, 876))
_CHAIN_SIZE = (126, 140)
_CHAIN_MATCH_WORKERS = 6
_CHAIN_SEARCH = tuple(Rect(p.x - 80, p.y - 84, p.x + 80, p.y + 84) for p in _CHAIN_CENTERS)
_CHAIN_TIMER = Rect(813, 869, 1098, 886)
_PORTRAIT_THRESHOLD = 0.8
_PORTRAIT_MARGIN = 0.04


@dataclass(slots=True)
class PlayCoverCaptureTiming:
    """Record one screenshot round without storing pixels or waiting for workers."""

    captured_at: float
    started_ns: int
    fields: dict[str, object] = field(default_factory=dict)

    def mark(self, stage: str) -> None:
        self.fields[stage] = round((perf_counter_ns() - self.started_ns) / 1_000_000, 3)

    def snapshot(self, *, include_geometry: bool = False) -> dict[str, object]:
        fields = self.fields.copy()
        if not include_geometry:
            fields.pop('viewport_pt', None)
        return {'captured_at': self.captured_at, **fields}


@dataclass(frozen=True, slots=True)
class AssistHudRefresh:
    team_order: tuple[str, ...]
    gauges: frozenset[str]
    is_current: Callable[[], bool]


def targeted_assist_states(
    handlers: Sequence[StateHandler], target: str, parent_states: frozenset[str] = frozenset(),
) -> set[str] | None:
    """Find the HUD dependencies of the existing rules for this named target."""
    matched = None
    for handler in handlers:
        states = parent_states.union(handler.state_cal_tree.usage_states) if handler.state_cal_tree else parent_states
        if handler.sub_handlers:
            used_states = targeted_assist_states(handler.sub_handlers, target, states)
        elif any(operation.op_name == PromptAction.ASSIST and operation.original_data.get('prompt_agent') == target
                 for operation in handler.operations):
            used_states = states
        else:
            continue
        if used_states is not None:
            if matched is None:
                matched = set()
            matched.update(used_states)
    return matched


@dataclass(frozen=True, slots=True)
class PromptTarget:
    name: str
    point: Point


@dataclass(frozen=True, slots=True)
class PromptSample:
    captured_at: float
    session: float
    targets: tuple[tuple[PromptAction, PromptTarget], ...] = ()
    viewport: tuple[int, int, Rect] | None = None
    team_observation: tuple[float, float] | None = None
    observation_status: str | None = None
    dispatchable: bool = True

    def target(self, action: PromptAction) -> PromptTarget | None:
        return next((target for kind, target in self.targets if kind == action), None)


@dataclass(frozen=True, slots=True)
class PromptTiming:
    checked_at: float
    offer_captured_at: float | None
    team_observation: tuple[float, float] | None = None

    def fields(self) -> dict[str, float | int | None]:
        observed_at, last_touch_at = self.team_observation or (None, None)
        return {
            'checked_at': self.checked_at,
            'offer_captured_at': self.offer_captured_at,
            'offer_age_ms': (
                None if self.offer_captured_at is None else round((self.checked_at - self.offer_captured_at) * 1000)
            ),
            'team_observed_at': observed_at,
            'team_last_touch_at': last_touch_at,
            'team_age_ms': round((self.checked_at - observed_at) * 1000) if observed_at else None,
        }


class PromptExpired(Exception):
    """The queued click no longer agrees with the latest game observation."""


@dataclass(slots=True)
class ChainRecoveryTrace:
    """Diagnostic state for the most recent selector, including its first returning HUD."""

    last_offer_at: float
    cleared: bool = False
    hud_returned: bool = False
    misses: set[tuple[bool, str]] = field(default_factory=set)


class PlayCoverPrompts:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.sample: PromptSample | None = None
        self.consumed: bool = False
        self.absent_since: float | None = None
        self.offer: tuple[tuple[PromptAction, str], ...] = ()
        self.pending: tuple[str, float] | None = None
        self.last_chain_offer_at: float | None = None
        self.chain_input_attempted: bool = False
        self.missed_chain_hud_at: float | None = None
        self.claimed_recovery_hud_at: float | None = None
        self.chain_recovery_trace: ChainRecoveryTrace | None = None

    def observe(self, sample: PromptSample) -> bool:
        """Keep duplicate protection through a short recognition dropout."""
        with self.lock:
            prev = self.sample
            if prev is not None and sample.captured_at <= prev.captured_at:
                return False
            if prev is None or sample.session != prev.session:
                self.consumed = False
                self.absent_since = None
                self.offer = ()
                self.pending = None
                self.last_chain_offer_at = None
                self.chain_input_attempted = False
                self.missed_chain_hud_at = None
                self.claimed_recovery_hud_at = None
            if not sample.targets:
                if self.absent_since is None:
                    self.absent_since = sample.captured_at
                elif sample.captured_at - self.absent_since >= _PROMPT_REARM_SECONDS:
                    self.consumed = False
                    self.offer = ()
            else:
                identity = tuple((action, target.name) for action, target in sample.targets)
                if self.pending is None:
                    if self.offer and identity != self.offer:
                        self.consumed = False
                    self.offer = identity
                self.absent_since = None
            self.sample = sample
            if sample.dispatchable and any(action != PromptAction.ASSIST for action, _ in sample.targets):
                self.last_chain_offer_at = sample.captured_at
                self.missed_chain_hud_at = None
            return True

    def accept_battle_hud(self, captured_at: float, now: float, *, has_assist: bool) -> bool:
        """Offer recovery on a fresh battle frame, under the tracker lock."""
        last_offer = self.last_chain_offer_at
        if last_offer is None or captured_at <= last_offer:
            return False
        fresh = 0 <= now - captured_at <= MISSED_CHAIN_HUD_MAX_AGE
        expired = now - last_offer > _MISSED_CHAIN_MAX_GAP
        if expired or self.chain_input_attempted or has_assist:
            self.end_chain_recovery()
        if self.last_chain_offer_at is None or not fresh or self.pending is not None:
            return False
        self.missed_chain_hud_at = captured_at
        return True

    def end_chain_recovery(self) -> None:
        self.last_chain_offer_at = None
        self.chain_input_attempted = False
        self.missed_chain_hud_at = None

    def eligible(self, action: PromptAction, name: str, now: float, session: float) -> PromptTarget | None:
        sample = self.sample
        if (sample is None or not sample.dispatchable or sample.session != session or sample.captured_at < session
                or not 0 <= now - sample.captured_at <= PROMPT_MAX_AGE or self.consumed
                or self.pending is not None):
            return None
        target = sample.target(action)
        return target if target is not None and target.name == name else None

    def confirm(self, front: str, captured_at: float) -> tuple[str, str] | None:
        with self.lock:
            if self.pending is None:
                return None
            expected, sent_at = self.pending
            if captured_at <= sent_at:
                return None
            if front == expected and captured_at - sent_at <= PROMPT_CONFIRM_SECONDS:
                self.pending = None
                return expected, 'confirmed'
            if captured_at - sent_at >= PROMPT_CONFIRM_SECONDS:
                self.pending = None
                return expected, 'unconfirmed'
            return None


def _portrait_templates(
    loader: TemplateLoader, agents: Sequence[tuple[Agent, str | None]], prefix: str, size: tuple[int, int] | None,
) -> Iterator[tuple[int, MatLike, MatLike]]:
    # Keep template loading and image preparation on the calling thread.
    for index, (agent, _) in enumerate(agents):
        for variant in agent.template_id_list:
            template = loader.get_template('battle', prefix + variant)
            if template is None or template.raw is None or template.mask is None:
                continue
            raw, mask = template.raw, template.mask
            if size is not None:
                raw = cv2.resize(raw, size)
                mask = cv2.resize(mask, size, interpolation=cv2.INTER_NEAREST)
            yield index, raw, mask


def _score_portrait(crop: MatLike, template: tuple[int, MatLike, MatLike]) -> tuple[int, MatchResult | None]:
    index, raw, mask = template
    return index, cv2_utils.match_template(
        crop, raw, _PORTRAIT_THRESHOLD - _PORTRAIT_MARGIN, mask=mask, ignore_inf=True,
    ).max


def _match_portrait(
    crop: MatLike, loader: TemplateLoader, agents: Sequence[tuple[Agent, str | None]],
    prefix: str, size: tuple[int, int] | None = None, *, trace: dict[str, object] | None = None,
    executor: ThreadPoolExecutor | None = None,
) -> tuple[str, Point] | None:
    templates = _portrait_templates(loader, agents, prefix, size)
    score = partial(_score_portrait, crop)
    matches = map(score, templates) if executor is None else executor.map(score, templates)
    best: list[MatchResult | None] = [None] * len(agents)
    usable_templates = 0
    for index, result in matches:
        usable_templates += 1
        previous = best[index]
        if result is not None and (previous is None or result.confidence > previous.confidence):
            best[index] = result
    scores = [
        (result.confidence, agent.agent_name, result.center)
        for (agent, _), result in zip(agents, best, strict=True) if result is not None
    ]
    scores.sort(key=lambda item: item[0], reverse=True)
    if trace is not None:
        trace.update(
            templates=usable_templates,
            scores=tuple((name, round(score, 4)) for score, name, _ in scores[:2]),
        )
    if not scores or scores[0][0] < _PORTRAIT_THRESHOLD:
        if trace is not None:
            trace['result'] = ('below_threshold' if scores else 'no_filtered_score' if usable_templates else 'no_template')
        return None
    if len(scores) > 1 and scores[0][0] - scores[1][0] < _PORTRAIT_MARGIN:
        if trace is not None:
            trace['result'] = 'ambiguous'
        return None
    if trace is not None:
        trace['result'] = 'matched'
    return scores[0][1], scores[0][2]


def _assist_rim(crop: MatLike, center: Point) -> bool:
    """A ready mobile portrait has a warm rim around all four quadrants."""
    hsv = cv2.cvtColor(crop, cv2.COLOR_RGB2HSV)
    y, x = np.ogrid[:crop.shape[0], :crop.shape[1]]
    dx, dy = (x - center.x) / 62, (y - center.y) / 69
    distance = dx ** 2 + dy ** 2
    ring = (distance >= 1.2) & (distance <= 2)
    hue, saturation, brightness = np.moveaxis(hsv, -1, 0)
    warm = ((hue <= 25) | (hue >= 160)) & (saturation >= 65) & (brightness >= 150)
    rim_coverage: list[float] = []
    for right in (False, True):
        for bottom in (False, True):
            quarter = ring & ((dx >= 0) == right) & ((dy >= 0) == bottom)
            if not quarter.any():
                return False
            rim_coverage.append(float(warm[quarter].mean()))
    return min(rim_coverage) >= 0.03 and sum(coverage >= 0.08 for coverage in rim_coverage) >= 2


def recognize_playcover_assist(
    screen: MatLike, loader: TemplateLoader, agents: Sequence[tuple[Agent, str | None]],
) -> tuple[tuple[PromptAction, PromptTarget], ...]:
    if screen.shape != (1080, 1920, 3):
        return ()
    crop = cv2_utils.crop_image_only(screen, _QUICK_RECT)
    if not _assist_rim(crop, _QUICK_CENTER - _QUICK_RECT.left_top):
        return ()
    match = _match_portrait(crop, loader, agents, 'avatar_quick_', _QUICK_SIZE)
    if match is None or not _assist_rim(crop, match[1]):
        return ()
    name, center = match
    return ((PromptAction.ASSIST, PromptTarget(name, center + _QUICK_RECT.left_top)),)


def recognize_playcover_chain(
    screen: MatLike, loader: TemplateLoader, agents: Sequence[tuple[Agent, str | None]], *,
    trace: dict[str, object] | None = None,
) -> tuple[tuple[PromptAction, PromptTarget], ...]:
    if screen.shape != (1080, 1920, 3):
        if trace is not None:
            trace['chain_cards_result'] = 'invalid_frame'
        return ()
    cards: dict[str, dict[str, object]] | None = (
        {side: {'result': 'skipped'} for side in ('left', 'right')} if trace is not None else None
    )
    if trace is not None:
        trace['chain_cards'] = cards
    targets: list[PromptTarget] = []
    # Score one side at a time in template order. The frame owns and joins
    # its bounded pool, even if recognition rejects a card or a worker fails.
    with ThreadPoolExecutor(max_workers=_CHAIN_MATCH_WORKERS, thread_name_prefix='od_playcover_chain') as executor:
        for side, rect in zip(('left', 'right'), _CHAIN_SEARCH, strict=True):
            card = cards[side] if cards is not None else None
            match = _match_portrait(
                cv2_utils.crop_image_only(screen, rect), loader, agents, 'avatar_chain_', _CHAIN_SIZE,
                trace=card, executor=executor,
            )
            if match is None:
                if trace is not None:
                    trace['chain_cards_result'] = f'{side}_rejected'
                return ()
            name, center = match
            targets.append(PromptTarget(name, center + rect.left_top))
            if card is not None:
                card['target'] = (name, targets[-1].point.tuple())
    if targets[0].name == targets[1].name:
        if trace is not None:
            trace['chain_cards_result'] = 'duplicate_target'
        return ()
    if trace is not None:
        trace['chain_cards_result'] = 'matched_pair'
    return (PromptAction.CHAIN_LEFT, targets[0]), (PromptAction.CHAIN_RIGHT, targets[1])


def playcover_chain_time_available(screen: MatLike, *, trace: dict[str, object] | None = None) -> bool:
    """Check for enough of the mobile countdown's centered orange fill to select safely."""
    if screen.shape != (1080, 1920, 3):
        if trace is not None:
            trace['chain_timer_result'] = 'invalid_frame'
        return False
    crop = cv2_utils.crop_image_only(screen, _CHAIN_TIMER).astype(np.int16)
    red, green, blue = np.moveaxis(crop, -1, 0)
    warm = (red > 140) & (red - green > 55) & (red - blue > 45)
    # Count columns with a substantial part of the fill. The bar shrinks
    # symmetrically and can have gaps from its translucent overlay.
    columns = int(np.count_nonzero(np.count_nonzero(warm, axis=0) >= 8))
    enough_time = columns >= 250
    if trace is not None:
        trace.update(chain_timer_columns=columns, chain_timer_result='ready' if enough_time else 'insufficient_fill')
    return enough_time
