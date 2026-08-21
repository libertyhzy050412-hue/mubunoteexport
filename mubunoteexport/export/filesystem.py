"""导出运行目录创建工具。"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

def make_run_directory(base: Path) -> Path:
    """为每次运行创建新的时间戳目录，避免覆盖旧导出。"""

    base = base.expanduser().resolve()
    base.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().astimezone().strftime("%Y%m%d_%H%M%S")
    candidate = base / f"mubu_export_{stamp}"
    index = 2
    while candidate.exists():
        candidate = base / f"mubu_export_{stamp}_{index}"
        index += 1
    candidate.mkdir(parents=True, exist_ok=False)
    return candidate



__all__ = ["make_run_directory"]
