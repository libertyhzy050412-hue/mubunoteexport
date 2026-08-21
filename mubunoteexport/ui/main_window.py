"""Tkinter 主窗口。"""

from __future__ import annotations

import queue
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText
from typing import Any, Dict, Optional, Tuple

from ..browser.controller import BrowserController

APP_DIR = Path(__file__).resolve().parents[2]
DEFAULT_EXPORT_BASE = APP_DIR / "exports"

class ExporterApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("幕布笔记本地导出（MVP）")
        self.root.geometry("860x650")
        self.root.minsize(760, 560)
        self.events: "queue.Queue[Tuple[str, Dict[str, Any]]]" = queue.Queue()
        self.browser_ready = False
        self.busy = False
        self.success = 0
        self.failure = 0
        self.total = 0
        self.current = 0
        self.base_dir = tk.StringVar(value=str(DEFAULT_EXPORT_BASE))
        self.output_preview = tk.StringVar()
        self.browser_status = tk.StringVar(value="正在打开幕布…")
        self.progress_status = tk.StringVar(value="等待浏览器启动")
        self.counter_status = tk.StringVar(value="成功 0  |  失败 0")

        self._build_ui()
        self._update_output_preview()
        self.controller = BrowserController(self._enqueue_event)
        self.controller.start()
        self.root.after(100, self._poll_events)
        self.root.protocol("WM_DELETE_WINDOW", self._close)

    def _build_ui(self) -> None:
        outer = ttk.Frame(self.root, padding=16)
        outer.pack(fill="both", expand=True)

        title = ttk.Label(outer, text="幕布笔记本地导出", font=("Segoe UI", 18, "bold"))
        title.pack(anchor="w")
        ttk.Label(
            outer,
            text="MVP：只读取你手动登录后的页面，不读取密码、Cookie、Token 或浏览器存储。",
            foreground="#555555",
        ).pack(anchor="w", pady=(4, 12))

        export_frame = ttk.LabelFrame(outer, text="导出目录", padding=10)
        export_frame.pack(fill="x", pady=(0, 10))
        row = ttk.Frame(export_frame)
        row.pack(fill="x")
        ttk.Entry(row, textvariable=self.base_dir).pack(side="left", fill="x", expand=True)
        ttk.Button(row, text="选择目录…", command=self._choose_directory).pack(side="left", padx=(8, 0))
        ttk.Label(export_frame, textvariable=self.output_preview, foreground="#555555").pack(anchor="w", pady=(6, 0))

        browser_frame = ttk.LabelFrame(outer, text="浏览器与登录", padding=10)
        browser_frame.pack(fill="x", pady=(0, 10))
        ttk.Label(browser_frame, textvariable=self.browser_status).pack(side="left", fill="x", expand=True)
        self.open_button = ttk.Button(browser_frame, text="重新打开幕布", command=self._restart_browser)
        self.open_button.pack(side="right")
        self.login_button = ttk.Button(browser_frame, text="检查登录状态", command=self._check_login)
        self.login_button.pack(side="right", padx=(0, 8))

        action_frame = ttk.Frame(outer)
        action_frame.pack(fill="x", pady=(0, 10))
        self.single_button = ttk.Button(action_frame, text="导出当前笔记（单篇测试）", command=self._start_single)
        self.single_button.pack(side="left")
        self.batch_button = ttk.Button(action_frame, text="开始批量导出", command=self._start_batch)
        self.batch_button.pack(side="left", padx=(8, 0))
        self.stop_button = ttk.Button(action_frame, text="停止当前任务", command=self._stop_task, state="disabled")
        self.stop_button.pack(side="right")

        status_frame = ttk.LabelFrame(outer, text="进度", padding=10)
        status_frame.pack(fill="x", pady=(0, 10))
        ttk.Label(status_frame, textvariable=self.progress_status).pack(anchor="w")
        self.progress = ttk.Progressbar(status_frame, mode="determinate", maximum=1, value=0)
        self.progress.pack(fill="x", pady=(7, 6))
        ttk.Label(status_frame, textvariable=self.counter_status).pack(anchor="w")

        log_frame = ttk.LabelFrame(outer, text="错误与运行日志", padding=8)
        log_frame.pack(fill="both", expand=True)
        self.log_text = ScrolledText(log_frame, height=12, state="disabled", wrap="word")
        self.log_text.pack(fill="both", expand=True)

        ttk.Label(
            outer,
            text="提示：先在幕布窗口登录并打开一篇笔记测试；批量导出前请确认导出目录。遇到验证码或限制会跳过并记录。",
            foreground="#555555",
        ).pack(anchor="w", pady=(8, 0))

    def _enqueue_event(self, event: str, payload: Dict[str, Any]) -> None:
        self.events.put((event, payload))

    def _append_log(self, level: str, message: str) -> None:
        timestamp = datetime.now().strftime("%H:%M:%S")
        prefix = "错误" if level == "error" else "信息"
        self.log_text.configure(state="normal")
        self.log_text.insert("end", f"[{timestamp}] {prefix}：{message}\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _poll_events(self) -> None:
        try:
            while True:
                event, payload = self.events.get_nowait()
                if event == "log":
                    self._append_log(str(payload.get("level", "info")), str(payload.get("message", "")))
                elif event == "browser":
                    state = payload.get("state")
                    self.browser_ready = state == "ready"
                    self.browser_status.set(str(payload.get("message", "")))
                    if state == "error":
                        self._append_log("error", str(payload.get("message", "")))
                    self._refresh_buttons()
                elif event == "login":
                    self.progress_status.set(str(payload.get("message", "")))
                elif event == "output":
                    self.output_preview.set(f"本次实际输出目录：{payload.get('path', '')}")
                elif event == "progress":
                    self.current = int(payload.get("current", 0) or 0)
                    self.total = int(payload.get("total", 0) or 0)
                    self.success = int(payload.get("success", self.success) or 0)
                    self.failure = int(payload.get("failure", self.failure) or 0)
                    if self.total:
                        self.progress.configure(mode="determinate", maximum=self.total, value=self.current)
                    else:
                        self.progress.configure(mode="indeterminate")
                        self.progress.start(10)
                    self.progress_status.set(str(payload.get("message", "")))
                    self.counter_status.set(f"成功 {self.success}  |  失败 {self.failure}")
                elif event == "state":
                    self.busy = bool(payload.get("busy", False))
                    self.progress_status.set(str(payload.get("message", "")))
                    if not self.busy:
                        try:
                            self.progress.stop()
                        except Exception:
                            pass
                    self._refresh_buttons()
                elif event == "done":
                    self.progress_status.set(str(payload.get("message", "任务结束")))
                    try:
                        self.progress.stop()
                    except Exception:
                        pass
        except queue.Empty:
            pass
        self.root.after(100, self._poll_events)

    def _refresh_buttons(self) -> None:
        browser_state = "normal" if self.browser_ready and not self.busy else "disabled"
        self.single_button.configure(state=browser_state)
        self.batch_button.configure(state=browser_state)
        self.login_button.configure(state="normal" if self.browser_ready and not self.busy else "disabled")
        self.open_button.configure(state="disabled" if self.busy else "normal")
        self.stop_button.configure(state="normal" if self.busy else "disabled")

    def _update_output_preview(self) -> None:
        base = Path(self.base_dir.get()).expanduser()
        stamp = datetime.now().astimezone().strftime("%Y%m%d_%H%M%S")
        self.output_preview.set(f"默认会新建：{base / f'mubu_export_{stamp}'}")

    def _choose_directory(self) -> None:
        selected = filedialog.askdirectory(title="选择导出目录")
        if selected:
            self.base_dir.set(selected)
            self._update_output_preview()

    def _valid_base_dir(self) -> Optional[Path]:
        try:
            base = Path(self.base_dir.get()).expanduser()
            if not str(base).strip():
                raise ValueError
            return base
        except Exception:
            messagebox.showerror("目录无效", "请选择有效的本地导出目录。")
            return None

    def _check_login(self) -> None:
        if self.browser_ready and not self.busy:
            self.controller.submit("check_login")

    def _restart_browser(self) -> None:
        if not self.busy:
            self.browser_status.set("正在重新打开幕布…")
            self.browser_ready = False
            self._refresh_buttons()
            self.controller.submit("restart")

    def _start_single(self) -> None:
        base = self._valid_base_dir()
        if base is None or not self.browser_ready or self.busy:
            return
        self.success = self.failure = self.current = self.total = 0
        self.counter_status.set("成功 0  |  失败 0")
        self.controller.submit("single", str(base))

    def _start_batch(self) -> None:
        base = self._valid_base_dir()
        if base is None or not self.browser_ready or self.busy:
            return
        confirmed = messagebox.askyesno(
            "确认批量导出",
            "将扫描“我的文档”下的文件夹和笔记，并读取笔记正文保存到本地。\n\n确定开始吗？",
        )
        if not confirmed:
            return
        self.success = self.failure = self.current = self.total = 0
        self.counter_status.set("成功 0  |  失败 0")
        self.controller.submit("batch", str(base))

    def _stop_task(self) -> None:
        if self.busy:
            self.progress_status.set("正在请求停止；请等待当前页面操作结束…")
            self.controller.stop()

    def _close(self) -> None:
        if self.busy:
            if not messagebox.askyesno("退出", "任务仍在运行，确定停止并退出吗？已导出的文件会保留。"):
                return
            self.controller.stop()
        self.controller.close()
        self.root.destroy()


__all__ = ["ExporterApp"]
