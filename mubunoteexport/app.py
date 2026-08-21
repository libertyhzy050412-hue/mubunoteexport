"""桌面程序启动入口。"""

from __future__ import annotations

import tkinter as tk
import logging
from pathlib import Path
from tkinter import ttk

from .ui.main_window import ExporterApp


def _configure_logging() -> None:
    logger = logging.getLogger("mubu_exporter")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    if logger.handlers:
        return
    log_dir = Path(__file__).resolve().parents[1] / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    handler = logging.FileHandler(log_dir / "mubu_exporter.log", encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    logger.addHandler(handler)


_configure_logging()


def main() -> None:
    root = tk.Tk()
    try:
        ttk.Style(root).theme_use("clam")
    except tk.TclError:
        pass
    ExporterApp(root)
    root.mainloop()


__all__ = ["ExporterApp", "main"]


if __name__ == "__main__":
    main()
