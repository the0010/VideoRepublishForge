"""确认框的唯一入口：必须是自带原生窗口的顶层 ``QDialog``。

**不要**用 qfluentwidgets 的 `MessageBox` / `MessageBoxBase` 做确认框。它们继承
`MaskDialogBase`，构造时 `setWindowFlags(Qt.FramelessWindowHint)` 把窗口类型退化成
`Qt::Widget`——于是它只是宿主窗口里的一个**子控件**，没有自己的 HWND（实测
`windowHandle() is None`）。Windows 对 `WS_DISABLED` 的窗口会直接丢弃发往它**以及它
全部子控件**的鼠标与键盘消息，所以宿主窗口一旦被置成禁用（原生模态泄漏、见
`gui/window_input_watchdog.py`），这种弹窗就变成一个既点不动、也关不掉、Esc 也无效的
死框，用户只能杀进程。

`QDialog` 有自己的 HWND，宿主被禁用时它照样收得到输入；`EnumWindows` 也看得见它，
看门狗因此不会把「正常的原生模态」误判成泄漏。标准标题栏与项目其余 5 个对话框一致，
深浅由 `install_native_title_bar_sync` 跟随主题。
"""

from __future__ import annotations

from typing import Optional, Sequence

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import (
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import BodyLabel, PrimaryPushButton, PushButton

from gui.fluent_theme import apply_primary_button_style
from gui.native_title_bar import install_native_title_bar_sync
from gui.window_input_watchdog import native_modal


#: `ConfirmDialog.exec()` 在用户选了额外按钮时的返回码。`Accepted`/`Rejected` 是 1/0，
#: 从 2 起编号不会撞上。
EXTRA_RESULT_BASE = 2


class ConfirmDialog(QDialog):
    """标题 + 正文 + 「是/否」两个按钮的确认框，可再插若干额外选项按钮。

    ``extra_buttons`` 里的第 i 个按钮对应返回码 ``EXTRA_RESULT_BASE + i``；
    `_FallbackChoiceDialog` 那种三选一就是靠它表达的。
    """

    def __init__(
        self,
        title: str,
        content: str,
        parent: Optional[QWidget] = None,
        yes_text: str = "是",
        no_text: str = "否",
        extra_buttons: Sequence[str] = (),
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        # 只关标题栏的 ? 按钮，不动其余标志：一旦整体重设 flags 就有把窗口类型
        # 退化成子控件的风险，那正是本模块要躲开的坑。
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowContextHelpButtonHint)
        self.setMinimumWidth(420)
        self.setMaximumWidth(720)
        install_native_title_bar_sync(self)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(14)

        self.titleLabel = QLabel(title, self)
        self.titleLabel.setStyleSheet("font-size: 18px; font-weight: 600;")
        self.titleLabel.setWordWrap(True)
        layout.addWidget(self.titleLabel)

        self.contentLabel = BodyLabel(content, self)
        self.contentLabel.setWordWrap(True)
        # 出错信息、文件名列表经常要复制出去贴到别处。
        self.contentLabel.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(self.contentLabel, 1)

        button_row = QHBoxLayout()
        button_row.setSpacing(10)
        button_row.addStretch(1)

        self.extraButtons = []
        for index, text in enumerate(extra_buttons):
            button = PushButton(text, self)
            button.clicked.connect(
                lambda _checked=False, code=EXTRA_RESULT_BASE + index: self.done(code)
            )
            button_row.addWidget(button)
            self.extraButtons.append(button)

        self.yesButton = PrimaryPushButton(yes_text, self)
        apply_primary_button_style(self.yesButton)
        self.cancelButton = PushButton(no_text, self)
        self.yesButton.clicked.connect(self.accept)
        self.cancelButton.clicked.connect(self.reject)
        button_row.addWidget(self.yesButton)
        button_row.addWidget(self.cancelButton)
        layout.addLayout(button_row)

        # 默认落在「否」上：确认框的安全默认永远是不做事。Esc 走 QDialog.reject，
        # 与它一致。
        self.cancelButton.setDefault(True)
        self.cancelButton.setFocus()

        self.adjustSize()


def ask(
    title: str,
    content: str,
    parent: Optional[QWidget] = None,
    yes_text: str = "是",
    no_text: str = "否",
) -> bool:
    """弹一个确认框，用户选「是」返回 True。

    全项目的确认框都必须走这里——`tests/test_all.py` 有 AST 守卫禁止别处再直接
    `MessageBox(...).exec()`。
    """
    dialog = ConfirmDialog(title, content, parent, yes_text=yes_text, no_text=no_text)
    with native_modal(f"ConfirmDialog({title})", parent):
        return dialog.exec() == QDialog.Accepted


class FileDialog:
    """`QFileDialog` 四个静态入口的同签名替身，多的只是模态出口校验。

    系统文件对话框是本进程里最常开的原生模态，也就是最常见的
    「`EnableWindow(FALSE)` 没还回来」来源。全项目一律走这里，别再直接调
    `QFileDialog`——`tests/test_all.py` 有 AST 守卫盯着。
    """

    @staticmethod
    def getOpenFileName(parent=None, caption="", directory="", filter="") -> tuple:
        with native_modal(f"QFileDialog.getOpenFileName({caption})", parent):
            return QFileDialog.getOpenFileName(parent, caption, directory, filter)

    @staticmethod
    def getOpenFileNames(parent=None, caption="", directory="", filter="") -> tuple:
        with native_modal(f"QFileDialog.getOpenFileNames({caption})", parent):
            return QFileDialog.getOpenFileNames(parent, caption, directory, filter)

    @staticmethod
    def getSaveFileName(parent=None, caption="", directory="", filter="") -> tuple:
        with native_modal(f"QFileDialog.getSaveFileName({caption})", parent):
            return QFileDialog.getSaveFileName(parent, caption, directory, filter)

    @staticmethod
    def getExistingDirectory(parent=None, caption="", directory="") -> str:
        with native_modal(f"QFileDialog.getExistingDirectory({caption})", parent):
            return QFileDialog.getExistingDirectory(parent, caption, directory)


def exec_modal(dialog: QDialog, label: str, owner: Optional[QWidget] = None) -> int:
    """跑一个自建的原生模态对话框，出口同样校验宿主窗口的输入。

    `owner` 省略时取对话框自己的 parent。
    """
    with native_modal(label, owner if owner is not None else dialog.parentWidget()):
        return dialog.exec()
