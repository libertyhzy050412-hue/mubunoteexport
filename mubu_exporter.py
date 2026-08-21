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






class DiscoveryEngine:
    """旧版兼容发现器；第二代批量流程已改用 LibraryScanner。"""

    def __init__(
        self,
        page: Any,
        stop_event: threading.Event,
        log: Callable[[str, str], None],
    ):
        self.page = page
        self.stop_event = stop_event
        self.log = log
        self.list_reader = MubuListReader(page, stop_event)
        self.dom_reader = MubuDomReader(page, stop_event)
        self.seen_locations: set[str] = set()
        self.seen_entries: set[str] = set()

    def _check_stop(self) -> None:
        if self.stop_event.is_set():
            raise StopRequested("用户请求停止")

    def _navigate(self, url: str) -> None:
        self._check_stop()
        try:
            self.page.goto(url, wait_until="domcontentloaded", timeout=30000)
            self.page.wait_for_timeout(700)
        except PlaywrightTimeoutError as exc:
            raise MubuExporterError("页面加载超时") from exc
        except PlaywrightError as exc:
            raise MubuExporterError("页面导航失败") from exc
        self.dom_reader.ensure_not_blocked()

    def _click_entry(self, entry: ListEntry) -> str:
        self._check_stop()
        if entry.href:
            self._navigate(entry.href)
            return self.page.url

        locator = None
        if entry.data_id and entry.data_attr:
            escaped = entry.data_id.replace("\\", "\\\\").replace('"', '\\"')
            locator = self.page.locator(f'[{entry.data_attr}="{escaped}"]').first
        if locator is None or not locator.count():
            locator = self.page.get_by_text(entry.name, exact=True).first
        try:
            locator.click(timeout=7000)
            self.page.wait_for_timeout(700)
        except Exception as exc:
            raise MubuExporterError(f"无法打开入口：{safe_component(entry.name)}") from exc
        self.dom_reader.ensure_not_blocked()
        return self.page.url

    def _discover_folder(
        self,
        folder_url: str,
        folder_parts: Tuple[str, ...],
        is_root: bool = False,
        folder_chain: Tuple[ListEntry, ...] = tuple(),
    ) -> List[DocumentRef]:
        self._check_stop()
        canonical = safe_source_url(folder_url)
        location_key = canonical + "|" + "\x1f".join(folder_parts)
        if location_key in self.seen_locations:
            return []
        self.seen_locations.add(location_key)
        self._navigate(folder_url)
        entries = self.list_reader.collect(self.page.url)
        if not entries:
            if is_root:
                raise MubuExporterError("“我的文档”页面没有识别到文件夹或笔记入口")
            raise MubuExporterError("文件夹页面没有识别到入口")

        documents: List[DocumentRef] = []
        parent_url = self.page.url
        for entry in entries:
            self._check_stop()
            entry_key = location_key + "|" + entry.identity
            if entry_key in self.seen_entries:
                continue
            self.seen_entries.add(entry_key)
            entry_path = folder_parts
            if entry.kind == "folder":
                try:
                    child_url = self._click_entry(entry)
                    documents.extend(
                        self._discover_folder(
                            child_url,
                            folder_parts + (entry.name,),
                            folder_chain=folder_chain + (entry,),
                        )
                    )
                except StopRequested:
                    raise
                except Exception as exc:
                    self.log("error", f"跳过文件夹 {safe_component(entry.name)}：{type(exc).__name__}")
                finally:
                    if not self.stop_event.is_set():
                        try:
                            self._navigate(parent_url)
                        except Exception:
                            pass
                continue

            if entry.kind == "document":
                documents.append(
                    DocumentRef(
                        entry.name,
                        entry.href,
                        entry_path,
                        entry.identity,
                        data_id=entry.data_id,
                        data_attr=entry.data_attr,
                        parent_url=parent_url,
                        folder_chain=folder_chain,
                    )
                )
                continue

            # DOM 无法判断类型时，只打开入口观察页面类型；仍不读取正文。
            try:
                opened_url = self._click_entry(entry)
                if self.dom_reader.has_editor_content():
                    documents.append(
                        DocumentRef(
                            entry.name,
                            opened_url if opened_url != parent_url else None,
                            entry_path,
                            entry.identity,
                            data_id=entry.data_id,
                            data_attr=entry.data_attr,
                            parent_url=parent_url,
                            folder_chain=folder_chain,
                        )
                    )
                else:
                    nested = self.list_reader.collect(self.page.url)
                    if nested:
                        documents.extend(
                            self._discover_folder(
                                opened_url,
                                folder_parts + (entry.name,),
                                folder_chain=folder_chain + (entry,),
                            )
                        )
                    else:
                        self.log("error", f"无法判断入口类型，已跳过 {safe_component(entry.name)}")
            except StopRequested:
                raise
            except Exception as exc:
                self.log("error", f"跳过入口 {safe_component(entry.name)}：{type(exc).__name__}")
            finally:
                if not self.stop_event.is_set():
                    try:
                        self._navigate(parent_url)
                    except Exception:
                        pass
        return documents

    def open_my_documents(self) -> str:
        self._check_stop()
        self.dom_reader.ensure_not_blocked()
        if not self.dom_reader.is_authenticated():
            raise LoginRequiredError("请先在打开的幕布窗口手动登录")

        candidates: List[Any] = []
        for scope_selector in ("nav", 'aside', '[role="navigation"]'):
            try:
                candidates.append(
                    self.page.locator(scope_selector).get_by_text("我的文档", exact=True).first
                )
            except Exception:
                continue
        try:
            candidates.append(self.page.get_by_text("我的文档", exact=True).first)
        except Exception:
            pass

        for locator in candidates:
            try:
                if locator.count() and locator.is_visible():
                    locator.click(timeout=7000)
                    self.page.wait_for_timeout(900)
                    self.dom_reader.ensure_not_blocked()
                    return self.page.url
            except Exception:
                continue
        # 某些版本在登录后已经停留在“我的文档”路由；只要列表可识别就继续。
        entries = self.list_reader.collect(self.page.url)
        if entries:
            return self.page.url
        raise MubuExporterError("未找到“我的文档”入口，请先在幕布窗口打开它")

    def discover(self, root_url: str) -> List[DocumentRef]:
        self.seen_locations.clear()
        self.seen_entries.clear()
        return self._discover_folder(root_url, tuple(), is_root=True)


