"""Cooperative cancellation for a single model workflow."""
from contextvars import ContextVar
from socket import SHUT_RDWR, socket
from threading import Event, Lock


class ModelAborted(RuntimeError):
    """The user stopped local processing of a model request."""


class ModelCancellation:
    def __init__(self) -> None:
        self._aborted = Event()
        self._lock = Lock()
        self._socket: socket | None = None

    def abort(self) -> None:
        with self._lock:
            self._aborted.set()
            if self._socket is not None:
                try:
                    self._socket.shutdown(SHUT_RDWR)
                except OSError:
                    pass

    def watch_socket(self, connection: socket | None) -> None:
        with self._lock:
            self.check()
            self._socket = connection

    def check(self) -> None:
        if self._aborted.is_set():
            raise ModelAborted("Model work stopped.")

    def wait(self, seconds: float) -> None:
        self._aborted.wait(seconds)
        self.check()


model_cancellation: ContextVar[ModelCancellation | None] = ContextVar("model_cancellation", default=None)


def check_model_cancellation() -> None:
    cancellation = model_cancellation.get()
    if cancellation is not None:
        cancellation.check()
