"""Process-lifetime coordinator lock released by the OS on shutdown or crash."""

import os
from pathlib import Path
import threading


_registry_guard = threading.Lock()
_held_paths: set[str] = set()


class CoordinatorLock:
    def __init__(self, path: str | Path):
        self.path = Path(path).resolve()
        self._file = None
        self._key = os.path.normcase(str(self.path))

    def acquire(self) -> None:
        if self._file is not None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        stream = self.path.open("a+b")
        with _registry_guard:
            if self._key in _held_paths:
                stream.close()
                raise RuntimeError("Another coordinator is already running for this data directory")
            try:
                stream.seek(0, os.SEEK_END)
                if stream.tell() == 0:
                    stream.write(b"\0")
                    stream.flush()
                stream.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except (OSError, BlockingIOError) as exc:
                stream.close()
                raise RuntimeError("Another coordinator process holds the data directory lock") from exc
            _held_paths.add(self._key)
            self._file = stream

    def release(self) -> None:
        stream, self._file = self._file, None
        if stream is None:
            return
        with _registry_guard:
            try:
                stream.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
            finally:
                _held_paths.discard(self._key)
                stream.close()
