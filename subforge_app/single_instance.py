"""Cross-process ownership for the supported LinguaForge desktop entry point."""

from __future__ import annotations

import logging
import time

from PyQt5.QtCore import QObject, QSharedMemory, pyqtSignal
from PyQt5.QtNetwork import QLocalServer, QLocalSocket

logger = logging.getLogger(__name__)


DEFAULT_INSTANCE_NAME = "LinguaForge-Desktop-6f01c3a4"

#: 门禁超时后那一次「尽力通知」的独立预算。循环里每轮最多只给通知 100ms，
#: 主实例正忙时可能一次都连不上；没有这次兜底，第二个进程会静默退出，用户双击
#: 图标看不到任何反应——既没有新窗口，已有窗口也不会置前。
FINAL_NOTIFY_TIMEOUT_MS = 500


class SingleInstanceError(RuntimeError):
    """Raised when instance ownership cannot be determined safely."""


class SingleInstanceGuard(QObject):
    """Own a shared-memory key or notify the process that already owns it."""

    activation_requested = pyqtSignal()

    def __init__(
        self,
        name: str = DEFAULT_INSTANCE_NAME,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._name = name
        self._ownership = QSharedMemory(name, self)
        self._server = QLocalServer(self)
        self._server.setSocketOptions(QLocalServer.UserAccessOption)
        self._server.newConnection.connect(self._accept_connections)

    def acquire(self, timeout_ms: int = 1000) -> bool:
        """Return true for the primary process and false for a duplicate."""
        if self._ownership.isAttached():
            return True
        deadline = time.monotonic() + max(timeout_ms, 0) / 1000
        while True:
            if self._ownership.create(1):
                if not self._listen_with_cleanup():
                    error = self._server.errorString()
                    self._ownership.detach()
                    raise SingleInstanceError(
                        f"无法启动 VideoRepublishForge 实例通知服务：{error}"
                    )
                return True

            if self._ownership.error() != QSharedMemory.AlreadyExists:
                raise SingleInstanceError(
                    f"无法建立 VideoRepublishForge 单实例门禁：{self._ownership.errorString()}"
                )

            remaining_ms = max(0, int((deadline - time.monotonic()) * 1000))
            if self._notify_primary(min(remaining_ms, 100)):
                return False
            if remaining_ms == 0:
                if not self._notify_primary(FINAL_NOTIFY_TIMEOUT_MS):
                    logger.warning(
                        "[single_instance] 已有实例存在但通知失败，"
                        "已有窗口不会被唤起 | 服务名: %s",
                        self._server_name,
                    )
                return False
            time.sleep(min(0.025, remaining_ms / 1000))

    @property
    def _server_name(self) -> str:
        return f"{self._name}-activation"

    def _listen_with_cleanup(self) -> bool:
        """监听失败时先清理残留的管道/socket 名再试一次。

        我们已经拿到了共享内存所有权，所以此刻同名服务端一定是上一次进程崩溃留下
        的残骸，而不是另一个活着的实例。没有这一步，残骸不消失就每次启动都失败，
        程序没有任何自愈路径——Qt 对这一场景的标准处理就是先 ``removeServer``。
        """
        if self._server.listen(self._server_name):
            return True
        QLocalServer.removeServer(self._server_name)
        return bool(self._server.listen(self._server_name))

    def _notify_primary(self, timeout_ms: int) -> bool:
        socket = QLocalSocket(self)
        socket.connectToServer(f"{self._name}-activation")
        if not socket.waitForConnected(max(timeout_ms, 1)):
            socket.deleteLater()
            return False
        socket.write(b"activate")
        socket.waitForBytesWritten(max(timeout_ms, 1))
        socket.disconnectFromServer()
        socket.deleteLater()
        return True

    def _accept_connections(self) -> None:
        while self._server.hasPendingConnections():
            socket = self._server.nextPendingConnection()
            if socket is None:
                continue
            self.activation_requested.emit()
            socket.disconnectFromServer()
            socket.deleteLater()

    def close(self) -> None:
        """Release notification and ownership resources deterministically."""
        was_listening = self._server.isListening()
        self._server.close()
        if was_listening:
            # close() 不清理服务端名称；不清就是下一次启动要面对的残骸。
            QLocalServer.removeServer(self._server_name)
        if self._ownership.isAttached():
            self._ownership.detach()
