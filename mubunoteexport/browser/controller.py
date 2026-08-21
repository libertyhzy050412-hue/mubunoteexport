"""Playwright 生命周期和 Manifest 批量工作流控制器。"""

from __future__ import annotations

import logging
import queue
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover - 仅在未安装 Playwright 时触发
    sync_playwright = None  # type: ignore[assignment]

from ..common import (
    LoginRequiredError,
    MubuExporterError,
    PageBlockedError,
    StopRequested,
    clean_visible_text,
    is_app_route,
    is_document_route,
    safe_component,
    safe_source_url,
)
from ..models import ExportReport, write_export_report, write_manifest
from ..export.filesystem import make_run_directory
from ..export.markdown import MarkdownExporter
from ..export.runner import ExportRunner
from .library_scanner import LibraryScanner
from .note_reader import MubuDomReader

MUBU_HOME_URL = "https://mubu.com/"
LOGGER = logging.getLogger("mubu_exporter")


def _compat_symbol(name: str, fallback: Any) -> Any:
    """兼容根入口旧测试/调用方对核心依赖的 patch。"""

    facade = sys.modules.get("mubu_exporter")
    if facade is not None:
        return getattr(facade, name, fallback)
    return fallback


class BrowserController:
    """所有 Playwright 对象只在本线程使用，避免 Tkinter 线程安全问题。"""

    def __init__(self, emit: Callable[[str, Dict[str, Any]], None]):
        self.emit = emit
        self.commands: "queue.Queue[Tuple[str, Any]]" = queue.Queue()
        self.stop_event = threading.Event()
        self.closing = threading.Event()
        self.thread = threading.Thread(target=self._run, name="mubu-playwright", daemon=True)
        self.page: Any = None
        self.context: Any = None
        self.browser: Any = None
        self._playwright = None

    def start(self) -> None:
        self.thread.start()

    def submit(self, command: str, payload: Any = None) -> None:
        self.commands.put((command, payload))

    def stop(self) -> None:
        self.stop_event.set()
        self.commands.put(("stop", None))

    def close(self) -> None:
        self.closing.set()
        self.stop_event.set()
        self.commands.put(("close", None))

    def _emit(self, event: str, **payload: Any) -> None:
        try:
            self.emit(event, payload)
        except Exception:
            pass

    def _log(self, level: str, message: str) -> None:
        message = clean_visible_text(message).replace("\n", " ")
        if level == "error":
            LOGGER.error(message)
        else:
            LOGGER.info(message)
        self._emit("log", level=level, message=message)

    def _launch(self) -> None:
        if sync_playwright is None:
            raise MubuExporterError("未安装 Playwright，请先运行 start.bat 或 pip install -r requirements.txt")
        self._playwright = sync_playwright().start()
        self.browser = self._playwright.chromium.launch(headless=False)
        # 使用临时内存上下文；程序关闭后不保存登录信息。
        self.context = self.browser.new_context()
        self.page = self.context.new_page()
        self.page.goto(MUBU_HOME_URL, wait_until="domcontentloaded", timeout=30000)
        self.page.wait_for_timeout(1000)
        self._emit("browser", state="ready", message="幕布页面已打开，请在浏览器窗口手动登录")
        self._log("info", "浏览器已打开；等待用户手动登录")

    def _dispose_browser(self) -> None:
        for obj in (self.context, self.browser):
            try:
                if obj:
                    obj.close()
            except Exception:
                pass
        try:
            if self._playwright:
                self._playwright.stop()
        except Exception:
            pass
        self.page = None
        self.context = None
        self.browser = None
        self._playwright = None

    def _restart(self) -> None:
        self._dispose_browser()
        self.stop_event.clear()
        self._launch()

    def _live_pages(self) -> List[Any]:
        if not self.context:
            return [self.page] if self.page else []
        pages: List[Any] = []
        try:
            for page in self.context.pages:
                try:
                    if not page.is_closed():
                        pages.append(page)
                except Exception:
                    continue
        except Exception:
            pass
        return pages or ([self.page] if self.page else [])

    @staticmethod
    def _has_visible_my_documents(page: Any) -> bool:
        try:
            locator = page.get_by_text("我的文档", exact=True)
            for index in range(min(locator.count(), 20)):
                if locator.nth(index).is_visible():
                    return True
        except Exception:
            return False
        return False

    def _select_logged_in_page(self) -> Optional[Any]:
        """选择登录后的 app 标签页；登录页通常仍停留在 /home。"""

        pages = self._live_pages()
        # 首先按官方应用路由选择，避免把登录后的 /home 标签页当作工作页。
        ranked = sorted(
            enumerate(pages),
            key=lambda item: (
                0 if is_app_route(item[1].url) else 1,
                0 if self._has_visible_my_documents(item[1]) else 1,
                -item[0],
            ),
        )
        for _, page in ranked:
            try:
                reader = _compat_symbol("MubuDomReader", MubuDomReader)(page, self.stop_event)
                if reader.is_authenticated():
                    self.page = page
                    return page
            except PageBlockedError:
                continue
            except Exception:
                continue
        return None

    def _select_note_page(self) -> Optional[Any]:
        """单篇测试优先选新开的文档标签页，其次选 app 中当前编辑器。"""

        pages = self._live_pages()
        for page in reversed(pages):
            try:
                if is_document_route(page.url):
                    self.page = page
                    return page
            except Exception:
                continue
        for page in reversed(pages):
            try:
                if _compat_symbol("MubuDomReader", MubuDomReader)(page, self.stop_event).has_editor_content():
                    self.page = page
                    return page
            except Exception:
                continue
        # 没有可判断的文档路由时，保留当前页面，后续正文读取会给出明确错误。
        return self.page

    def _check_login(self) -> None:
        page = self._select_logged_in_page()
        if not page:
            if not self.page:
                raise MubuExporterError("浏览器尚未就绪")
            self._emit("login", ok=False, message="尚未检测到登录后的 app 页面，请完成登录后重试")
            self._log("error", "未找到登录后的 app 标签页")
            return
        if not self.page:
            raise MubuExporterError("浏览器尚未就绪")
        reader = _compat_symbol("MubuDomReader", MubuDomReader)(page, self.stop_event)
        if reader.is_authenticated():
            self._emit("login", ok=True, message="已检测到登录后的 app 页面，可以开始导出")
            self._log("info", f"登录状态检查通过，使用标签页：{safe_source_url(page.url)}")
        else:
            self._emit("login", ok=False, message="尚未检测到登录后的“我的文档”，请手动登录")
            self._log("error", "登录状态检查未通过")

    def _run_single(self, base: Path) -> None:
        page = self._select_note_page()
        if not page:
            raise MubuExporterError("浏览器尚未就绪")
        self.stop_event.clear()
        reader = _compat_symbol("MubuDomReader", MubuDomReader)(page, self.stop_event)
        if not reader.is_authenticated():
            raise LoginRequiredError("请先登录，并在幕布中打开一篇笔记")
        output_dir = make_run_directory(base)
        self._emit("output", path=str(output_dir))
        reader.ensure_not_blocked()
        reader.wait_for_editor()
        note = reader.read_current_note()
        exporter = MarkdownExporter(output_dir)
        path = exporter.write_note(note, tuple())
        self._emit("progress", current=1, total=1, success=1, failure=0, message="单篇导出完成")
        self._log("info", f"单篇导出成功：{safe_component(note.title)} -> {path.name}")

    def _run_batch(self, base: Path) -> None:
        page = self._select_logged_in_page()
        if not page:
            raise MubuExporterError("浏览器尚未就绪")
        self.stop_event.clear()
        reader = _compat_symbol("MubuDomReader", MubuDomReader)(page, self.stop_event)
        if not reader.is_authenticated():
            raise LoginRequiredError("请先在打开的幕布窗口手动登录")
        output_dir = make_run_directory(base)
        self._emit("output", path=str(output_dir))
        self._emit("progress", current=0, total=0, success=0, failure=0, message="正在扫描“我的文档”…")
        root_url = str(page.url)
        scanner = _compat_symbol("LibraryScanner", LibraryScanner)(
            page,
            self.stop_event,
            root_url=root_url,
            log=lambda level, message: self._log(level, message),
            progress=lambda message: self._emit(
                "progress",
                current=0,
                total=0,
                success=0,
                failure=0,
                message=message,
            ),
        )
        try:
            manifest = scanner.scan(root_url)
        except StopRequested:
            manifest = scanner.partial_manifest
            write_manifest(manifest, output_dir / "manifest.json")
            now = datetime.now().astimezone().isoformat(timespec="seconds")
            write_export_report(
                ExportReport(
                    started_at=now,
                    finished_at=now,
                    scan_folders=manifest.folder_count,
                    scan_documents=manifest.document_count,
                    scan_unknown=manifest.unknown_count,
                    processed=0,
                    success=0,
                    failure=0,
                    retried=0,
                    stopped=True,
                ),
                output_dir / "export_report.json",
            )
            self._log("info", "扫描阶段已停止；已写入当前 Manifest 和停止报告")
            raise
        write_manifest(manifest, output_dir / "manifest.json")
        self._log(
            "info",
            f"扫描完成：文件夹 {manifest.folder_count}，笔记 {manifest.document_count}，未知入口 {manifest.unknown_count}",
        )
        self._emit(
            "progress",
            current=0,
            total=manifest.document_count,
            success=0,
            failure=0,
            message=(
                f"扫描完成：文件夹 {manifest.folder_count}，"
                f"笔记 {manifest.document_count}，未知入口 {manifest.unknown_count}"
            ),
        )
        runner = _compat_symbol("ExportRunner", ExportRunner)(
            page,
            self.context,
            self.stop_event,
            MarkdownExporter(output_dir),
            lambda current, total, success, failure, message: self._emit(
                "progress",
                current=current,
                total=total,
                success=success,
                failure=failure,
                message=message,
            ),
            lambda level, message: self._log(level, message),
            root_url=root_url,
        )
        report = runner.run(manifest, output_dir / "export_report.json")
        self._log(
            "info",
            f"批量导出完成，共处理 {report.processed} 篇，成功 {report.success} 篇，失败 {report.failure} 篇，重试 {report.retried} 篇",
        )
        self._emit(
            "progress",
            current=report.processed,
            total=report.scan_documents,
            success=report.success,
            failure=report.failure,
            message="批量导出已停止" if report.stopped else "批量导出完成",
        )
        if report.stopped:
            self._emit("done", stopped=True, message="任务已停止；报告和已导出文件已保留")

    def _run(self) -> None:
        try:
            self._launch()
        except Exception as exc:
            LOGGER.exception("浏览器启动失败")
            self._emit("browser", state="error", message=f"浏览器启动失败：{type(exc).__name__}")
            self._log("error", f"浏览器启动失败：{type(exc).__name__}")

        while not self.closing.is_set():
            try:
                command, payload = self.commands.get(timeout=0.25)
            except queue.Empty:
                continue
            if command == "close":
                break
            if command == "stop":
                self._emit("state", busy=False, message="已请求停止；已导出的文件保留不动")
                continue
            if command == "restart":
                try:
                    self._restart()
                except Exception as exc:
                    LOGGER.exception("浏览器重启失败")
                    self._log("error", f"浏览器重启失败：{type(exc).__name__}")
                continue
            if command == "check_login":
                try:
                    self._check_login()
                except Exception as exc:
                    self._log("error", f"检查登录失败：{type(exc).__name__}")
                continue

            if command not in {"single", "batch"}:
                continue
            self.stop_event.clear()
            self._emit("state", busy=True, message="任务运行中")
            try:
                if command == "single":
                    self._run_single(Path(payload))
                else:
                    self._run_batch(Path(payload))
            except StopRequested as exc:
                self._log("info", str(exc) + "；已导出的文件保留不动")
                self._emit("done", stopped=True, message="任务已停止")
            except Exception as exc:
                LOGGER.exception("任务失败")
                self._log("error", f"任务失败：{type(exc).__name__}")
                self._emit("done", stopped=False, message=f"任务结束：{type(exc).__name__}")
            finally:
                self._emit("state", busy=False, message="就绪")

        self._dispose_browser()


__all__ = ["BrowserController"]
