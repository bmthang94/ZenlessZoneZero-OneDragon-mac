"""Interactive first-match graph with mouse and keyboard selection."""

from __future__ import annotations

from math import atan2, cos, sin
from typing import TYPE_CHECKING

from PySide6.QtCore import QPointF, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QFont, QPainter, QPainterPath, QPen, QPolygonF
from PySide6.QtWidgets import QGraphicsScene, QGraphicsView, QLabel, QVBoxLayout
from qfluentwidgets import PushButton, isDarkTheme

from one_dragon.utils.i18_utils import gt
from zzz_od.gui.view.battle_assistant.combo_editor.presentation import (
    Path,
    Preset,
    action_preview,
    action_summary,
    children,
    rule_label,
)

if TYPE_CHECKING:
    from PySide6.QtGui import QKeyEvent, QResizeEvent
    from PySide6.QtWidgets import QWidget

_MARGIN = 14
_BRANCH_GAP = 30


class BranchGraph(QGraphicsView):
    selected = Signal(int, bool)
    opened = Signal(int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.canvas: QGraphicsScene = QGraphicsScene(self)
        self.setScene(self.canvas)
        self.setMinimumSize(180, 230)
        self.setAccessibleName(gt('First-match graph'))
        self.setAccessibleDescription(
            gt(
                'Use arrow keys to choose a rule or action. Press Enter to open child rules.'
            )
        )
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorViewCenter)
        self._items: list[Preset] = []
        self._buttons: dict[tuple[int, bool], PushButton] = {}
        self._selected: tuple[int, bool] = (0, False)
        self._matched: int = -1
        self._path: Path = ()
        self._checks: dict[Path, str] = {}
        self._match: Path = ()
        self._team: list[str] | None = None
        self._render_width: int = 0

    def render_rules(
        self,
        items: list[Preset],
        path: Path,
        checks: dict[Path, str],
        match: Path,
        team: list[str] | None = None,
    ) -> None:
        self._items = items
        self._path, self._checks, self._match, self._team = path, checks, match, team
        self._draw()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        if self._items and self._width() != self._render_width:
            self._draw()
            self.highlight(*self._selected, reveal=True)

    def _width(self) -> int:
        return min(880, max(325, self.width() - 20))

    def _draw(self) -> None:
        path = self._path
        self._matched = (
            self._match[len(path)]
            if self._match[: len(path)] == path and len(self._match) > len(path)
            else -1
        )
        self._buttons.clear()
        self.canvas.clear()
        dark = isDarkTheme()
        self.setBackgroundBrush(QColor('#22282f' if dark else '#f2f6fb'))
        next_color = QColor('#9eb3d0' if dark else '#557097')
        match_color = QColor('#75dcbc' if dark else '#08765e')
        self._render_width = width = self._width()
        gap = 57 if width < 530 else 81
        available = width - 2 * _MARGIN - gap
        condition_width = int(available * 0.57)
        action_width = available - condition_width
        left = _MARGIN
        right = left + condition_width + gap
        top = _MARGIN
        for index, node in enumerate(self._items):
            group = children(node)
            operations = node.get('operations', [])
            if group:
                output = gt('{count} child rules').format(count=len(group))
                output_detail = output
            else:
                output = action_preview(operations, self._team) or gt(
                    'Template reference'
                )
                output_detail = action_summary(operations, self._team) or output
            status = self._checks.get((*path, index), '')
            heading = gt('Rule {number}').format(number=index + 1)
            if status:
                heading += f' · {status}'
            condition_height = self._node(
                index,
                False,
                left,
                top,
                condition_width,
                heading,
                rule_label(node, lines=True),
            )
            action_height = self._node(
                index,
                True,
                right,
                top,
                action_width,
                gt('Open rules') if group else gt('Actions'),
                output,
                tooltip=output_detail,
            )
            color = match_color if index == self._matched else next_color
            y = top + min(condition_height, action_height) / 2
            self._edge((left + condition_width, y), (right - 3, y), color)
            self._caption(
                gt('Match') if node.get('states') else gt('Default'),
                left + condition_width + 4,
                y - 19,
                color,
            )
            following = top + max(condition_height, action_height) + _BRANCH_GAP
            if node.get('states') or group:
                x = left + min(24, condition_width / 2)
                fallthrough = (
                    gt('Next if no match')
                    if index + 1 < len(self._items)
                    else gt('No matching leaf in this group')
                )
                self._edge(
                    (x, top + condition_height),
                    (x, following - 3),
                    next_color,
                    dashed=True,
                )
                self._caption(fallthrough, x + 10, following - 25, next_color)
            top = following

        self.canvas.setSceneRect(0, 0, width, max(100, top + 4))
        self.highlight(*self._selected)

    def _node(
        self,
        index: int,
        output: bool,
        x: int,
        y: int,
        width: int,
        heading: str,
        details: str,
        *,
        tooltip: str = '',
    ) -> int:
        button = PushButton()
        button.setCheckable(True)
        button.setAccessibleName(f'{heading}. {tooltip or details}')
        button.setToolTip(tooltip or details)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        layout = QVBoxLayout(button)
        layout.setContentsMargins(11, 6, 11, 6)
        layout.setSpacing(2)
        height = 14
        for text, bold in ((heading, True), (details, False)):
            label = QLabel(text)
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setWordWrap(True)
            label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            font = label.font()
            font.setBold(bold)
            label.setFont(font)
            height += label.heightForWidth(width - 22)
            layout.addWidget(label)
        button.setFixedSize(width, height)
        button.clicked.connect(lambda: self._activate(index, output))
        proxy = self.canvas.addWidget(button)
        proxy.setPos(x, y)
        self._buttons[index, output] = button
        return height

    def _edge(
        self,
        start: tuple[float, float],
        end: tuple[float, float],
        color: QColor,
        *,
        dashed: bool = False,
    ) -> None:
        a, b = QPointF(*start), QPointF(*end)
        line = QPainterPath(a)
        line.lineTo(b)
        pen = QPen(
            color, 1.5, Qt.PenStyle.DashLine if dashed else Qt.PenStyle.SolidLine
        )
        self.canvas.addPath(line, pen)
        angle = atan2(b.y() - a.y(), b.x() - a.x())
        arrow = [
            b,
            *(
                b - QPointF(7 * cos(angle + off), 7 * sin(angle + off))
                for off in (-0.5, 0.5)
            ),
        ]
        self.canvas.addPolygon(QPolygonF(arrow), QPen(Qt.PenStyle.NoPen), QBrush(color))

    def _caption(self, text: str, x: float, y: float, color: QColor) -> None:
        label = self.canvas.addSimpleText(text, QFont(self.font().family(), 9))
        label.setBrush(color)
        label.setPos(x, y)

    def _activate(self, index: int, output: bool) -> None:
        self.highlight(index, output)
        self.selected.emit(index, output)
        if output and children(self._items[index]):
            self.opened.emit(index)

    def highlight(self, index: int, output: bool, *, reveal: bool = False) -> None:
        self._selected = (index, output)
        dark = isDarkTheme()
        for key, button in self._buttons.items():
            chosen = key == self._selected
            button.setChecked(chosen)
            matched = key[0] == self._matched
            border = (
                ('#7fb3ff' if dark else '#1767bb')
                if chosen
                else (
                    ('#75dcbc' if dark else '#08765e')
                    if matched
                    else ('#586574' if dark else '#c2ccda')
                )
            )
            bg = (
                ('#263e5a' if dark else '#e0edff')
                if chosen
                else (
                    ('#203b35' if dark else '#e0f3ed')
                    if matched
                    else ('#2e353f' if dark else '#ffffff')
                )
            )
            button.setStyleSheet(
                f'PushButton {{text-align:left; padding:8px 11px; border:2px solid {border};'
                f'border-radius:8px; background:{bg};}}'
                'PushButton:focus {border:2px solid #196ccb;}'
            )
        if reveal and self._selected in self._buttons:
            self.ensureVisible(
                self._buttons[self._selected].graphicsProxyWidget(), 12, 20
            )

    def zoom(self, factor: float) -> None:
        scale = self.transform().m11() * factor
        if 0.35 <= scale <= 2.0:
            self.scale(factor, factor)

    def fit(self) -> None:
        self.fitInView(self.canvas.sceneRect(), Qt.AspectRatioMode.KeepAspectRatio)
        if self.transform().m11() > 1.0:
            self.resetTransform()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        key = event.key()
        index, output = self._selected
        if self._items and key in (
            Qt.Key.Key_Up,
            Qt.Key.Key_Down,
            Qt.Key.Key_Left,
            Qt.Key.Key_Right,
        ):
            if key == Qt.Key.Key_Up:
                index -= 1
            elif key == Qt.Key.Key_Down:
                index += 1
            else:
                output = key == Qt.Key.Key_Right
            index = min(max(index, 0), len(self._items) - 1)
            self.highlight(index, output, reveal=True)
            self.selected.emit(index, output)
            event.accept()
        elif self._items and key in (
            Qt.Key.Key_Return,
            Qt.Key.Key_Enter,
            Qt.Key.Key_Space,
        ):
            self._activate(min(max(index, 0), len(self._items) - 1), output)
            event.accept()
        else:
            super().keyPressEvent(event)
