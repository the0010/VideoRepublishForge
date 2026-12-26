"""Dependency-free transfer speed and ETA estimation helpers."""

from __future__ import annotations

import math
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass


_DEFAULT_WINDOW_SECONDS = 4.0
_DEFAULT_STALL_SECONDS = 3.0
_DEFAULT_MIN_SPEED_BPS = 1.0
_DEFAULT_MAX_ETA_SECONDS = 7 * 24 * 60 * 60


@dataclass(frozen=True, slots=True)
class TransferEstimate:
    """Immutable estimate produced from progress samples for one operation."""

    operation_id: str
    bytes_done: int
    bytes_total: int | None
    speed_bps: float
    eta_seconds: float | None

    @property
    def progress_percent(self) -> float | None:
        if self.bytes_total is None or self.bytes_total <= 0:
            return None
        return max(0.0, min(100.0, self.bytes_done * 100.0 / self.bytes_total))

    @property
    def speed_bytes_per_second(self) -> float:
        """Descriptive alias for callers that do not use the short field name."""

        return self.speed_bps


class TransferProgressEstimator:
    """Estimate transfer speed over a short monotonic-time sliding window.

    The estimator owns state for at most one operation.  A new operation ID, a
    byte counter that moves backwards, or an explicit reset starts a fresh sample
    series.  Callers should only feed actual transfer phases; the presenter resets
    this estimator as soon as an operation leaves ``DOWNLOADING``.
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        window_seconds: float = _DEFAULT_WINDOW_SECONDS,
        stall_seconds: float = _DEFAULT_STALL_SECONDS,
        min_speed_bps: float = _DEFAULT_MIN_SPEED_BPS,
        max_eta_seconds: float = _DEFAULT_MAX_ETA_SECONDS,
    ) -> None:
        if not callable(clock):
            raise TypeError("clock must be callable")
        if not math.isfinite(window_seconds) or not 2.0 <= window_seconds <= 5.0:
            raise ValueError("window_seconds must be between 2 and 5 seconds")
        if not math.isfinite(stall_seconds) or stall_seconds <= 0:
            raise ValueError("stall_seconds must be positive")
        if not math.isfinite(min_speed_bps) or min_speed_bps <= 0:
            raise ValueError("min_speed_bps must be positive")
        if not math.isfinite(max_eta_seconds) or max_eta_seconds <= 0:
            raise ValueError("max_eta_seconds must be positive")

        self._clock = clock
        self._window_seconds = float(window_seconds)
        self._stall_seconds = float(stall_seconds)
        self._min_speed_bps = float(min_speed_bps)
        self._max_eta_seconds = float(max_eta_seconds)
        self._operation_id: str | None = None
        self._samples: deque[tuple[float, int]] = deque()
        self._last_progress_at: float | None = None
        self._estimate: TransferEstimate | None = None

    @property
    def operation_id(self) -> str | None:
        return self._operation_id

    @property
    def estimate(self) -> TransferEstimate | None:
        return self._estimate

    def reset(self) -> None:
        """Forget the current operation and all transfer samples."""

        self._operation_id = None
        self._samples.clear()
        self._last_progress_at = None
        self._estimate = None

    def update(
        self,
        operation_id: str,
        bytes_done: int,
        bytes_total: int | None = None,
    ) -> TransferEstimate:
        """Record one sample and return the current immutable estimate."""

        _validate_progress(operation_id, bytes_done, bytes_total)
        now = float(self._clock())
        if not math.isfinite(now):
            raise ValueError("clock must return a finite monotonic value")

        operation_changed = operation_id != self._operation_id
        bytes_moved_backwards = bool(
            self._samples and bytes_done < self._samples[-1][1]
        )
        clock_moved_backwards = bool(self._samples and now < self._samples[-1][0])
        if operation_changed or bytes_moved_backwards or clock_moved_backwards:
            self._start_operation(operation_id)

        previous_bytes = self._samples[-1][1] if self._samples else None
        if previous_bytes is None or bytes_done > previous_bytes:
            self._last_progress_at = now

        if self._samples and now == self._samples[-1][0]:
            self._samples[-1] = (now, bytes_done)
        else:
            self._samples.append((now, bytes_done))
        self._discard_old_samples(now)

        speed_bps = self._calculate_speed(now)
        eta_seconds = self._calculate_eta(bytes_done, bytes_total, speed_bps)
        self._estimate = TransferEstimate(
            operation_id=operation_id,
            bytes_done=bytes_done,
            bytes_total=bytes_total,
            speed_bps=speed_bps,
            eta_seconds=eta_seconds,
        )
        return self._estimate

    def sample(
        self,
        operation_id: str,
        bytes_done: int,
        bytes_total: int | None = None,
    ) -> TransferEstimate:
        """Alias for :meth:`update`, useful at progress callback sites."""

        return self.update(operation_id, bytes_done, bytes_total)

    def _start_operation(self, operation_id: str) -> None:
        self._operation_id = operation_id
        self._samples.clear()
        self._last_progress_at = None
        self._estimate = None

    def _discard_old_samples(self, now: float) -> None:
        cutoff = now - self._window_seconds
        # Keep one sample at or just before the cutoff so the whole configured
        # interval contributes instead of making the estimate jump at the edge.
        while len(self._samples) > 1 and self._samples[1][0] <= cutoff:
            self._samples.popleft()

    def _calculate_speed(self, now: float) -> float:
        if len(self._samples) < 2:
            return 0.0
        if (
            self._last_progress_at is None
            or now - self._last_progress_at >= self._stall_seconds
        ):
            return 0.0

        first_time, first_bytes = self._samples[0]
        last_time, last_bytes = self._samples[-1]
        elapsed = last_time - first_time
        transferred = last_bytes - first_bytes
        if elapsed <= 0 or transferred <= 0:
            return 0.0
        speed = transferred / elapsed
        if not math.isfinite(speed) or speed < self._min_speed_bps:
            return 0.0
        return speed

    def _calculate_eta(
        self,
        bytes_done: int,
        bytes_total: int | None,
        speed_bps: float,
    ) -> float | None:
        if bytes_total is None or speed_bps < self._min_speed_bps:
            return None
        remaining = bytes_total - bytes_done
        if remaining <= 0:
            return None
        eta = remaining / speed_bps
        if not math.isfinite(eta) or eta < 0:
            return None
        return min(eta, self._max_eta_seconds)


def _validate_progress(
    operation_id: str,
    bytes_done: int,
    bytes_total: int | None,
) -> None:
    if not isinstance(operation_id, str) or not operation_id:
        raise ValueError("operation_id must not be empty")
    if type(bytes_done) is not int or bytes_done < 0:
        raise ValueError("bytes_done must be a non-negative integer")
    if bytes_total is not None and (
        type(bytes_total) is not int or bytes_total < 0
    ):
        raise ValueError("bytes_total must be a non-negative integer")
    if bytes_total is not None and bytes_done > bytes_total:
        raise ValueError("bytes_done must not exceed bytes_total")


def _finite_number(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def format_bytes(value: int | float | None) -> str:
    """Format a byte quantity with binary units and no invalid numeric output."""

    number = _finite_number(value)
    size = max(0.0, number or 0.0)
    units = ("B", "KiB", "MiB", "GiB", "TiB")
    for unit in units:
        if size < 1024.0 or unit == units[-1]:
            if unit == "B":
                return f"{int(size)} B"
            precision = 0 if size >= 100 else 1
            return f"{size:.{precision}f} {unit}"
        size /= 1024.0
    return "0 B"


def format_speed(value: int | float | None) -> str:
    """Format bytes per second, using ``-`` when no finite estimate exists."""

    number = _finite_number(value)
    if number is None:
        return "-"
    return f"{format_bytes(max(0.0, number))}/s"


def format_eta(
    value: int | float | None,
    *,
    long_threshold_seconds: float = _DEFAULT_MAX_ETA_SECONDS,
) -> str:
    """Format an ETA in Chinese while bounding extreme or invalid values."""

    try:
        raw = float(value) if value is not None and not isinstance(value, bool) else None
    except (TypeError, ValueError, OverflowError):
        raw = None
    if raw is None or math.isnan(raw):
        return "-"
    if math.isinf(raw) or raw >= long_threshold_seconds:
        return "较长时间"

    seconds = max(0, int(round(raw)))
    if seconds < 60:
        return f"{seconds} 秒"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes} 分钟" if seconds == 0 else f"{minutes} 分钟 {seconds} 秒"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} 小时" if minutes == 0 else f"{hours} 小时 {minutes} 分钟"
    days, hours = divmod(hours, 24)
    return f"{days} 天" if hours == 0 else f"{days} 天 {hours} 小时"
