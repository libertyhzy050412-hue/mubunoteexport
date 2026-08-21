"""幕布笔记正文 DOM 读取器。"""

from __future__ import annotations

import json
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin

from ..common import (
    BLOCKED_UI_SELECTORS,
    LoginRequiredError,
    MubuExporterError,
    NoteExtractionError,
    PageBlockedError,
    StopRequested,
    clean_visible_text,
    is_app_route,
    is_blocked_text,
    is_document_route,
    normalize_level,
)
from ..models import Note, OutlineNode
from .runtime import PlaywrightError, PlaywrightTimeoutError

class MubuDomReader:
    """幕布页面 DOM 读取适配器。

    选择器是公开页面结构的启发式候选，不调用私有接口。幕布页面升级后，
    可能需要在这里补充新的 DOM 选择器；不能识别时程序会记录错误并跳过。
    """

    NODE_SELECTORS = (
        '[role="treeitem"]',
        "[data-node-id]",
        "[data-node]",
        "[data-outline-node]",
        "[data-level]",
        "[data-depth]",
        ".outline-item",
        '[class*="outline-item"]',
        '[class*="node-item"]',
        '[class*="node-content"]',
    )
    EDITOR_STRUCTURE_SELECTORS = (
        '[contenteditable="true"]',
        '[role="textbox"]',
        '[data-testid*="editor" i]',
        '[data-testid*="document-content" i]',
        '[class*="editor" i]',
        '[class*="outline" i]',
        '[class*="document-content" i]',
    )
    EDITOR_NODE_SELECTOR = ", ".join(NODE_SELECTORS)
    VIRTUAL_SCAN_MAX_STEPS = 2000
    VIRTUAL_STABLE_INTERVAL_MS = 80
    VIRTUAL_STABLE_ROUNDS = 2
    VIRTUAL_STABLE_TIMEOUT_SECONDS = 2.0

    def __init__(self, page: Any, stop_event: threading.Event):
        self.page = page
        self.stop_event = stop_event

    def check_stop(self) -> None:
        if self.stop_event.is_set():
            raise StopRequested("用户请求停止")

    def body_text(self) -> str:
        self.check_stop()
        try:
            return clean_visible_text(self.page.locator("body").inner_text(timeout=5000))
        except Exception as exc:
            raise MubuExporterError("无法读取当前页面文本") from exc

    def _has_visible_selector(self, selector: str) -> bool:
        try:
            locator = self.page.locator(selector)
            count = locator.count()
            for index in range(min(count, 20)):
                if locator.nth(index).is_visible():
                    return True
        except Exception:
            return False
        return False

    def has_blocked_ui(self) -> bool:
        """验证码判断必须有专用 UI 信号，不能只看正文关键词。"""

        for selector in BLOCKED_UI_SELECTORS:
            if self._has_visible_selector(selector):
                return True

        try:
            page_title = clean_visible_text(self.page.title()).casefold()
        except Exception:
            page_title = ""
        title_markers = ("captcha", "验证码", "人机验证", "安全验证", "challenge")
        if (
            page_title
            and any(marker.casefold() in page_title for marker in title_markers)
            and not is_document_route(str(self.page.url))
            and not is_app_route(str(self.page.url))
        ):
            return True

        try:
            return bool(
                self.page.evaluate(
                    """
                    () => {
                      const markers = [
                        '验证码', '人机验证', '安全验证', 'captcha',
                        'challenge', '请完成验证'
                      ];
                      const visible = (el) => {
                        const style = window.getComputedStyle(el);
                        const rect = el.getBoundingClientRect();
                        return style.display !== 'none' && style.visibility !== 'hidden' &&
                          rect.width > 0 && rect.height > 0;
                      };
                      const candidates = document.querySelectorAll(
                        '[role="dialog"], dialog, [class*="modal" i],
                         [class*="overlay" i], [class*="challenge" i],
                         [class*="verify" i]'
                      );
                      return Array.from(candidates).some((el) => {
                        if (!visible(el)) return false;
                        const text = (el.innerText || '').toLowerCase();
                        return markers.some(marker => text.includes(marker.toLowerCase()));
                      });
                    }
                    """
                )
            )
        except Exception:
            return False

    def ensure_not_blocked(self) -> None:
        if self.has_blocked_ui():
            raise PageBlockedError("检测到验证码、访问限制或安全验证，未尝试绕过")

    def has_editor_content(self) -> bool:
        for selector in self.NODE_SELECTORS:
            if self._has_visible_selector(selector):
                return True
        return self._has_visible_selector('[contenteditable="true"]')

    def has_editor_structure(self) -> bool:
        """只检查编辑器特有结构，避免把目录 treeitem 误判成正文。"""

        return any(
            self._has_visible_selector(selector)
            for selector in self.EDITOR_STRUCTURE_SELECTORS
        )

    @staticmethod
    def _find_editor_container_script() -> str:
        return r"""
        () => {
          const visible = (el) => {
            const style = window.getComputedStyle(el);
            const rect = el.getBoundingClientRect();
            return style.display !== 'none' && style.visibility !== 'hidden' &&
              rect.width > 0 && rect.height > 0;
          };
          const semantic = (el) => {
            const role = (el.getAttribute('role') || '').toLowerCase();
            const testid = (el.getAttribute('data-testid') || '').toLowerCase();
            const cls = String(el.className || '').toLowerCase();
            return role === 'main' || /editor|outline|document-content/.test(testid + ' ' + cls);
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
            document.querySelector('[contenteditable="true"]'),
            document.querySelector('[data-testid*="editor" i]'),
            document.querySelector('[class*="editor" i]'),
            ...Array.from(document.querySelectorAll('*'))
              .filter(el => semantic(el) || scrollable(el))
          ].filter(Boolean);
          const unique = Array.from(new Set(candidates));
          let best = null;
          let bestScore = -1;
          for (const el of unique) {
            if (!visible(el)) continue;
            const isScroll = scrollable(el);
            const isSemantic = semantic(el);
            if (!isScroll && !isSemantic) continue;
            const attrs = [
              el.className || '', el.getAttribute('data-testid') || '',
              el.getAttribute('aria-label') || ''
            ].join(' ').toLowerCase();
            let score = 0;
            if (isScroll) score += 100;
            if (isSemantic) score += 25;
            if (/editor|outline/.test(attrs)) score += 40;
            const rect = el.getBoundingClientRect();
            score += Math.min(20, Math.max(0, Math.round((rect.width * rect.height) / 50000)));
            if (score > bestScore) { best = el; bestScore = score; }
          }
          return best;
        }
        """

    def _find_editor_scroll_container(self) -> Any:
        try:
            handle = self.page.evaluate_handle(self._find_editor_container_script())
            if handle.as_element() is None:
                handle.dispose()
                return None
            return handle
        except Exception:
            return None

    @staticmethod
    def _editor_scroll_state_script() -> str:
        return """
        el => ({
          scrollTop: Number(el.scrollTop || 0),
          scrollHeight: Number(el.scrollHeight || 0),
          clientHeight: Number(el.clientHeight || 0)
        })
        """

    @staticmethod
    def _virtual_node_script() -> str:
        return f"""
        (container) => {{
          const selector = {json.dumps(MubuDomReader.EDITOR_NODE_SELECTOR)};
          const visible = (el) => {{
            const style = window.getComputedStyle(el);
            const rect = el.getBoundingClientRect();
            return style.display !== 'none' && style.visibility !== 'hidden' &&
              rect.width > 0 && rect.height > 0;
          }};
          let elements = Array.from(container.querySelectorAll(selector));
          const identified = elements.filter(el =>
            el.hasAttribute('data-node-id') || el.hasAttribute('data-id') ||
            el.hasAttribute('data-node') || el.hasAttribute('data-outline-node')
          );
          if (identified.length) elements = identified;
          const levelOf = (el) => {{
            const aria = el.getAttribute('aria-level');
            if (aria && /^\\d+$/.test(aria)) return Math.max(0, Number(aria) - 1);
            for (const attr of ['data-level', 'data-depth', 'data-indent']) {{
              const value = el.getAttribute(attr);
              if (value && /^\\d+$/.test(value)) return Number(value);
            }}
            return null;
          }};
          const imageUrlsOf = (el) => Array.from(el.querySelectorAll('img')).map(img => {{
            const srcset = img.getAttribute('srcset') || '';
            return img.currentSrc || img.getAttribute('data-src') ||
              img.getAttribute('src') || (srcset.split(',')[0] || '').trim().split(' ')[0] || '';
          }}).filter(Boolean);
          const positionOf = (el) => {{
            for (const attr of ['data-index', 'data-row-index', 'aria-posinset']) {{
              const value = el.getAttribute(attr);
              if (value && /^\\d+$/.test(value)) return Number(value);
            }}
            return null;
          }};
          return elements.filter(visible).map((el, index) => {{
            const identity = el.getAttribute('data-node-id') ||
              el.getAttribute('data-id') || el.getAttribute('data-node') ||
              el.getAttribute('data-outline-node') || '';
            return {{
              identity,
              text: (el.innerText || '').replace(/\\u00a0/g, ' ').trim(),
              level: levelOf(el),
              image_urls: imageUrlsOf(el),
              position: positionOf(el),
              local_index: index
            }};
          }});
        }}
        """

    def _read_editor_scroll_state(self, container: Any) -> Dict[str, int]:
        try:
            raw = self.page.evaluate(self._editor_scroll_state_script(), container) or {}
            return {
                key: int(raw.get(key) or 0)
                for key in ("scrollTop", "scrollHeight", "clientHeight")
            }
        except Exception as exc:
            raise NoteExtractionError("无法读取笔记编辑器滚动状态") from exc

    def _read_virtual_nodes(self, container: Any) -> List[Dict[str, Any]]:
        try:
            return self.page.evaluate(self._virtual_node_script(), container) or []
        except Exception as exc:
            raise NoteExtractionError("无法读取虚拟化笔记节点") from exc

    def _absolute_image_url(self, value: str) -> str:
        value = str(value or "").strip()
        if not value:
            return ""
        try:
            return urljoin(str(self.page.url), value)
        except Exception:
            return value

    def _absolute_image_urls(self, values: Any) -> List[str]:
        result: List[str] = []
        for value in values or []:
            absolute = self._absolute_image_url(str(value))
            if absolute and absolute not in result:
                result.append(absolute)
        return result

    def _set_editor_scroll_top(self, container: Any, top: int) -> None:
        try:
            self.page.evaluate(
                "([el, value]) => { el.scrollTop = value; el.dispatchEvent(new Event('scroll')); }",
                [container, max(0, int(top))],
            )
        except Exception as exc:
            raise NoteExtractionError("无法滚动笔记编辑器") from exc

    def _wait_editor_dom_stable(self, container: Any) -> None:
        deadline = time.monotonic() + self.VIRTUAL_STABLE_TIMEOUT_SECONDS
        previous: Optional[Tuple[Any, ...]] = None
        stable_rounds = 0
        while time.monotonic() < deadline:
            self.check_stop()
            state = self._read_editor_scroll_state(container)
            nodes = self._read_virtual_nodes(container)
            signature = tuple(
                (
                    str(node.get("identity") or ""),
                    clean_visible_text(str(node.get("text") or "")),
                    normalize_level(node.get("level"), None),
                )
                for node in nodes
            )
            current = (state["scrollHeight"], state["clientHeight"], signature)
            if current == previous:
                stable_rounds += 1
                if stable_rounds >= self.VIRTUAL_STABLE_ROUNDS:
                    return
            else:
                previous = current
                stable_rounds = 0
            self.page.wait_for_timeout(self.VIRTUAL_STABLE_INTERVAL_MS)

    def read_virtualized_outline(self) -> List[OutlineNode]:
        """逐屏读取长笔记，兼容 DOM 只保留当前约几十个节点的编辑器。"""

        self.check_stop()
        container_handle = self._find_editor_scroll_container()
        if container_handle is None:
            return []
        container = container_handle.as_element()
        if container is None:
            container_handle.dispose()
            return []
        try:
            state = self._read_editor_scroll_state(container)
            if state["clientHeight"] <= 0 or state["scrollHeight"] <= int(
                state["clientHeight"] * 1.5
            ):
                return []
            self._set_editor_scroll_top(container, 0)
            self._wait_editor_dom_stable(container)
            collected: Dict[str, OutlineNode] = {}
            stable_bottom_rounds = 0

            for _ in range(self.VIRTUAL_SCAN_MAX_STEPS):
                self.check_stop()
                raw_nodes = self._read_virtual_nodes(container)
                before = len(collected)
                for raw in raw_nodes:
                    text = clean_visible_text(str(raw.get("text") or ""))
                    images = self._absolute_image_urls(raw.get("image_urls"))
                    if not text and not images:
                        continue
                    identity = str(raw.get("identity") or "")
                    if not identity:
                        level = normalize_level(raw.get("level"), None)
                        fallback = f"{level}|{text}|{' '.join(images)}"
                        position = raw.get("position")
                        if position is not None:
                            identity = f"fallback:{fallback}|position:{position}"
                        else:
                            identity = f"fallback:{fallback}"
                    if identity in collected:
                        continue
                    collected[identity] = OutlineNode(
                        text=text,
                        level=normalize_level(raw.get("level"), None),
                        image_urls=list(dict.fromkeys(images)),
                    )

                state = self._read_editor_scroll_state(container)
                at_bottom = (
                    state["scrollHeight"] <= state["clientHeight"] + 2
                    or state["scrollTop"] + state["clientHeight"]
                    >= state["scrollHeight"] - 2
                )
                if at_bottom:
                    if len(collected) == before:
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
                    self.page.wait_for_timeout(self.VIRTUAL_STABLE_INTERVAL_MS)
                    continue
                self._set_editor_scroll_top(container, target)
                self._wait_editor_dom_stable(container)
            else:
                raise NoteExtractionError("长笔记虚拟节点扫描超过最大步数")
            return list(collected.values())
        finally:
            try:
                container_handle.dispose()
            except Exception:
                pass

    def wait_for_editor(self, timeout_seconds: float = 10.0) -> None:
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            self.check_stop()
            self.ensure_not_blocked()
            if self.has_editor_content():
                return
            self.page.wait_for_timeout(350)
        raise NoteExtractionError("等待笔记正文超时，当前页面结构可能无法识别")

    def is_authenticated(self) -> bool:
        self.ensure_not_blocked()
        text = self.body_text()
        has_my_docs = "我的文档" in text
        login_form_markers = ("登录/注册", "切换到密码登录", "输入手机号")
        has_authenticated_route = is_app_route(self.page.url) or is_document_route(self.page.url)
        return (has_my_docs or has_authenticated_route) and not any(
            marker in text for marker in login_form_markers
        )

    def _extract_title(self, title_hint: Optional[str]) -> str:
        if title_hint and clean_visible_text(title_hint):
            return clean_visible_text(title_hint)

        selectors = (
            'main h1, main h2, [role="main"] h1, [role="main"] h2',
            '[data-testid*="title"], [aria-label*="标题"]',
            "h1, h2",
        )
        generic = {"幕布", "我的文档", "登录", "欢迎使用幕布"}
        for selector in selectors:
            try:
                locator = self.page.locator(selector)
                for index in range(min(locator.count(), 20)):
                    item = locator.nth(index)
                    if not item.is_visible():
                        continue
                    text = clean_visible_text(item.inner_text(timeout=1500))
                    if text and text not in generic and len(text) <= 240:
                        return text.split("\n", 1)[0]
            except Exception:
                continue

        try:
            page_title = clean_visible_text(self.page.title())
        except Exception:
            page_title = ""
        for separator in (" - ", " | "):
            if separator in page_title:
                candidate = page_title.split(separator, 1)[0].strip()
                if candidate and candidate not in generic:
                    return candidate[:240]
        return page_title[:240] if page_title and page_title not in generic else "未命名笔记"

    @staticmethod
    def _records_script() -> str:
        # 只读取传入 selector 命中的 DOM 元素；不访问任何浏览器存储或输入值。
        return r"""
        (elements, selector) => {
          const visible = (el) => {
            const style = window.getComputedStyle(el);
            const rect = el.getBoundingClientRect();
            return style.display !== 'none' && style.visibility !== 'hidden' &&
              rect.width > 0 && rect.height > 0;
          };
          const directText = (root) => {
            const walk = (node) => {
              if (node.nodeType === Node.TEXT_NODE) return node.nodeValue || '';
              if (node.nodeType !== Node.ELEMENT_NODE) return '';
              if (node !== root && node.matches(selector)) return '';
              return Array.from(node.childNodes).map(walk).join(' ');
            };
            return walk(root).replace(/\u00a0/g, ' ').replace(/[ \t]+/g, ' ')
              .split('\n').map(x => x.trim()).filter(Boolean).join('\n');
          };
          const asLevel = (el) => {
            const aria = el.getAttribute('aria-level');
            if (aria && /^\d+$/.test(aria)) return Math.max(0, Number(aria) - 1);
            for (const attr of ['data-level', 'data-depth', 'data-indent']) {
              const value = el.getAttribute(attr);
              if (value && /^\d+$/.test(value)) return Number(value);
            }
            let parent = el.parentElement;
            let ancestors = 0;
            while (parent) {
              if (parent.matches(selector)) ancestors += 1;
              parent = parent.parentElement;
            }
            return ancestors > 0 ? ancestors - 1 : null;
          };
          return elements.filter(visible).map((el) => ({
            text: directText(el),
            level: asLevel(el),
            image_urls: Array.from(el.querySelectorAll('img'))
              .map(img => img.currentSrc || img.getAttribute('data-src') ||
                img.getAttribute('src') || '')
              .filter(Boolean),
            class_name: String(el.className || ''),
            role: el.getAttribute('role') || '',
            explicit_level: Boolean(el.getAttribute('aria-level') ||
              el.getAttribute('data-level') || el.getAttribute('data-depth') ||
              el.getAttribute('data-indent')),
          }));
        }
        """

    def _read_records(self, selector: str) -> List[Dict[str, Any]]:
        try:
            raw = self.page.locator(selector).evaluate_all(
                self._records_script(), selector
            )
        except Exception:
            return []
        result: List[Dict[str, Any]] = []
        for item in raw or []:
            text = clean_visible_text(str(item.get("text") or ""))
            images = self._absolute_image_urls(item.get("image_urls"))
            if not text and not images:
                continue
            if len(text) > 20000:
                text = text[:20000].rstrip() + "…"
            level = normalize_level(item.get("level"), None)
            result.append(
                {
                    "text": text,
                    "level": level,
                    "image_urls": images,
                    "explicit_level": bool(item.get("explicit_level")),
                }
            )
        return result

    def _read_contenteditable(self) -> List[OutlineNode]:
        script = r"""
        (elements) => {
          const visible = (el) => {
            const style = window.getComputedStyle(el);
            const rect = el.getBoundingClientRect();
            return style.display !== 'none' && style.visibility !== 'hidden' &&
              rect.width > 0 && rect.height > 0;
          };
          return elements.filter(visible).map((el) => ({
            text: el.innerText || '',
            image_urls: Array.from(el.querySelectorAll('img'))
              .map(img => img.currentSrc || img.getAttribute('data-src') ||
                img.getAttribute('src') || '').filter(Boolean),
            nested: el.querySelectorAll('[contenteditable="true"]').length,
          }));
        }
        """
        try:
            raw = self.page.locator('[contenteditable="true"]').evaluate_all(script)
        except Exception:
            return []
        if not raw:
            return []
        leaves = [item for item in raw if not item.get("nested")]
        chosen = leaves or [max(raw, key=lambda item: len(str(item.get("text") or "")))]
        nodes: List[OutlineNode] = []
        for item in chosen:
            text = str(item.get("text") or "")
            for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
                raw_line = line.replace("\u00a0", " ")
                stripped = raw_line.strip()
                if not stripped:
                    continue
                leading = len(raw_line) - len(raw_line.lstrip(" \t"))
                level = max(0, leading // 2) if leading else None
                nodes.append(OutlineNode(stripped, level, []))
            if item.get("image_urls"):
                if nodes:
                    nodes[-1].image_urls.extend(
                        self._absolute_image_urls(item["image_urls"])
                    )
                else:
                    nodes.extend(
                        OutlineNode("", None, [url])
                        for url in self._absolute_image_urls(item["image_urls"])
                    )
        return nodes

    def read_current_note(self, title_hint: Optional[str] = None) -> Note:
        self.wait_for_editor()
        title = self._extract_title(title_hint)
        nodes: List[OutlineNode] = []

        virtualized_nodes = self.read_virtualized_outline()
        if virtualized_nodes:
            nodes = virtualized_nodes

        for selector in self.NODE_SELECTORS:
            if nodes:
                break
            records = self._read_records(selector)
            meaningful = [item for item in records if item["text"] or item["image_urls"]]
            if not meaningful:
                continue
            # 优先选择能返回多个独立节点或有明确层级的 DOM 结构。
            if len(meaningful) >= 2 or any(item["explicit_level"] for item in meaningful):
                nodes = [
                    OutlineNode(item["text"], item["level"], item["image_urls"])
                    for item in meaningful
                ]
                break

        if not nodes:
            nodes = self._read_contenteditable()

        if not nodes:
            # 最后只读取正文容器的可见文本，不读取整个页面，避免把导航和登录 UI 导出。
            for selector in ('main', '[role="main"]', "article", ".editor"):
                try:
                    locator = self.page.locator(selector)
                    for index in range(min(locator.count(), 5)):
                        item = locator.nth(index)
                        if not item.is_visible():
                            continue
                        text = clean_visible_text(item.inner_text(timeout=2500))
                        if text and len(text) > len(title):
                            nodes = [OutlineNode(line, None, []) for line in text.split("\n")]
                            break
                except Exception:
                    continue
                if nodes:
                    break

        if not nodes:
            raise NoteExtractionError("未识别到笔记正文，已跳过该笔记")
        return Note(title=title, source_url=self.page.url, nodes=nodes)


__all__ = ["MubuDomReader"]
