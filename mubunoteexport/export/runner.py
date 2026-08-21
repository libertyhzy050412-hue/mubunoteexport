"""按 Manifest 逐篇导出正文并生成报告。"""

from __future__ import annotations

import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, List, Optional

from ..common import (
    EntryNotFoundError,
    ListContainerNotFoundError,
    MubuExporterError,
    NoteExtractionError,
    PageBlockedError,
    StopRequested,
    safe_component,
)
from ..models import (
    ExportFailure,
    ExportManifest,
    ExportReport,
    ManifestDocument,
    validate_manifest,
    write_export_report,
)
from ..browser.folder_navigator import FolderNavigator
from ..browser.note_reader import MubuDomReader
from ..browser.runtime import PlaywrightError, PlaywrightTimeoutError
from .markdown import MarkdownExporter

class ExportRunner:
    """按扫描阶段生成的 Manifest 逐篇读取正文并写入本地。"""

    def __init__(
        self,
        page: Any,
        context: Any,
        stop_event: threading.Event,
        exporter: MarkdownExporter,
        progress: Optional[Callable[[int, int, int, int, str], None]] = None,
        log: Optional[Callable[[str, str], None]] = None,
        navigator: Optional[FolderNavigator] = None,
        root_url: Optional[str] = None,
    ):
        self.page = page
        self.context = context or getattr(page, "context", None)
        self.stop_event = stop_event
        self.exporter = exporter
        self.progress = progress or (lambda _processed, _total, _success, _failure, _message: None)
        self.log = log or (lambda _level, _message: None)
        self.root_url = root_url
        self.navigator = navigator or FolderNavigator(
            page,
            stop_event,
            root_url=root_url,
            log=self.log,
        )
        self.note_page: Any = None

    def _check_stop(self) -> None:
        if self.stop_event.is_set():
            raise StopRequested("用户请求停止")

    def _get_note_page(self) -> Any:
        if self.note_page is not None:
            try:
                if not self.note_page.is_closed():
                    return self.note_page
            except Exception:
                pass
        if self.context is None:
            raise MubuExporterError("无法创建单篇导出标签页")
        self.note_page = self.context.new_page()
        return self.note_page

    def _close_note_page(self) -> None:
        try:
            if self.note_page is not None and not self.note_page.is_closed():
                self.note_page.close()
        except Exception:
            pass
        self.note_page = None

    def _navigate_note_page(self, page: Any, href: str) -> None:
        self._check_stop()
        try:
            page.goto(href, wait_until="domcontentloaded", timeout=30000)
        except PlaywrightTimeoutError as exc:
            raise MubuExporterError("笔记页面加载超时") from exc
        except PlaywrightError as exc:
            raise MubuExporterError("笔记页面导航失败") from exc

    def _read_and_write_note(
        self,
        page: Any,
        document: ManifestDocument,
    ) -> Path:
        self._check_stop()
        reader = MubuDomReader(page, self.stop_event)
        reader.ensure_not_blocked()
        reader.wait_for_editor()
        note = reader.read_current_note(title_hint=document.title)
        return self.exporter.write_note(
            note,
            document.folder_parts,
            folder_locators=document.folder_path.locators,
        )

    def export_document(self, document: ManifestDocument) -> Path:
        """导出一篇 Manifest 文档；无 href 时沿完整目录点击链定位。"""

        self._check_stop()
        if document.href:
            note_page = self._get_note_page()
            self._navigate_note_page(note_page, document.href)
            return self._read_and_write_note(note_page, document)

        self.navigator.root_url = self.root_url
        snapshot = self.navigator.replay_path(document.folder_path)
        entry = self.navigator._resolve_entry(snapshot, document.locator)
        if entry.kind != "document":
            raise EntryNotFoundError(
                f"Manifest 入口不再是笔记：{safe_component(document.title)}"
            )
        self.navigator.open_document_entry(entry)
        return self._read_and_write_note(self.page, document)

    @staticmethod
    def _is_retryable(exc: Exception) -> bool:
        """只对临时页面状态错误重试，不重试验证码或用户停止。"""

        if isinstance(exc, (StopRequested, PageBlockedError)):
            return False
        current: Optional[BaseException] = exc
        retryable_names = {
            "TimeoutError",
            "PlaywrightTimeoutError",
            "NavigationStateUnchangedError",
            "NoteExtractionError",
            "ListContainerNotFoundError",
            "EntryNotFoundError",
        }
        while current is not None:
            if type(current).__name__ in retryable_names:
                return True
            current = current.__cause__
        return False

    def run(
        self,
        manifest: ExportManifest,
        report_path: Optional[Path] = None,
    ) -> ExportReport:
        """按 Manifest 导出，临时失败自动重试一次并生成报告。"""

        validate_manifest(manifest)
        started_at = datetime.now().astimezone().isoformat(timespec="seconds")
        processed = 0
        success = 0
        failure = 0
        retried = 0
        failures: List[ExportFailure] = []
        stopped = False
        total = len(manifest.documents)
        try:
            for document in manifest.documents:
                attempts = 0
                path: Optional[Path] = None
                last_error: Optional[Exception] = None
                while attempts < 2:
                    self._check_stop()
                    attempts += 1
                    try:
                        path = self.export_document(document)
                        last_error = None
                        break
                    except StopRequested:
                        document.status = "stopped"
                        stopped = True
                        last_error = None
                        break
                    except Exception as exc:
                        last_error = exc
                        if attempts == 1 and self._is_retryable(exc):
                            retried += 1
                            self.log(
                                "warning",
                                f"准备重试：{safe_component(document.title)}（{type(exc).__name__}）",
                            )
                            self.progress(
                                processed,
                                total,
                                success,
                                failure,
                                "正在重试失败项",
                            )
                            continue
                        break

                if stopped:
                    break
                processed += 1
                if last_error is None and path is not None:
                    document.status = "success"
                    success += 1
                    self.log(
                        "info",
                        f"成功：{safe_component(document.title)} -> {path.name}",
                    )
                    self.progress(processed, total, success, failure, "批量导出中")
                    continue

                document.status = "failed"
                failure += 1
                error_type = type(last_error).__name__ if last_error else "UnknownError"
                failures.append(
                    ExportFailure(
                        document_id=document.id,
                        title=document.title,
                        folder_parts=tuple(document.folder_parts),
                        error_type=error_type,
                        attempts=attempts,
                    )
                )
                self.log(
                    "error",
                    f"失败：{safe_component(document.title)}（{error_type}，尝试 {attempts} 次）",
                )
                self.progress(processed, total, success, failure, "批量导出失败")
        except StopRequested:
            stopped = True
        finally:
            self._close_note_page()

        finished_at = datetime.now().astimezone().isoformat(timespec="seconds")
        report = ExportReport(
            started_at=started_at,
            finished_at=finished_at,
            scan_folders=manifest.folder_count,
            scan_documents=manifest.document_count,
            scan_unknown=manifest.unknown_count,
            processed=processed,
            success=success,
            failure=failure,
            retried=retried,
            failures=failures,
            stopped=stopped,
        )
        if report_path is not None:
            write_export_report(report, report_path)
        return report


__all__ = ["ExportRunner"]
