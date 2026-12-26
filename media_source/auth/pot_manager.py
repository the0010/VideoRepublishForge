"""Lifecycle management for the optional local bgutil POT Provider."""

from __future__ import annotations

import atexit
import json
import os
import socket
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.request import Request, build_opener, ProxyHandler

from subforge_app.components import configured_component_resolver

from ..models import OnlineVideoSettings


@dataclass(frozen=True, slots=True)
class PotProviderStatus:
    enabled: bool
    running: bool
    base_url: str = ""
    degraded_reason: str = ""


class PotProviderManager:
    """Start the local provider on demand and stop it with every owner lifecycle."""

    def __init__(
        self,
        settings: OnlineVideoSettings,
        app_root: str | Path | None = None,
        *,
        process_factory: Callable[..., Any] = subprocess.Popen,
        health_check: Callable[[str], bool] | None = None,
    ) -> None:
        self.settings = settings
        self.app_root = Path(app_root) if app_root else Path(__file__).resolve().parents[2]
        self._component_resolver = configured_component_resolver(app_root=self.app_root)
        self._process_factory = process_factory
        self._health_check = health_check or self._probe_provider
        self._process: Any | None = None
        self._base_url = ""
        #: 最近一次签发失败或真实 yt-dlp 请求退化的原因。
        self._probe_reason = ""
        self._status = PotProviderStatus(settings.pot_provider_enabled, False)
        self._lock = threading.RLock()
        self._leases = 0
        atexit.register(self.stop)

    @property
    def status(self) -> PotProviderStatus:
        return self._status

    def start_if_enabled(self) -> PotProviderStatus:
        """Take a lease on the shared provider, starting it if not already running."""
        with self._lock:
            self._leases += 1
            return self._start_locked()

    def release(self, *, stop_when_idle: bool = False) -> None:
        """Give up a lease taken by ``start_if_enabled``; a linger by default so other
        concurrent downloads can keep using an already-running provider."""
        with self._lock:
            self._leases = max(0, self._leases - 1)
            if stop_when_idle and self._leases == 0:
                self._stop_locked()

    def _start_locked(self) -> PotProviderStatus:
        if not self.settings.pot_provider_enabled:
            self._status = PotProviderStatus(False, False)
            return self._status
        if self._process and self._process.poll() is None and self._health_check(self._base_url):
            self._status = PotProviderStatus(True, True, self._base_url)
            return self._status
        executable = self._component_resolver.resolve("pot-provider").path
        if executable is None:
            # 这是整包判据：解析要求 exe 与三个 yt-dlp 插件文件同时就位，所以
            # "executable was not found" 会把「插件缺一个」误报成「没装 exe」。
            self._status = PotProviderStatus(
                True,
                False,
                degraded_reason=(
                    "Local POT Provider bundle was not resolved "
                    "(needs bgutil-pot-provider.exe and its yt-dlp plugin files)."
                ),
            )
            return self._status
        port = self._free_port()
        self._base_url = f"http://127.0.0.1:{port}"
        environment = os.environ.copy()
        if self.settings.proxy:
            environment.update({"HTTP_PROXY": self.settings.proxy, "HTTPS_PROXY": self.settings.proxy, "ALL_PROXY": self.settings.proxy})
        try:
            self._process = self._process_factory(
                [str(executable), "server", "--host", "127.0.0.1", "--port", str(port)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=environment,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
            )
        except OSError:
            self._process = None
            self._status = PotProviderStatus(True, False, degraded_reason="Local POT Provider could not be started.")
            return self._status
        deadline = time.monotonic() + self.settings.pot_provider_timeout_seconds
        while time.monotonic() < deadline:
            if self._process.poll() is not None:
                break
            if self._health_check(self._base_url):
                self._status = PotProviderStatus(True, True, self._base_url)
                return self._status
            time.sleep(0.1)
        self._stop_locked()
        # 「起来了但签不出 Token」和「根本没起来」是两种完全不同的故障，
        # 前者才是那条能让人动手修的信息。
        self._status = PotProviderStatus(
            True,
            False,
            degraded_reason=self._probe_reason or "Local POT Provider did not become ready.",
        )
        return self._status

    def extractor_args(self) -> list[str]:
        if self._status.running:
            return ["--extractor-args", f"youtubepot-bgutilhttp:base_url={self._status.base_url}"]
        return []

    def stop(self) -> None:
        """Force-stop regardless of outstanding leases: only for close()/atexit/service rebuild."""
        with self._lock:
            self._leases = 0
            self._stop_locked()

    def _stop_locked(self) -> None:
        """停掉 provider。这条路径跑在关窗的 GUI 线程上，每一步都要按秒计价。

        原来的顺序是「无条件 HTTP /shutdown（timeout=1）-> taskkill /F /T ->
        terminate + wait(2)」，本机实测最坏约 3.5 秒，其中 1.086 秒花在往一个
        已经没人监听的端口发 POST、0.454 秒花在 taskkill 上。三处都改了：

        1. 进程已经退出（``poll()`` 不是 None）时根本不发 HTTP —— 那一秒是纯等
           连接超时，端口后面没有任何东西。
        2. HTTP 超时从 1 秒降到 0.2 秒：对端是本机 127.0.0.1 的一个 HTTP 服务器，
           活着的话 200 毫秒绰绰有余；不活的话早失败早好。
        3. ``taskkill`` 从常规手段降级成兜底，只在 ``terminate()`` 没能让进程在
           超时内退出时才用。正常情况下 ``terminate()`` 就够，省掉一次进程创建。
        """
        process = self._process
        base_url = self._base_url
        self._process = None
        self._base_url = ""
        already_exited = process is None or process.poll() is not None
        if base_url and not already_exited:
            self._shutdown(base_url)
        if already_exited:
            self._status = PotProviderStatus(self.settings.pot_provider_enabled, False)
            return
        try:
            process.terminate()
            process.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            self._force_kill(process)
        self._status = PotProviderStatus(self.settings.pot_provider_enabled, False)

    @staticmethod
    def _force_kill(process: Any) -> None:
        """`terminate()` 没能收掉进程时的兜底。

        Windows 上先走 ``taskkill /F /T``：provider 会派生子进程，``kill()`` 只
        管得了它自己，剩下的就成了没人认领的孤儿。非 Windows 直接 ``kill()``。
        """
        pid = getattr(process, "pid", None)
        if os.name == "nt" and pid is not None:
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except OSError:
                pass
        try:
            process.kill()
        except OSError:
            pass

    @staticmethod
    def _free_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as socket_handle:
            socket_handle.bind(("127.0.0.1", 0))
            return int(socket_handle.getsockname()[1])

    @staticmethod
    def _ping(base_url: str) -> bool:
        try:
            opener = build_opener(ProxyHandler({}))
            with opener.open(Request(f"{base_url}/ping"), timeout=1) as response:
                return response.status == 200 and isinstance(json.loads(response.read().decode("utf-8")), dict)
        except Exception:
            return False

    def _probe_provider(self, base_url: str) -> bool:
        """就绪判据：不是「端口有人应答」，而是「真的签得出一个 PO Token」。

        ``/ping`` 在 provider 完全没法出 Token 的时候照样返回 200——插件与
        yt-dlp 版本不匹配、BotGuard 还没预热、机器没网，全都是 ping 通、
        ``/get_pot`` 失败。只看 ping 的后果是解析照常「成功」返回，但 YouTube
        把需要 PO Token 的字幕全部丢掉、把 DASH 档位降级成预合流 HLS，界面上
        表现为「没有在线字幕、没有音频流」，而日志里一个字都没有。
        """
        if not self._ping(base_url):
            return False
        token, reason = self._request_probe_token(base_url)
        if token:
            self._probe_reason = ""
            return True
        self._probe_reason = reason
        return False

    def report_degraded(self, reason: str) -> None:
        """Record a failure observed by the real yt-dlp/provider integration path."""
        with self._lock:
            self._probe_reason = reason
            self._status = PotProviderStatus(
                self.settings.pot_provider_enabled,
                False,
                degraded_reason=reason,
            )

    def _request_probe_token(self, base_url: str) -> tuple[str, str]:
        """Ask the provider for one throwaway token; returns ``(token, reason)``."""
        payload = json.dumps({"content_binding": "subforge-readiness-probe"}).encode("utf-8")
        request = Request(
            f"{base_url}/get_pot",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        # 冷启动的 BotGuard 要跑一遍 JS 挑战，比 ping 慢一个量级；用户把
        # ``pot_provider_timeout_seconds`` 调小是为了别在挂死的端口上干等，
        # 不是为了在预热上卡死自己。
        timeout = max(20.0, float(self.settings.pot_provider_timeout_seconds or 0))
        try:
            opener = build_opener(ProxyHandler({}))
            with opener.open(request, timeout=timeout) as response:
                document = json.loads(response.read().decode("utf-8"))
        except Exception as error:  # noqa: BLE001 - 任何失败都只是「没就绪」
            return "", f"本地 POT Provider 无法签发 PO Token（{type(error).__name__}）。"
        if not isinstance(document, dict):
            return "", "本地 POT Provider 的 /get_pot 返回了非预期的响应。"
        if message := document.get("error"):
            return "", f"本地 POT Provider 拒绝签发 PO Token：{message}"
        token = document.get("poToken")
        if not isinstance(token, str) or not token:
            return "", "本地 POT Provider 的 /get_pot 没有返回 poToken。"
        return token, ""

    @staticmethod
    def _shutdown(base_url: str) -> None:
        try:
            opener = build_opener(ProxyHandler({}))
            # 0.2 秒：对端是 127.0.0.1 上的一个 HTTP 服务器，活着就一定在这个
            # 量级内应答；不活着的话这一秒是纯粹的连接超时，而它压在关窗的
            # GUI 线程上（本机实测 1.086 秒）。
            opener.open(
                Request(f"{base_url}/shutdown", method="POST", data=b"{}"),
                timeout=0.2,
            ).close()
        except Exception:
            pass
