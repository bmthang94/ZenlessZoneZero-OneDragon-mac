"""Shared labeled form controls for native editor dialogs."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import QLocale, Qt
from PySide6.QtWidgets import (
    QDialog,
    QFormLayout,
    QLabel,
    QPlainTextEdit,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    BodyLabel,
    ComboBox,
    DoubleSpinBox,
    PushButton,
    ScrollArea,
    SpinBox,
)

from one_dragon.utils.i18_utils import gt
from zzz_od.gui.view.battle_assistant.combo_editor.presentation import choice_index

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from PySide6.QtGui import QKeyEvent


def button(text: str, callback: Callable[[], None]) -> PushButton:
    control = PushButton(gt(text))
    control.clicked.connect(lambda: callback())
    return control


class EditorChoice(ComboBox):
    def keyPressEvent(self, event: QKeyEvent) -> None:
        index = self.currentIndex()
        key = event.key()
        if self.count() and key in (
            Qt.Key.Key_Up,
            Qt.Key.Key_Down,
            Qt.Key.Key_Home,
            Qt.Key.Key_End,
        ):
            targets = {
                Qt.Key.Key_Up: max(0, index - 1),
                Qt.Key.Key_Down: min(self.count() - 1, index + 1),
                Qt.Key.Key_Home: 0,
                Qt.Key.Key_End: self.count() - 1,
            }
            self.setCurrentIndex(targets[key])
            event.accept()
        elif event.text().isalnum() and not event.modifiers() & (
            Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.MetaModifier
        ):
            prefix = event.text().casefold()
            for offset in range(1, self.count() + 1):
                row = (index + offset) % self.count()
                if self.itemText(row).casefold().startswith(prefix):
                    self.setCurrentIndex(row)
                    break
            event.accept()
        else:
            super().keyPressEvent(event)


def choice(
    entries: Iterable[tuple[str, object]], selected: object = None
) -> EditorChoice:
    control = EditorChoice()
    for label, value in entries:
        control.addItem(label, userData=value)
    index = choice_index(control, selected)
    if index >= 0:
        control.setCurrentIndex(index)
    return control


def number(
    value: float, minimum: float = 0, maximum: float = 1_000_000_000
) -> DoubleSpinBox:
    control = DoubleSpinBox()
    locale = control.locale()
    locale.setNumberOptions(QLocale.NumberOption.RejectGroupSeparator)
    control.setLocale(locale)
    control.setDecimals(6)
    control.setRange(minimum, maximum)
    control.setSingleStep(0.05)
    control.setValue(value)
    return control


def integer(
    value: int, minimum: int = -2_147_483_648, maximum: int = 2_147_483_647
) -> SpinBox:
    control = SpinBox()
    control.setRange(minimum, maximum)
    control.setValue(value)
    return control


def field(form: QFormLayout, label: str, control: QWidget) -> None:
    name = QLabel(gt(label))
    name.setWordWrap(True)
    name.setBuddy(control)
    control.setAccessibleName(name.text().replace('&', ''))
    form.addRow(name, control)


def message(text: str = '') -> BodyLabel:
    label = BodyLabel(gt(text))
    label.setWordWrap(True)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    return label


def scroll_content() -> tuple[ScrollArea, QVBoxLayout]:
    area = ScrollArea()
    area.setWidgetResizable(True)
    body = QWidget()
    layout = QVBoxLayout(body)
    layout.setContentsMargins(12, 10, 12, 10)
    area.setWidget(body)
    area.enableTransparentBackground()
    return area, layout


def show_details(title: str, text: str, parent: QWidget) -> None:
    dialog = QDialog(parent)
    dialog.setWindowTitle(gt(title))
    dialog.resize(min(660, max(340, parent.window().width() - 36)), 400)
    layout = QVBoxLayout(dialog)
    detail = QPlainTextEdit(text)
    detail.setObjectName('technical-details-text')
    detail.setAccessibleName(gt(title))
    detail.setReadOnly(True)
    layout.addWidget(detail, 1)
    layout.addWidget(
        button('Close details', dialog.accept), alignment=Qt.AlignmentFlag.AlignRight
    )
    detail.setFocus()
    dialog.exec()
    dialog.deleteLater()
