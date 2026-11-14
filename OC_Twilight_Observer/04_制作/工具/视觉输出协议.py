"""不可覆盖的版本化输出路径预留。"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class OutputReservationError(RuntimeError):
    """输出路径已经存在或已被另一个进程预留。"""


@dataclass
class OutputReservation:
    path: Path
    marker: Path
    _fd: int | None

    def release(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None
        try:
            self.marker.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass


def reserve_output_path(path: Path, *, owner: str | None = None) -> OutputReservation:
    """以 O_EXCL 原子创建隐藏预留标记，防止同一路径并发写入。"""

    path = Path(path).expanduser().resolve()
    if path.exists():
        raise OutputReservationError(f"正式输出已存在，拒绝覆盖：{path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    marker = path.with_name(f".{path.name}.reserve")
    if marker.exists():
        raise OutputReservationError(f"输出路径已经被预留，拒绝并发写入：{path}")
    payload: dict[str, Any] = {
        "path": str(path),
        "pid": os.getpid(),
        "owner": owner or "unknown",
    }
    try:
        fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.write(fd, (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        os.fsync(fd)
    except FileExistsError as exc:
        raise OutputReservationError(f"输出路径已经被预留，拒绝并发写入：{path}") from exc
    except OSError as exc:
        raise OutputReservationError(f"无法预留输出路径：{path}") from exc
    return OutputReservation(path=path, marker=marker, _fd=fd)