class BatchTraversal:
    """旧版兼容批量遍历器，当前 BrowserController 不再调用。

    历史行为是在遍历文件夹时立即按单篇逻辑打开、读取并保存每篇笔记。

    列表页负责文件夹导航；有稳定链接的笔记在独立标签页中依次打开，
    避免导出笔记时把当前文件夹列表反复切走。没有 href 的 SPA 行才会在列表页点击后读取。
    """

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
        self.discovery = DiscoveryEngine(page, stop_event, log)
        self.list_reader = self.discovery.list_reader
        self.dom_reader = self.discovery.dom_reader
        self.root_url = ""
        self.note_page: Any = None
        self.seen_locations: set[str] = set()
        self.seen_entries: set[str] = set()
        self.processed = 0
        self.success = 0
        self.failure = 0

    def _check_stop(self) -> None:
        if self.stop_event.is_set():
            raise StopRequested("用户请求停止")

    def _emit_progress(self, message: str) -> None:
        # 总数在递归扫描完成前未知，界面用不定量进度条显示已处理数量。
        self.progress(self.processed, 0, self.success, self.failure, message)

    def _record_success(self, name: str, path: Path) -> None:
        self.processed += 1
        self.success += 1
        self.log("info", f"成功：{safe_component(name)} -> {path.name}")
        self._emit_progress(f"已导出 {self.processed} 篇")

    def _record_failure(self, name: str, exc: Exception) -> None:
        self.processed += 1
        self.failure += 1
        self.log("error", f"失败：{safe_component(name)}（{type(exc).__name__}）")
        self._emit_progress(f"已处理 {self.processed} 篇")

    def export_note_page(
        self,
        page: Any,
        folder_parts: Sequence[str],
        title_hint: Optional[str] = None,
    ) -> Path:
        """单篇导出接缝：批量和“导出当前笔记”共用同一套读取与写文件逻辑。"""

        reader = MubuDomReader(page, self.stop_event)
        reader.ensure_not_blocked()
        reader.wait_for_editor()
        note = reader.read_current_note(title_hint=title_hint)
        return self.exporter.write_note(note, folder_parts)

    def _export_and_record(
        self,
        page: Any,
        name: str,
        folder_parts: Sequence[str],
    ) -> None:
        try:
            path = self.export_note_page(page, folder_parts, title_hint=name)
        except StopRequested:
            raise
        except Exception as exc:
            self._record_failure(name, exc)
        else:
            self._record_success(name, path)

    def _navigate_note_page(self, page: Any, url: str) -> None:
        self._check_stop()
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(700)
        except PlaywrightTimeoutError as exc:
            raise MubuExporterError("笔记页面加载超时") from exc
        except PlaywrightError as exc:
            raise MubuExporterError("笔记页面导航失败") from exc
        MubuDomReader(page, self.stop_event).ensure_not_blocked()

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

    MAX_FOLDER_DEPTH = 64

    def _folder_key(self, work: FolderWorkItem) -> str:
        """用 URL + 完整点击链标识目录，不能只用当前 /app URL。"""

        chain_key = "\x1f".join(entry.identity for entry in work.folder_chain)
        parts_key = "\x1f".join(work.folder_parts)
        return "|".join((safe_source_url(work.url), chain_key, parts_key))

    def _position_at_folder(self, work: FolderWorkItem, initial: bool = False) -> None:
        """从根目录定位到一个目录，不依赖上一个目录处理后的浏览器状态。"""

        self._check_stop()
        if initial and not work.folder_chain:
            return

        self.discovery._navigate(self.root_url)
        # /app 通常就是“我的文档”状态；若页面提供明确导航，则重新点击一次，
        # 以防 SPA 记住了上一次打开的子目录。没有导航时 open_my_documents 会
        # 回退到当前列表检查，不会读取正文。
        self.discovery.open_my_documents()
        for entry in work.folder_chain:
            self._check_stop()
            self.discovery._click_entry(entry)

    def _child_work(
        self,
        parent: FolderWorkItem,
        entry: ListEntry,
        child_url: str,
    ) -> Optional[FolderWorkItem]:
        child_chain = parent.folder_chain + (entry,)
        if len(child_chain) > self.MAX_FOLDER_DEPTH:
            self.log(
                "error",
                f"跳过文件夹 {safe_component(entry.name)}：超过最大目录层级 {self.MAX_FOLDER_DEPTH}",
            )
            return None
        if any(previous.identity == entry.identity for previous in parent.folder_chain):
            self.log(
                "error",
                f"检测到重复文件夹链，已跳过：{'/'.join(parent.folder_parts + (entry.name,))}",
            )
            return None
        return FolderWorkItem(
            url=child_url,
            folder_parts=parent.folder_parts + (entry.name,),
            folder_chain=child_chain,
        )

    def _queue_child(
        self,
        pending: List[FolderWorkItem],
        parent: FolderWorkItem,
        entry: ListEntry,
        child_url: str,
    ) -> None:
        child = self._child_work(parent, entry, child_url)
        if child is not None:
            pending.append(child)

    def _inspect_clicked_entry(
        self,
        entry: ListEntry,
        parent: FolderWorkItem,
        pending: List[FolderWorkItem],
    ) -> None:
        """处理没有可靠类型信息的 SPA 行，或无 href 的文件夹/笔记。"""

        opened_url = self.discovery._click_entry(entry)
        is_note = is_document_route(opened_url) or self.dom_reader.has_editor_content()
        if is_note:
            self._export_and_record(self.page, entry.name, parent.folder_parts)
            return

        nested = self.list_reader.collect(self.page.url)
        if nested:
            self._queue_child(pending, parent, entry, opened_url)
        else:
            self.log("error", f"无法判断入口类型，已跳过：{safe_component(entry.name)}")

    def run(self, root_url: str) -> Tuple[int, int, int]:
        """按目录快照排队遍历，处理每个目录前都从根路径重新定位。"""

        self.root_url = root_url
        self.seen_locations.clear()
        self.seen_entries.clear()
        pending = [FolderWorkItem(root_url, tuple(), tuple())]
        initial = True
        try:
            while pending:
                self._check_stop()
                work = pending.pop(0)
                location_key = self._folder_key(work)
                if location_key in self.seen_locations:
                    continue
                self.seen_locations.add(location_key)
                folder_label = "/".join(work.folder_parts) or "根目录"
                self.log("info", f"扫描文件夹：{folder_label}")
                self._emit_progress(f"正在扫描：{folder_label}")
                try:
                    self._position_at_folder(work, initial=initial)
                except StopRequested:
                    raise
                except Exception as exc:
                    if not work.folder_chain:
                        raise
                    self.log(
                        "error",
                        f"跳过文件夹 {folder_label}：{type(exc).__name__}",
                    )
                    continue
                initial = False

                entries = self.list_reader.collect(self.page.url)
                if not entries:
                    if not work.folder_chain:
                        raise MubuExporterError(
                            "“我的文档”页面没有识别到文件夹或笔记入口"
                        )
                    self.log(
                        "error",
                        f"文件夹没有识别到入口：{'/'.join(work.folder_parts) or '根目录'}",
                    )
                    continue

                list_state_dirty = False
                for entry in entries:
                    self._check_stop()
                    entry_key = location_key + "|" + entry.identity
                    if entry_key in self.seen_entries:
                        continue
                    self.seen_entries.add(entry_key)

                    if entry.kind == "folder" and entry.href:
                        self._queue_child(pending, work, entry, entry.href)
                        continue

                    if entry.kind == "document" and entry.href:
                        try:
                            note_page = self._get_note_page()
                            self._navigate_note_page(note_page, entry.href)
                            self._export_and_record(
                                note_page, entry.name, work.folder_parts
                            )
                        except StopRequested:
                            raise
                        except Exception as exc:
                            self._record_failure(entry.name, exc)
                        continue

                    if entry.kind == "document":
                        # 没有 href 的笔记必须沿用单篇测试的当前页点击逻辑；
                        # 点击或正文识别失败时也要计入失败数量。
                        if list_state_dirty:
                            self._position_at_folder(work)
                            list_state_dirty = False
                        try:
                            self.discovery._click_entry(entry)
                            self._export_and_record(
                                self.page, entry.name, work.folder_parts
                            )
                        except StopRequested:
                            raise
                        except Exception as exc:
                            self._record_failure(entry.name, exc)
                        finally:
                            list_state_dirty = True
                        continue

                    # 所有需要点击当前列表页的入口，在点击前先确认仍处于本目录。
                    # 点击后只保留快照，下一次需要点击时再从根目录定位。
                    if list_state_dirty:
                        self._position_at_folder(work)
                        list_state_dirty = False
                    try:
                        self._inspect_clicked_entry(entry, work, pending)
                    except StopRequested:
                        raise
                    except Exception as exc:
                        self.log(
                            "error",
                            f"跳过入口 {safe_component(entry.name)}：{type(exc).__name__}",
                        )
                    finally:
                        list_state_dirty = True
            return self.processed, self.success, self.failure
        finally:
            self._close_note_page()


if __name__ == "__main__":
    main()
