"""幕布 SPA 目录导航和状态快照验证。"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable, Optional, Tuple

from ..common import (
    EntryNotFoundError,
    MubuExporterError,
    NavigationStateUnchangedError,
    NoteExtractionError,
    StopRequested,
    clean_visible_text,
    is_document_route,
    safe_component,
    safe_source_url,
)
from ..models import (
    EntryLocator,
    FolderPath,
    FolderSnapshot,
    ScannedEntry,
    locator_identity,
)
from .document_list_adapter import DocumentListAdapter
from .note_reader import MubuDomReader
from .runtime import PlaywrightError, PlaywrightTimeoutError

class FolderNavigator:
    """集中处理幕布 SPA 目录导航，并用快照确认点击确实改变了目录。"""

    NAVIGATION_TIMEOUT_SECONDS = 10.0
    NAVIGATION_POLL_INTERVAL_MS = 200

    def __init__(
        self,
        page: Any,
        stop_event: threading.Event,
        root_url: Optional[str] = None,
        log: Optional[Callable[[str, str], None]] = None,
    ):
        self.page = page
        self.stop_event = stop_event
        self.root_url = root_url
        self.log = log or (lambda _level, _message: None)
        self.list_adapter = DocumentListAdapter(page, stop_event)

    def _check_stop(self) -> None:
        if self.stop_event.is_set():
            raise StopRequested("用户请求停止")

    def _navigation_markers(self) -> Tuple[str, ...]:
        """只读取目录标题/面包屑等导航标记，不读取编辑器正文。"""

        try:
            raw = self.page.evaluate(
                """
                () => {
                  const selectors = [
                    '[aria-label*="breadcrumb" i]',
                    '[data-testid*="breadcrumb" i]',
                    '[class*="breadcrumb" i]',
                    'h1', 'h2'
                  ];
                  const values = [];
                  for (const selector of selectors) {
                    for (const el of document.querySelectorAll(selector)) {
                      const style = window.getComputedStyle(el);
                      const rect = el.getBoundingClientRect();
                      if (style.display === 'none' || style.visibility === 'hidden' ||
                          rect.width <= 0 || rect.height <= 0) continue;
                      const text = (el.innerText || '').replace(/\\s+/g, ' ').trim();
                      if (text) values.push(text);
                    }
                  }
                  return Array.from(new Set(values)).slice(0, 8);
                }
                """
            )
            return tuple(clean_visible_text(str(value)) for value in (raw or []) if value)
        except Exception:
            return tuple()

    def capture_snapshot(self, path: FolderPath = FolderPath()) -> FolderSnapshot:
        self._check_stop()
        return self.list_adapter.scan_current_folder(path, current_url=str(self.page.url))

    @staticmethod
    def _resolve_entry(snapshot: FolderSnapshot, locator: EntryLocator) -> ScannedEntry:
        for entry in snapshot.entries:
            if DocumentListAdapter._locators_match(entry.locator, locator):
                return entry
        raise EntryNotFoundError(f"当前目录中没有入口：{safe_component(locator.name)}")

    def _click_current_entry(self, entry: ScannedEntry) -> None:
        element = self.list_adapter.find_entry_element(
            entry.locator,
            current_url=str(self.page.url),
        )
        try:
            element.scroll_into_view_if_needed(timeout=3000)
            element.click(timeout=7000)
        except Exception as exc:
            raise MubuExporterError(
                f"无法打开入口：{safe_component(entry.name)}"
            ) from exc

    @staticmethod
    def _state_changed(
        before: FolderSnapshot,
        after: FolderSnapshot,
        before_markers: Tuple[str, ...],
        after_markers: Tuple[str, ...],
    ) -> bool:
        return before.fingerprint != after.fingerprint or before_markers != after_markers

    def verify_navigation(
        self,
        before: FolderSnapshot,
        after: FolderSnapshot,
        before_markers: Tuple[str, ...] = tuple(),
        after_markers: Tuple[str, ...] = tuple(),
    ) -> bool:
        if self._state_changed(before, after, before_markers, after_markers):
            return True
        raise NavigationStateUnchangedError(
            f"点击入口后目录状态没有改变：{safe_component(before.path.parts[-1] if before.path.parts else '根目录')}"
        )

    def wait_for_snapshot_change(
        self,
        before: FolderSnapshot,
        path: FolderPath,
        before_markers: Tuple[str, ...],
    ) -> FolderSnapshot:
        deadline = time.monotonic() + self.NAVIGATION_TIMEOUT_SECONDS
        last_error: Optional[Exception] = None
        while time.monotonic() < deadline:
            self._check_stop()
            try:
                after = self.capture_snapshot(path)
                after_markers = self._navigation_markers()
                if self._state_changed(before, after, before_markers, after_markers):
                    return after
            except StopRequested:
                raise
            except Exception as exc:
                last_error = exc
            self.page.wait_for_timeout(self.NAVIGATION_POLL_INTERVAL_MS)
        if last_error is not None:
            self.log(
                "error",
                f"等待目录状态变化失败：{type(last_error).__name__}",
            )
        raise NavigationStateUnchangedError(
            f"点击入口后目录状态没有改变：{safe_component(path.parts[-1] if path.parts else '根目录')}"
        )

    def click_entry(
        self,
        entry: ScannedEntry,
        before: Optional[FolderSnapshot] = None,
    ) -> FolderSnapshot:
        """在当前目录重新定位入口、点击，并等待目录快照变化。"""

        self._check_stop()
        before = before or self.capture_snapshot()
        before_markers = self._navigation_markers()
        self._click_current_entry(entry)
        child_path = before.path.child(entry)
        return self.wait_for_snapshot_change(before, child_path, before_markers)

    def inspect_unknown(
        self,
        entry: ScannedEntry,
        before: Optional[FolderSnapshot] = None,
    ) -> Tuple[str, Optional[FolderSnapshot], Optional[str]]:
        """点击弱分类入口，只判断页面结构，不读取正文。"""

        self._check_stop()
        before = before or self.capture_snapshot()
        before_markers = self._navigation_markers()
        self._click_current_entry(entry)
        child_path = before.path.child(entry)
        note_reader = MubuDomReader(self.page, self.stop_event)
        deadline = time.monotonic() + self.NAVIGATION_TIMEOUT_SECONDS
        last_error: Optional[Exception] = None

        while time.monotonic() < deadline:
            self._check_stop()
            current_url = str(self.page.url)
            if is_document_route(current_url) or note_reader.has_editor_structure():
                href = safe_source_url(current_url) if is_document_route(current_url) else None
                return "document", None, href
            try:
                after = self.capture_snapshot(child_path)
                after_markers = self._navigation_markers()
                if self._state_changed(before, after, before_markers, after_markers):
                    return "folder", after, None
            except StopRequested:
                raise
            except Exception as exc:
                last_error = exc
            self.page.wait_for_timeout(self.NAVIGATION_POLL_INTERVAL_MS)

        if last_error is not None:
            self.log("error", f"无法判断入口类型：{type(last_error).__name__}")
        raise NavigationStateUnchangedError(
            f"点击入口后没有出现新的目录或编辑器状态：{safe_component(entry.name)}"
        )

    def open_document_entry(self, entry: ScannedEntry) -> str:
        """打开当前目录中的文档入口，不把文档页误当成下一个目录。"""

        self._check_stop()
        self._click_current_entry(entry)
        note_reader = MubuDomReader(self.page, self.stop_event)
        deadline = time.monotonic() + self.NAVIGATION_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            self._check_stop()
            if is_document_route(str(self.page.url)) or note_reader.has_editor_structure():
                return str(self.page.url)
            self.page.wait_for_timeout(self.NAVIGATION_POLL_INTERVAL_MS)
        raise NoteExtractionError(
            f"打开笔记后没有识别到编辑器：{safe_component(entry.name)}"
        )

    def goto_root(self) -> FolderSnapshot:
        """回到根目录；最终仍以可读取的根目录快照作为确认。"""

        self._check_stop()
        clicked_navigation = False
        for scope_selector in ("nav", "aside", '[role="navigation"]'):
            try:
                locator = self.page.locator(scope_selector).get_by_text(
                    "我的文档", exact=True
                ).first
                if locator.count() and locator.is_visible():
                    locator.click(timeout=7000)
                    clicked_navigation = True
                    break
            except Exception:
                continue

        if not clicked_navigation:
            if not self.root_url:
                return self.capture_snapshot(FolderPath())
            try:
                self.page.goto(
                    self.root_url,
                    wait_until="domcontentloaded",
                    timeout=30000,
                )
            except PlaywrightTimeoutError as exc:
                raise MubuExporterError("根目录页面加载超时") from exc
            except PlaywrightError as exc:
                raise MubuExporterError("根目录页面导航失败") from exc

        deadline = time.monotonic() + self.NAVIGATION_TIMEOUT_SECONDS
        last_error: Optional[Exception] = None
        while time.monotonic() < deadline:
            self._check_stop()
            try:
                return self.capture_snapshot(FolderPath())
            except StopRequested:
                raise
            except Exception as exc:
                last_error = exc
                self.page.wait_for_timeout(self.NAVIGATION_POLL_INTERVAL_MS)
        if last_error is not None:
            raise MubuExporterError("根目录没有识别到文档列表") from last_error
        raise MubuExporterError("根目录没有识别到文档列表")

    def replay_path(self, path: FolderPath) -> FolderSnapshot:
        """每次从根目录按 locator 点击链重放，避免复用过期 DOM 状态。"""

        if len(path.parts) != len(path.locators):
            raise NavigationStateUnchangedError("文件夹路径与点击链长度不一致")
        snapshot = self.goto_root()
        current_path = FolderPath()
        for locator in path.locators:
            self._check_stop()
            entry = self._resolve_entry(snapshot, locator)
            if entry.kind != "folder":
                raise EntryNotFoundError(f"路径入口不是文件夹：{safe_component(entry.name)}")
            snapshot = self.click_entry(entry, snapshot)
            current_path = current_path.child(entry)
        if (
            current_path.parts != path.parts
            or tuple(locator_identity(item) for item in current_path.locators)
            != tuple(locator_identity(item) for item in path.locators)
        ):
            # 名称相同但 locator 已变化时，以真实重放结果为准并明确记录。
            self.log("error", "重放后的文件夹路径与 Manifest 路径不一致")
            raise NavigationStateUnchangedError("重放后的文件夹路径不一致")
        return snapshot


__all__ = ["FolderNavigator"]
