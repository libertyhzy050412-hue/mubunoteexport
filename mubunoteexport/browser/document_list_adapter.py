"""幕布目录文档列表适配器，支持虚拟列表逐屏扫描。"""

from __future__ import annotations

import json
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from ..common import (
    ListContainerNotFoundError,
    NAV_NAMES,
    StopRequested,
    clean_visible_text,
    is_document_route,
    normalize_level,
    route_path,
    safe_component,
    same_origin_url,
)
from ..models import (
    EntryLocator,
    FolderPath,
    FolderSnapshot,
    ScannedEntry,
    locator_identity,
)

class DocumentListAdapter:
    """读取当前目录的真实文档列表，支持逐屏扫描虚拟列表。"""

    ROW_SELECTOR = ", ".join(
        (
            "a[href]",
            '[role="treeitem"]',
            '[role="listitem"]',
            '[data-folder-id]',
            '[data-document-id]',
            '[data-id]',
            '[data-type]',
            '[data-testid*="folder"]',
            '[data-testid*="document"]',
            '[data-testid*="row"]',
            '[class*="folder-item"]',
            '[class*="document-item"]',
            '[class*="file-item"]',
            '[class*="row-item"]',
            '[class*="list-item"]',
            '[class*="item"]',
        )
    )
    MAX_SCAN_STEPS = 2000
    DOM_STABLE_INTERVAL_MS = 150
    DOM_STABLE_ROUNDS = 2
    DOM_STABLE_TIMEOUT_SECONDS = 2.0

    def __init__(self, page: Any, stop_event: threading.Event):
        self.page = page
        self.stop_event = stop_event
        self._container: Any = None

    def _check_stop(self) -> None:
        if self.stop_event.is_set():
            raise StopRequested("用户请求停止")

    @staticmethod
    def _find_container_script() -> str:
        return r"""
        () => {
          const visible = (el) => {
            const style = window.getComputedStyle(el);
            const rect = el.getBoundingClientRect();
            return style.display !== 'none' && style.visibility !== 'hidden' &&
              rect.width > 0 && rect.height > 0;
          };
          const semantic = (el) => {
            const tag = (el.tagName || '').toLowerCase();
            const role = (el.getAttribute('role') || '').toLowerCase();
            const testid = (el.getAttribute('data-testid') || '').toLowerCase();
            const cls = String(el.className || '').toLowerCase();
            return tag === 'main' || role === 'main' || role === 'list' || role === 'tree' ||
              /main|list|tree|document|library|folder|content/.test(testid + ' ' + cls);
          };
          const scrollable = (el) => {
            const style = window.getComputedStyle(el);
            return (style.overflowY === 'auto' || style.overflowY === 'scroll' ||
              style.overflow === 'auto' || style.overflow === 'scroll') &&
              el.scrollHeight > el.clientHeight + 4;
          };
          const candidates = [
            document.querySelector('main'),
            document.querySelector('[role="main"]'),
            document.querySelector('[role="list"]'),
            document.querySelector('[role="tree"]'),
            ...Array.from(document.querySelectorAll('*'))
              .filter(el => semantic(el) || scrollable(el))
          ].filter(Boolean);
          const unique = Array.from(new Set(candidates));
          let best = null;
          let bestScore = -1;
          for (const el of unique) {
            if (!visible(el)) continue;
            const role = (el.getAttribute('role') || '').toLowerCase();
            const testid = (el.getAttribute('data-testid') || '').toLowerCase();
            const cls = String(el.className || '').toLowerCase();
            const isScroll = scrollable(el);
            const isSemantic = semantic(el);
            if (!isScroll && !isSemantic) continue;
            let score = 0;
            if (isScroll) score += 100;
            if (role === 'list' || role === 'tree') score += 35;
            if (role === 'main') score += 20;
            if (/document|library|folder|list|tree/.test(testid + ' ' + cls)) score += 25;
            const rect = el.getBoundingClientRect();
            score += Math.min(20, Math.max(0, Math.round((rect.width * rect.height) / 50000)));
            if (score > bestScore) { best = el; bestScore = score; }
          }
          if (best) return best;
          // 方案允许的最后兜底是浏览器唯一的页面滚动容器；仍然只返回
          // 一个容器，不遍历 body 下的全部可滚动元素，也不直接跳到底部。
          const pageScroller = document.scrollingElement;
          if (pageScroller && pageScroller.scrollHeight > pageScroller.clientHeight + 4) {
            return pageScroller;
          }
          return null;
        }
        """

    def find_scroll_container(self) -> Any:
        """只选择一个列表容器，不把页面中所有可滚动元素一起滚动。"""

        self._check_stop()
        try:
            handle = self.page.evaluate_handle(self._find_container_script())
            valid = handle.evaluate("el => Boolean(el && el.nodeType === 1)")
            if not valid:
                raise ListContainerNotFoundError("未找到文档列表滚动容器")
        except ListContainerNotFoundError:
            raise
        except Exception as exc:
            raise ListContainerNotFoundError("未找到文档列表滚动容器") from exc
        if self._container is not None:
            try:
                self._container.dispose()
            except Exception:
                pass
        self._container = handle
        return handle

    @staticmethod
    def _state_script() -> str:
        return """
        el => ({
          scrollTop: Number(el.scrollTop || 0),
          scrollHeight: Number(el.scrollHeight || 0),
          clientHeight: Number(el.clientHeight || 0),
          clientWidth: Number(el.clientWidth || 0)
        })
        """

    def _read_scroll_state(self, container: Any) -> Dict[str, int]:
        try:
            raw = self.page.evaluate(self._state_script(), container) or {}
        except Exception as exc:
            raise ListContainerNotFoundError("无法读取文档列表滚动状态") from exc
        return {
            key: int(raw.get(key) or 0)
            for key in ("scrollTop", "scrollHeight", "clientHeight", "clientWidth")
        }

    def _set_scroll_top(self, container: Any, top: int) -> None:
        self._check_stop()
        try:
            self.page.evaluate(
                """
                ([el, value]) => {
                  el.scrollTop = value;
                  el.dispatchEvent(new Event('scroll', {bubbles: false}));
                }
                """,
                [container, max(0, int(top))],
            )
        except Exception as exc:
            raise ListContainerNotFoundError("无法滚动文档列表") from exc

    @staticmethod
    def _row_script() -> str:
        return f"""
        (container) => {{
          const selector = {json.dumps(DocumentListAdapter.ROW_SELECTOR)};
          const visible = (el) => {{
            const style = window.getComputedStyle(el);
            const rect = el.getBoundingClientRect();
            return style.display !== 'none' && style.visibility !== 'hidden' &&
              rect.width > 0 && rect.height > 0;
          }};
          const candidates = Array.from(container.querySelectorAll(selector));
          const candidateSet = new Set(candidates);
          const topLevel = candidates.filter((el) => {{
            let parent = el.parentElement;
            while (parent && parent !== container) {{
              if (candidateSet.has(parent)) return false;
              parent = parent.parentElement;
            }}
            return true;
          }});
          const firstValue = (el, attrs) => {{
            for (const attr of attrs) {{
              const value = el.getAttribute(attr);
              if (value) return {{attr, value}};
            }}
            return {{attr: null, value: null}};
          }};
          const rowPosition = (el) => {{
            for (const attr of ['data-index', 'data-row-index', 'aria-posinset']) {{
              const value = el.getAttribute(attr);
              if (value && /^\\d+$/.test(value)) {{
                const parsed = Number(value);
                return attr === 'aria-posinset' ? parsed - 1 : parsed;
              }}
            }}
            return null;
          }};
          return topLevel.filter(visible).map((el, index) => {{
            const link = el.matches('a[href]') ? el : el.querySelector('a[href]');
            const identityAttr = firstValue(el, [
              'data-id', 'data-folder-id', 'data-document-id', 'data-node-id'
            ]);
            const text = (el.innerText || '').replace(/\\u00a0/g, ' ')
              .split('\\n').map(x => x.trim()).filter(Boolean).slice(0, 3).join(' ');
            return {{
              text,
              href: link ? link.getAttribute('href') : null,
              data_attr: identityAttr.attr,
              data_id: identityAttr.value,
              data_type: el.getAttribute('data-type') || '',
              data_folder_id: el.getAttribute('data-folder-id') || '',
              data_document_id: el.getAttribute('data-document-id') || '',
              class_name: String(el.className || ''),
              role: el.getAttribute('role') || '',
              aria: el.getAttribute('aria-label') || '',
              title: el.getAttribute('title') || '',
              testid: el.getAttribute('data-testid') || '',
              row_index: rowPosition(el),
              local_index: index
            }};
          }});
        }}
        """

    def _read_raw_rows(self, container: Any) -> List[Dict[str, Any]]:
        self._check_stop()
        try:
            return self.page.evaluate(self._row_script(), container) or []
        except Exception as exc:
            raise ListContainerNotFoundError("无法读取文档列表行") from exc

    def _wait_until_dom_stable(self, container: Any) -> None:
        deadline = time.monotonic() + self.DOM_STABLE_TIMEOUT_SECONDS
        previous: Optional[Tuple[Any, ...]] = None
        stable_rounds = 0
        while time.monotonic() < deadline:
            self._check_stop()
            state = self._read_scroll_state(container)
            rows = self._read_raw_rows(container)
            row_signature = tuple(
                (
                    str(row.get("data_attr") or ""),
                    str(row.get("data_id") or ""),
                    str(row.get("row_index") if row.get("row_index") is not None else ""),
                    clean_visible_text(str(row.get("text") or "")),
                )
                for row in rows
            )
            current = (
                state["scrollHeight"],
                state["clientHeight"],
                len(rows),
                row_signature,
            )
            if current == previous:
                stable_rounds += 1
                if stable_rounds >= self.DOM_STABLE_ROUNDS:
                    return
            else:
                previous = current
                stable_rounds = 0
            self.page.wait_for_timeout(self.DOM_STABLE_INTERVAL_MS)

    @staticmethod
    def _classify_row(raw: Dict[str, Any], href: Optional[str]) -> str:
        data_type = str(raw.get("data_type") or "").casefold()
        class_name = " ".join(
            str(raw.get(key) or "")
            for key in ("class_name", "role", "aria", "title", "testid")
        ).casefold()
        path = route_path(href or "")
        is_folder_route = path == "/folder" or path.startswith(("/folder/", "/directory/", "/list/"))
        is_document_route_value = is_document_route(href or "")
        if (
            raw.get("data_folder_id")
            or data_type in {"folder", "directory"}
            or is_folder_route
            or any(word in class_name for word in ("folder", "directory"))
        ):
            return "folder"
        if (
            raw.get("data_document_id")
            or data_type in {"document", "doc", "file", "note"}
            or is_document_route_value
            or any(word in class_name for word in ("document", "doc-item", "file-item", "note"))
        ):
            return "document"
        return "unknown"

    def _entries_from_rows(
        self,
        raw_rows: Sequence[Dict[str, Any]],
        current_url: str,
        occurrences: Dict[Tuple[str, str], int],
        seen_keys: set[str],
    ) -> List[ScannedEntry]:
        result: List[ScannedEntry] = []
        for raw in raw_rows:
            name = clean_visible_text(str(raw.get("text") or ""))
            if not name or name in NAV_NAMES or len(name) > 240:
                continue
            href = same_origin_url(current_url, str(raw.get("href") or ""))
            data_id = str(raw.get("data_id") or "") or None
            data_attr = str(raw.get("data_attr") or "") or None
            kind = self._classify_row(raw, href)
            position = raw.get("row_index")
            try:
                row_index = int(position) if position is not None else None
            except (TypeError, ValueError):
                row_index = None

            if href:
                dedup_key = f"href:{href}"
            elif data_attr and data_id:
                dedup_key = f"{data_attr}:{data_id}"
            elif data_id:
                dedup_key = f"data-id:{data_id}"
            elif row_index is not None:
                dedup_key = f"position:{kind}:{row_index}"
            else:
                base = (kind, name)
                occurrence = occurrences.get(base, 0)
                dedup_key = f"fallback:{kind}:{name}:{occurrence}"

            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)

            base = (kind, name)
            occurrence = occurrences.get(base, 0)
            occurrences[base] = occurrence + 1
            locator = EntryLocator(
                name=name,
                kind=kind,
                href=href,
                data_id=data_id,
                data_attr=data_attr,
                occurrence=occurrence,
                row_index=row_index,
                class_name=str(raw.get("class_name") or ""),
            )
            result.append(
                ScannedEntry(
                    name=name,
                    kind=kind,
                    locator=locator,
                    identity=locator_identity(locator),
                )
            )
        return result

    @staticmethod
    def _locators_match(candidate: EntryLocator, target: EntryLocator) -> bool:
        """比较重新扫描得到的 locator，不依赖旧的 Playwright Locator。"""

        if target.href:
            return candidate.href == target.href
        if target.data_attr and target.data_id:
            return (
                candidate.data_attr == target.data_attr
                and candidate.data_id == target.data_id
            )
        if target.data_id:
            return candidate.data_id == target.data_id
        if target.row_index is not None:
            return (
                candidate.row_index == target.row_index
                and candidate.name == target.name
                and candidate.kind == target.kind
            )
        return (
            candidate.name == target.name
            and candidate.kind == target.kind
            and candidate.occurrence == target.occurrence
        )

    @staticmethod
    def _entry_element_script() -> str:
        return f"""
        (args) => {{
          const selector = {json.dumps(DocumentListAdapter.ROW_SELECTOR)};
          const target = args.target || {{}};
          const visible = (el) => {{
            const style = window.getComputedStyle(el);
            const rect = el.getBoundingClientRect();
            return style.display !== 'none' && style.visibility !== 'hidden' &&
              rect.width > 0 && rect.height > 0;
          }};
          const candidates = Array.from(args.container.querySelectorAll(selector));
          const candidateSet = new Set(candidates);
          const topLevel = candidates.filter((el) => {{
            let parent = el.parentElement;
            while (parent && parent !== args.container) {{
              if (candidateSet.has(parent)) return false;
              parent = parent.parentElement;
            }}
            return true;
          }}).filter(visible);
          const textOf = (el) => (el.innerText || '').replace(/\\u00a0/g, ' ')
            .split('\\n').map(x => x.trim()).filter(Boolean).slice(0, 3).join(' ');
          const rowIndexOf = (el) => {{
            for (const attr of ['data-index', 'data-row-index', 'aria-posinset']) {{
              const value = el.getAttribute(attr);
              if (value && /^\\d+$/.test(value)) {{
                const parsed = Number(value);
                return attr === 'aria-posinset' ? parsed - 1 : parsed;
              }}
            }}
            return null;
          }};
          const kindOf = (el) => {{
            const type = (el.getAttribute('data-type') || '').toLowerCase();
            const classes = [
              el.className || '', el.getAttribute('role') || '',
              el.getAttribute('aria-label') || '', el.getAttribute('title') || '',
              el.getAttribute('data-testid') || ''
            ].join(' ').toLowerCase();
            const link = el.matches('a[href]') ? el : el.querySelector('a[href]');
            const href = link ? (link.getAttribute('href') || '') : '';
            if (el.getAttribute('data-folder-id') || type === 'folder' ||
                type === 'directory' || /folder|directory/.test(classes) ||
                /^\\/(folder|directory|list)(\\/|$)/i.test(href)) return 'folder';
            if (el.getAttribute('data-document-id') ||
                ['document', 'doc', 'file', 'note'].includes(type) ||
                /document|doc-item|file-item|note/.test(classes) ||
                /^\\/(doc|document)(\\/|$)/i.test(href)) return 'document';
            return 'unknown';
          }};
          const hrefOf = (el) => {{
            const link = el.matches('a[href]') ? el : el.querySelector('a[href]');
            return link ? (link.getAttribute('href') || '') : '';
          }};
          const hrefMatches = (el) => {{
            if (!target.href) return false;
            const raw = hrefOf(el);
            if (!raw) return false;
            if (raw === target.href) return true;
            try {{
              const wanted = new URL(target.href);
              const rawUrl = new URL(raw, window.location.href);
              return wanted.href === rawUrl.href || wanted.pathname === rawUrl.pathname;
            }} catch (_) {{
              return raw === target.href;
            }}
          }};
          const dataMatches = (el) => {{
            if (target.data_attr && target.data_id &&
                el.getAttribute(target.data_attr) === target.data_id) return true;
            return Boolean(target.data_id && (
              el.getAttribute('data-id') === target.data_id ||
              el.getAttribute('data-folder-id') === target.data_id ||
              el.getAttribute('data-document-id') === target.data_id ||
              el.getAttribute('data-node-id') === target.data_id
            ));
          }};
          let matches = topLevel.filter(el => hrefMatches(el) || dataMatches(el));
          if (!matches.length && target.row_index !== null && target.row_index !== undefined) {{
            matches = topLevel.filter(el => rowIndexOf(el) === Number(target.row_index));
          }}
          if (matches.length) return matches[0];
          const named = topLevel.filter(el => textOf(el) === target.name && kindOf(el) === target.kind);
          return named[Number(target.occurrence || 0)] || null;
        }}
        """

    def find_entry_element(
        self,
        locator: EntryLocator,
        current_url: Optional[str] = None,
    ) -> Any:
        """逐屏寻找入口并返回当前 DOM 的 ElementHandle。"""

        self._check_stop()
        container = self.find_scroll_container()
        self._set_scroll_top(container, 0)
        self._wait_until_dom_stable(container)
        current_url = current_url or str(self.page.url)
        occurrences: Dict[Tuple[str, str], int] = {}
        seen_keys: set[str] = set()
        stable_bottom_rounds = 0

        for _ in range(self.MAX_SCAN_STEPS):
            self._check_stop()
            raw_rows = self._read_raw_rows(container)
            batch = self._entries_from_rows(raw_rows, current_url, occurrences, seen_keys)
            matched = next(
                (
                    entry
                    for entry in batch
                    if self._locators_match(entry.locator, locator)
                ),
                None,
            )
            if matched is not None:
                target = {
                    "name": matched.locator.name,
                    "kind": matched.locator.kind,
                    "href": matched.locator.href,
                    "data_id": matched.locator.data_id,
                    "data_attr": matched.locator.data_attr,
                    "occurrence": matched.locator.occurrence,
                    "row_index": matched.locator.row_index,
                }
                try:
                    handle = self.page.evaluate_handle(
                        self._entry_element_script(),
                        {"container": container, "target": target},
                    )
                    element = handle.as_element()
                    if element is not None:
                        return element
                    handle.dispose()
                except Exception as exc:
                    raise EntryNotFoundError(
                        f"无法在当前目录定位入口：{safe_component(locator.name)}"
                    ) from exc

            state = self._read_scroll_state(container)
            at_bottom = (
                state["scrollHeight"] <= state["clientHeight"] + 2
                or state["scrollTop"] + state["clientHeight"] >= state["scrollHeight"] - 2
            )
            if at_bottom:
                stable_bottom_rounds += 1
                if stable_bottom_rounds >= 3:
                    break
            else:
                stable_bottom_rounds = 0
            step = max(200, int(state["clientHeight"] * 0.65))
            target_top = min(
                state["scrollTop"] + step,
                max(state["scrollTop"], state["scrollHeight"] - state["clientHeight"]),
            )
            if target_top <= state["scrollTop"] + 1:
                self.page.wait_for_timeout(self.DOM_STABLE_INTERVAL_MS)
                continue
            self._set_scroll_top(container, target_top)
            self._wait_until_dom_stable(container)
        raise EntryNotFoundError(f"当前目录中没有入口：{safe_component(locator.name)}")

    def scan_current_folder(
        self,
        path: FolderPath = FolderPath(),
        current_url: Optional[str] = None,
    ) -> FolderSnapshot:
        """从顶部逐屏读取当前目录，直到底部连续多轮无新入口。"""

        self._check_stop()
        container = self.find_scroll_container()
        self._set_scroll_top(container, 0)
        self._wait_until_dom_stable(container)
        current_url = current_url or str(self.page.url)
        entries: Dict[str, ScannedEntry] = {}
        occurrences: Dict[Tuple[str, str], int] = {}
        seen_keys: set[str] = set()
        stable_bottom_rounds = 0

        for _ in range(self.MAX_SCAN_STEPS):
            self._check_stop()
            raw_rows = self._read_raw_rows(container)
            batch = self._entries_from_rows(raw_rows, current_url, occurrences, seen_keys)
            before = len(entries)
            for entry in batch:
                entries.setdefault(entry.identity, entry)
            state = self._read_scroll_state(container)
            at_bottom = (
                state["scrollHeight"] <= state["clientHeight"] + 2
                or state["scrollTop"] + state["clientHeight"] >= state["scrollHeight"] - 2
            )
            if at_bottom:
                if len(entries) == before:
                    stable_bottom_rounds += 1
                else:
                    stable_bottom_rounds = 0
                if stable_bottom_rounds >= 3:
                    break
            else:
                stable_bottom_rounds = 0

            step = max(200, int(state["clientHeight"] * 0.65))
            target = min(
                state["scrollTop"] + step,
                max(state["scrollTop"], state["scrollHeight"] - state["clientHeight"]),
            )
            if target <= state["scrollTop"] + 1:
                self.page.wait_for_timeout(self.DOM_STABLE_INTERVAL_MS)
                continue
            self._set_scroll_top(container, target)
            self._wait_until_dom_stable(container)
        else:
            raise ListContainerNotFoundError("文档列表扫描超过最大步数")

        return FolderSnapshot.from_entries(path, list(entries.values()))


__all__ = ["DocumentListAdapter"]
