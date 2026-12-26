"""Install and inspect the optional official OpenCode CLI dependency."""

from __future__ import annotations

import os
import shutil
import tempfile
import threading
from pathlib import Path

from PyQt5.QtCore import QThread, Qt, QUrl, pyqtSignal
from PyQt5.QtGui import QDesktopServices
from qfluentwidgets import (
    FluentIcon, InfoBar, InfoBarPosition, PrimaryPushButton, PushButton,
    SettingCard, ToolButton,
)

from core.llm.opencode_cli import OpenCodeCLIClient
from gui.fluent_dialogs import FileDialog
from gui.setting_cards import wrap_setting_card_text
from gui.fluent_theme import apply_primary_button_style
from gui.line_icons import LineIcon
from subforge_app.local_data_paths import OPENCODE_CLI_PATH
from subforge_app.components.opencode_cli_install import (
    install_opencode_cli, OpenCodeInstallError, OpenCodeInstallCancelled,
)


class _VersionWorker(QThread):
    checked = pyqtSignal(str)
    result = pyqtSignal(str, str)

    def __init__(self, parent=None, *, install=False):
        super().__init__(parent)
        self.client = OpenCodeCLIClient()
        self.install = install
        self.cancelled = threading.Event()

    def cancel(self):
        self.cancelled.set()
        self.client.cancel()

    def run(self):
        try:
            version = install_opencode_cli(stop_checker=self.cancelled.is_set, on_progress=self.checked.emit) if self.install else self.client.version()
            self.result.emit("success", f"已就绪 · v{version}")
        except OpenCodeInstallCancelled:
            self.result.emit("warning", "安装已取消，原 CLI 保留")
        except OpenCodeInstallError as error:
            self.result.emit("error", str(error))
        except Exception:
            self.result.emit("error", "检查失败，请确认已安装 OpenCode v2 CLI")
        finally:
            self.client.close()


class OpenCodeCLICard(SettingCard):
    def __init__(self, parent=None):
        super().__init__(FluentIcon.DEVELOPER_TOOLS, "OpenCode CLI", "未安装", parent)
        self._worker = None
        self.setIconSize(22, 22)
        self.install_button = PushButton("立即安装", self)
        self.install_button.setToolTip("从官方来源一键安装 OpenCode v2 CLI")
        self.select_button = PushButton("导入", self)
        self.select_button.setIcon(LineIcon.DOWNLOAD)
        self.select_button.setToolTip("选择并导入官方 opencode.exe")
        self.folder_button = ToolButton(LineIcon.FOLDER, self)
        self.folder_button.setToolTip("打开组件目录")
        self.check_button = PrimaryPushButton("检查", self)
        apply_primary_button_style(self.check_button)
        for button in (self.install_button, self.select_button, self.folder_button, self.check_button):
            button.setFixedHeight(self.check_button.sizeHint().height())
            self.hBoxLayout.addWidget(button, 0, Qt.AlignVCenter)
            self.hBoxLayout.addSpacing(8)
        self.hBoxLayout.addSpacing(8)
        self.install_button.clicked.connect(self._install)
        self.select_button.clicked.connect(self._select)
        self.check_button.clicked.connect(self._check)
        self.folder_button.clicked.connect(self._open_folder)
        self._set_status("已放置，待检查" if OPENCODE_CLI_PATH.is_file() else "未安装")
        wrap_setting_card_text(self)

    def _set_status(self, status: str):
        self.setContent(f"{status} · Free 模型翻译")
        self.contentLabel.setToolTip(
            "OpenCode (local) 需要官方 v2 CLI；可从官方来源安装，或导入 opencode.exe。"
            f"\n组件目录：{OPENCODE_CLI_PATH.parent}"
        )

    def _show_result(self, level: str, status: str):
        self._set_status(status)
        notify = getattr(InfoBar, level)
        notify(
            title="OpenCode CLI", content=status, parent=self.window(),
            position=InfoBarPosition.TOP_RIGHT, duration=6000, isClosable=True,
        )

    def _select(self):
        selected, _ = FileDialog.getOpenFileName(self, "选择 OpenCode v2 CLI", "", "OpenCode CLI (opencode.exe)")
        if not selected:
            return
        source = Path(selected)
        temporary = None
        try:
            OPENCODE_CLI_PATH.parent.mkdir(parents=True, exist_ok=True)
            if source.resolve() != OPENCODE_CLI_PATH.resolve():
                with tempfile.NamedTemporaryFile(dir=OPENCODE_CLI_PATH.parent, suffix=".tmp", delete=False) as stream:
                    temporary = Path(stream.name)
                    with source.open("rb") as origin:
                        shutil.copyfileobj(origin, stream)
                os.replace(temporary, OPENCODE_CLI_PATH)
                temporary = None
            self._check()
        except OSError:
            self._show_result("error", "导入失败，请确认文件可读取且 CLI 未被占用")
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def _check(self):
        if self._worker is not None:
            return
        self._start_worker(install=False)

    def _install(self):
        if self._worker is not None:
            if self._worker.install:
                self._worker.cancel()
                self._set_status("正在取消安装")
            return
        self._start_worker(install=True)

    def _start_worker(self, *, install):
        self._set_status("正在安装" if install else "正在检查版本")
        self.check_button.setEnabled(False)
        self.select_button.setEnabled(False)
        self.install_button.setEnabled(install)
        self.install_button.setText("取消安装" if install else "立即安装")
        worker = _VersionWorker(self, install=install)
        self._worker = worker
        worker.checked.connect(self._set_status)
        worker.result.connect(self._show_result)
        worker.finished.connect(self._finished)
        worker.start()

    def _finished(self):
        worker = self._worker
        self._worker = None
        self.check_button.setEnabled(True)
        self.select_button.setEnabled(True)
        self.install_button.setEnabled(True)
        self.install_button.setText("立即安装")
        if worker is not None:
            worker.deleteLater()

    def _open_folder(self):
        OPENCODE_CLI_PATH.parent.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(OPENCODE_CLI_PATH.parent)))

    def shutdown(self):
        if self._worker is not None:
            self._worker.cancel()
            self._worker.wait()
