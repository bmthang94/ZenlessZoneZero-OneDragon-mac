"""Interactive first-match graph with mouse and keyboard selection."""

from __future__ import annotations

from math import atan2, cos, sin
from typing import TYPE_CHECKING

from PySide6.QtCore import QPointF, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QFont, QPainter, QPainterPath, QPen, QPolygonF
from PySide6.QtWidgets import QGraphicsScene, QGraphicsView
from qfluentwidgets import PushButton, isDarkTheme

from one_dragon.utils.i18_utils import gt
from zzz_od.gui.view.battle_assistant.combo_editor.presentation import (
    Path,
    Preset,
    action_summary,
    children,
    rule_label,
)

if TYPE_CHECKING:
    from PySide6.QtGui import QKeyEvent
    from PySide6.QtWidgets import QWidget

_NODE_WIDTH = 247
_NODE_HEIGHT = 64
_COLUMN = 355
_ROW = 102
_MARGIN = 20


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

    def render_rules(
        self,
        items: list[Preset],
        path: Path,
        checks: dict[Path, str],
        match: Path,
        team: list[str] | None = None,
    ) -> None:
        self._items = items
        self._matched = (
            match[len(path)]
            if match[: len(path)] == path and len(match) > len(path)
            else -1
        )
        self._buttons.clear()
        self.canvas.clear()
        dark = isDarkTheme()
        self.setBackgroundBrush(QColor('#22282f' if dark else '#f2f6fb'))
        next_color = QColor('#9eb3d0' if dark else '#557097')
        match_color = QColor('#75dcbc' if dark else '#08765e')

        for index, node in enumerate(items):
            top = _MARGIN + _ROW * index
            left = _MARGIN
            right = left + _COLUMN
            decision = rule_label(node)
            group = children(node)
            output = (
                gt('{count} child rules').format(count=len(group))
                if group
                else action_summary(node.get('operations', []), team)
                or gt('Template reference')
            )
            status = checks.get((*path, index), '')
            self._node(
                index,
                False,
                left,
                top,
                gt('Rule {number}').format(number=index + 1),
                decision,
                status,
            )
            self._node(
                index,
                True,
                right,
                top,
                gt('Open rules') if group else gt('Actions'),
                output,
            )
            color = match_color if index == self._matched else next_color
            y = top + _NODE_HEIGHT / 2
            self._edge((left + _NODE_WIDTH, y), (right - 3, y), color)
            self._caption(
                gt('Match') if node.get('states') else gt('Default'),
                left + _NODE_WIDTH + 9,
                y - 22,
                color,
            )
            if node.get('states') or group:
                x = left + _NODE_WIDTH / 2
                next_y = top + _ROW - 3
                self._edge(
                    (x, top + _NODE_HEIGHT), (x, next_y), next_color, dashed=True
                )
                if index + 1 < len(items):
                    self._caption(
                        gt('Next if no match'),
                        x + 8,
                        top + _NODE_HEIGHT + 5,
                        next_color,
                    )
                else:
                    self._caption(
                        gt('No matching leaf in this group'),
                        x + 8,
                        next_y - 13,
                        next_color,
                    )

        self.canvas.setSceneRect(
            0, 0, _COLUMN + _NODE_WIDTH + 2 * _MARGIN, max(100, len(items) * _ROW + 42)
        )
        self.highlight(*self._selected)

    def _node(
        self,
        index: int,
        output: bool,
        x: int,
        y: int,
        heading: str,
        details: str,
        status: str = '',
    ) -> None:
        button = PushButton()
        button.setCheckable(True)
        metrics = button.fontMetrics()
        brief = metrics.elidedText(
            details, Qt.TextElideMode.ElideRight, _NODE_WIDTH - 24
        )
        title = f'{heading} · {status}' if status else heading
        button.setText(f'{title}\n{brief}')
        button.setAccessibleName(f'{title}. {details}')
        button.setToolTip(details)
        button.setFixedSize(_NODE_WIDTH, _NODE_HEIGHT)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.clicked.connect(lambda: self._activate(index, output))
        proxy = self.canvas.addWidget(button)
        proxy.setPos(x, y)
        self._buttons[index, output] = button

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
            self.ensureVisible(self._buttons[self._selected].graphicsProxyWidget())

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
