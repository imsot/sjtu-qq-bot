"""One OS-held file lock per installation. Released automatically on process exit."""
import os
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def instance_lock(folder):
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "bot.lock").open("a+b") as stream:
        try:
            if os.name == "nt":
                import msvcrt
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise SystemExit("实例锁不可用，已停止重复启动。") from exc
        yield
