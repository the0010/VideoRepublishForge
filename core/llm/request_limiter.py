"""Fair, cancellable admission for physical requests in one translation run."""

from collections import deque
from contextlib import contextmanager
import threading

from .types import TranslationStoppedError


class RequestLimiter:
    def __init__(self, limit: int):
        if limit < 1:
            raise ValueError("request limit must be positive")
        self.limit = limit
        self._condition = threading.Condition()
        self._waiting = deque()
        self._active = 0
        self._stopped = False

    def stop(self):
        with self._condition:
            self._stopped = True
            self._condition.notify_all()

    def for_owner(self, owner):
        return _OwnedRequestLimiter(self, owner)

    def can_prioritize(self, owner):
        with self._condition:
            return not self._stopped and any(t[0] == owner for t in self._waiting)

    def prioritize(self, owner):
        with self._condition:
            if self._stopped:
                return False
            for ticket in self._waiting:
                if ticket[0] == owner:
                    self._waiting.remove(ticket)
                    self._waiting.appendleft(ticket)
                    self._condition.notify_all()
                    return True
            return False

    @contextmanager
    def slot(self, stop_checker=None, *, owner=None):
        ticket = (owner, object())
        with self._condition:
            self._waiting.append(ticket)
            try:
                while True:
                    if self._stopped or (stop_checker and stop_checker()):
                        raise TranslationStoppedError("请求已被终止")
                    if self._waiting[0] is ticket and self._active < self.limit:
                        self._waiting.popleft()
                        self._active += 1
                        self._condition.notify_all()
                        break
                    self._condition.wait(timeout=0.1)
            except BaseException:
                self._waiting.remove(ticket)
                self._condition.notify_all()
                raise
        try:
            yield
        finally:
            with self._condition:
                self._active -= 1
                self._condition.notify_all()


class _OwnedRequestLimiter:
    """Attach a file identity without changing the client's request API."""

    def __init__(self, limiter, owner):
        self._limiter = limiter
        self._owner = owner

    def slot(self, stop_checker=None):
        return self._limiter.slot(stop_checker, owner=self._owner)
