"""幕布笔记本地导出工具（MVP）。

本程序只通过 Playwright 读取已经登录的幕布页面 DOM、链接和可见文本。
它不调用幕布后端接口，不读取浏览器存储，不接触登录表单值，也不会在幕布中执行编辑、移动或删除操作。
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit

try:
    from playwright.sync_api import Error as PlaywrightError
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
    from playwright.sync_api import sync_playwright
except ImportError:  # 让界面可以显示安装提示；单元测试仍可运行纯函数。
    PlaywrightError = Exception  # type: ignore[assignment,misc]
    PlaywrightTimeoutError = TimeoutError  # type: ignore[assignment,misc]
    sync_playwright = None  # type: ignore[assignment]


APP_DIR = Path(__file__).resolve().parent
LOG_DIR = APP_DIR / "logs"


def configure_logging() -> logging.Logger:
    """创建不记录笔记正文、不记录浏览器存储的本地日志。"""

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("mubu_exporter")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    if not logger.handlers:
        handler = logging.FileHandler(
            LOG_DIR / "mubu_exporter.log", encoding="utf-8"
        )
        handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
        )
        logger.addHandler(handler)
    return logger


LOGGER = configure_logging()


from mubunoteexport.common import (
    BLOCKED_MARKERS,
    BLOCKED_UI_SELECTORS,
    EntryNotFoundError,
    INVALID_FILENAME_CHARS,
    ListContainerNotFoundError,
    LoginRequiredError,
    MAX_FOLDER_DEPTH,
    ManifestValidationError,
    MubuExporterError,
    MULTISPACE,
    NavigationStateUnchangedError,
    NoteExtractionError,
    NAV_NAMES,
    PageBlockedError,
    RESERVED_WINDOWS_NAMES,
    StopRequested,
    clean_visible_text,
    is_app_route,
    is_blocked_text,
    is_document_route,
    normalize_level,
    route_path,
    safe_component,
    safe_source_url,
    same_origin_url,
    yaml_quote,
)
from mubunoteexport.models import (
    EntryLocator,
    ExportFailure,
    ExportManifest,
    ExportReport,
    FolderPath,
    FolderSnapshot,
    ManifestDocument,
    Note,
    OutlineNode,
    ScannedEntry,
    entry_locator_to_dict,
    folder_path_to_dict,
    locator_identity,
    make_manifest_document_id,
    manifest_from_dict,
    manifest_to_dict,
    read_manifest,
    snapshot_fingerprint,
    validate_manifest,
    write_export_report,
    write_manifest,
)
from mubunoteexport.export.filesystem import make_run_directory
from mubunoteexport.export.markdown import MarkdownExporter, render_note_markdown
from mubunoteexport.browser.document_list_adapter import DocumentListAdapter
from mubunoteexport.browser.controller import BrowserController
from mubunoteexport.browser.folder_navigator import FolderNavigator
from mubunoteexport.browser.library_scanner import LibraryScanner
from mubunoteexport.browser.note_reader import MubuDomReader
from mubunoteexport.export.runner import ExportRunner
from mubunoteexport.app import main
from mubunoteexport.ui.main_window import ExporterApp

# 旧版兼容代码仍调用这个私有名称，但实现统一使用公共 URL 校验函数。
_same_origin_url = same_origin_url
DEFAULT_EXPORT_BASE = APP_DIR / "exports"
MUBU_HOME_URL = "https://mubu.com/"

@dataclass
class ListEntry:
    name: str
    href: Optional[str]
    kind: str
    identity: str
    data_id: Optional[str] = None
    data_attr: Optional[str] = None
    class_name: str = ""


@dataclass
class FolderWorkItem:
    """一个待处理的目录状态；folder_chain 是从根目录重放它所需的点击链。"""

    url: str
    folder_parts: Tuple[str, ...]
    folder_chain: Tuple[ListEntry, ...]


@dataclass
class DocumentRef:
    name: str
    href: Optional[str]
    folder_parts: Tuple[str, ...]
    identity: str
    data_id: Optional[str] = None
    data_attr: Optional[str] = None
    parent_url: Optional[str] = None
    folder_chain: Tuple[ListEntry, ...] = tuple()




class MubuListReader:
    """旧版兼容读取器；生产批量流程使用 DocumentListAdapter。"""

    ENTRY_SELECTOR = ", ".join(
        (
            "a[href]",
            '[role="treeitem"]',
            '[role="listitem"]',
            "li",
            '[draggable="true"]',
            "[data-folder-id]",
            "[data-document-id]",
            "[data-id]",
            "[data-type]",
            '[data-testid*="folder"]',
            '[data-testid*="document"]',
            '[class*="folder-item"]',
            '[class*="document-item"]',
            '[class*="file-item"]',
            '[class*="list-item"]',
            '[class*="row-item"]',
            '[class*="item"]',
        )
    )

    def __init__(self, page: Any, stop_event: threading.Event):
        self.page = page
        self.stop_event = stop_event

    def _scroll(self) -> None:
        """仅保留历史单篇测试接缝，不执行全页/多容器滚动。"""

        if self.stop_event.is_set():
            raise StopRequested("用户请求停止")
        try:
            self.page.mouse.wheel(0, 600)
        except Exception:
            pass
        self.page.wait_for_timeout(150)

    @staticmethod
    def _entry_script() -> str:
        return r"""
        (elements) => {
          const visible = (el) => {
            const style = window.getComputedStyle(el);
            const rect = el.getBoundingClientRect();
            return style.display !== 'none' && style.visibility !== 'hidden' &&
              rect.width > 0 && rect.height > 0;
          };
          return elements.filter(visible).map((el) => {
            const text = (el.innerText || '').replace(/\u00a0/g, ' ')
              .split('\n').map(x => x.trim()).filter(Boolean).slice(0, 3).join(' ');
            const attrs = ['data-id', 'data-folder-id', 'data-document-id', 'data-node-id'];
            let data_attr = null, data_id = null;
            for (const attr of attrs) { const value=el.getAttribute(attr);
              if (value) { data_attr=attr; data_id=value; break; } }
            return { tag: el.tagName.toLowerCase(), text, href: el.getAttribute('href'),
              data_attr, data_id, class_name: String(el.className || ''),
              role: el.getAttribute('role') || '',
              data_type: el.getAttribute('data-type') || '',
              draggable: el.getAttribute('draggable') || '',
              aria: el.getAttribute('aria-label') || '', title: el.getAttribute('title') || '',
              testid: el.getAttribute('data-testid') || '' };
          });
        }
        """

    def _raw_entries(self) -> List[Dict[str, Any]]:
        try:
            return self.page.locator(self.ENTRY_SELECTOR).evaluate_all(self._entry_script())
        except Exception:
            return []

    def collect(self, current_url: str) -> List[ListEntry]:
        collected: Dict[str, ListEntry] = {}
        stable_rounds = 0
        for _ in range(16):
            if self.stop_event.is_set():
                raise StopRequested("用户请求停止")
            before = len(collected)
            for raw in self._raw_entries():
                name = clean_visible_text(str(raw.get("text") or ""))
                if not name or name in NAV_NAMES or len(name) > 240:
                    continue
                href = _same_origin_url(current_url, str(raw.get("href") or ""))
                data_id = str(raw.get("data_id") or "") or None
                data_attr = str(raw.get("data_attr") or "") or None
                class_name = " ".join(
                    str(raw.get(key) or "")
                    for key in (
                        "class_name",
                        "role",
                        "data_type",
                        "draggable",
                        "aria",
                        "title",
                        "testid",
                    )
                ).casefold()
                path = urlsplit(href).path.casefold() if href else ""
                route_kind = ""
                if any(part in path for part in ("/doc/", "/document/")):
                    route_kind = "document"
                elif any(part in path for part in ("/folder/", "/directory/", "/list/")):
                    route_kind = "folder"
                if any(word in class_name for word in ("folder", "文件夹", "directory")):
                    kind = "folder"
                elif any(word in class_name for word in ("document", "doc-item", "file-item", "笔记")):
                    kind = "document"
                else:
                    kind = route_kind or "unknown"

                looks_like_entry = bool(
                    href
                    and (
                        route_kind
                        or any(part in path for part in ("/list", "/doc", "/document"))
                    )
                ) or bool(data_id or raw.get("data_type") or str(raw.get("draggable") or "").casefold() == "true") or "treeitem" in class_name or any(
                    word in class_name
                    for word in (
                        "folder-item",
                        "document-item",
                        "file-item",
                        "node-item",
                        "listitem",
                        "list-item",
                        "row-item",
                        "item",
                    )
                )
                if not looks_like_entry:
                    continue

                identity = href or (
                    f"{data_attr}:{data_id}" if data_id else f"{kind}:{name}"
                )
                collected.setdefault(
                    identity,
                    ListEntry(
                        name=name,
                        href=href,
                        kind=kind,
                        identity=identity,
                        data_id=data_id,
                        data_attr=data_attr,
                        class_name=class_name,
                    ),
                )
            if len(collected) == before:
                stable_rounds += 1
            else:
                stable_rounds = 0
            if stable_rounds >= 3:
                break
            self._scroll()
        return list(collected.values())






class _LegacyDiscoveryHook:
    """为旧测试保留的导航补丁接缝，不参与生产批量流程。"""

    def __init__(
        self,
        page: Any,
        stop_event: threading.Event,
        log: Callable[[str, str], None],
    ):
        self.page = page
        self.stop_event = stop_event
        self.log = log
        self.dom_reader = MubuDomReader(page, stop_event)

    def _navigate(self, url: str) -> str:
        self.page.goto(url, wait_until="domcontentloaded")
        self.dom_reader.ensure_not_blocked()
        return str(self.page.url)

    def _click_entry(self, entry: Any) -> str:
        if self.stop_event.is_set():
            raise StopRequested("用户请求停止")
        if getattr(entry, "data_attr", None) and getattr(entry, "data_id", None):
            escaped = str(entry.data_id).replace('"', '\\"')
            self.page.locator(
                f'[{entry.data_attr}="{escaped}"]'
            ).first.click()
        else:
            raise MubuExporterError("旧测试接缝无法定位入口")
        return str(self.page.url)


class BatchTraversal:
    """旧 API 兼容适配层，实际委托 V2 Manifest 流程。"""

    def __init__(
        self,
        page: Any,
        context: Any,
        stop_event: threading.Event,
        exporter: MarkdownExporter,
        progress: Callable[[int, int, int, int, str], None],
        log: Callable[[str, str], None],
    ):
        self.page = page
        self.context = context or getattr(page, "context", None)
        self.stop_event = stop_event
        self.exporter = exporter
        self.progress = progress
        self.log = log
        self.discovery = _LegacyDiscoveryHook(page, stop_event, log)
        self.processed = 0
        self.success = 0
        self.failure = 0

    def _check_stop(self) -> None:
        if self.stop_event.is_set():
            raise StopRequested("用户请求停止")

    def export_note_page(
        self,
        page: Any,
        folder_parts: Tuple[str, ...],
        title: str,
    ) -> Path:
        """保留旧单篇测试接缝，读取逻辑仍复用 MubuDomReader。"""

        self._check_stop()
        reader = MubuDomReader(page, self.stop_event)
        reader.ensure_not_blocked()
        reader.wait_for_editor()
        note = reader.read_current_note(title_hint=title)
        return self.exporter.write_note(note, folder_parts)

    def run(self, root_url: str) -> Tuple[int, int, int]:
        """以旧返回值兼容形式运行新的扫描→Manifest→导出流程。"""

        self._check_stop()
        scanner = LibraryScanner(
            self.page,
            self.stop_event,
            root_url=root_url,
            log=self.log,
            progress=lambda message: self.progress(0, 0, 0, 0, message),
        )
        scanner.navigator.NAVIGATION_TIMEOUT_SECONDS = min(
            scanner.navigator.NAVIGATION_TIMEOUT_SECONDS,
            1.0,
        )
        try:
            manifest = scanner.scan(root_url)
        except StopRequested:
            write_manifest(manifest := scanner.partial_manifest, self.exporter.root / "manifest.json")
            raise
        write_manifest(manifest, self.exporter.root / "manifest.json")

        runner = ExportRunner(
            self.page,
            self.context,
            self.stop_event,
            self.exporter,
            self.progress,
            self.log,
            root_url=root_url,
        )
        runner.navigator.NAVIGATION_TIMEOUT_SECONDS = min(
            runner.navigator.NAVIGATION_TIMEOUT_SECONDS,
            1.0,
        )
        report = runner.run(
            manifest,
            self.exporter.root / "export_report.json",
        )
        self.processed = report.processed
        self.success = report.success
        self.failure = report.failure
        return self.processed, self.success, self.failure



if __name__ == "__main__":
    main()
