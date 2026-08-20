"""幕布笔记本地导出工具（MVP）。

本程序只通过 Playwright 读取已经登录的幕布页面 DOM、链接和可见文本。
它不调用幕布后端接口，不读取浏览器存储，不接触登录表单值，也不会在幕布中执行编辑、移动或删除操作。
"""

from __future__ import annotations

import json
import logging
import queue
import re
import threading
import time
import tkinter as tk
from dataclasses import dataclass, field
from datetime import datetime
from html import unescape
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import urljoin, urlsplit, urlunsplit

try:
    from playwright.sync_api import Error as PlaywrightError
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
    from playwright.sync_api import sync_playwright
except ImportError:  # 让界面可以显示安装提示；单元测试仍可运行纯函数。
    PlaywrightError = Exception  # type: ignore[assignment,misc]
    PlaywrightTimeoutError = TimeoutError  # type: ignore[assignment,misc]
    sync_playwright = None  # type: ignore[assignment]


APP_DIR = Path(__file__).resolve().parent
DEFAULT_EXPORT_BASE = APP_DIR / "exports"
LOG_DIR = APP_DIR / "logs"
MUBU_HOME_URL = "https://mubu.com/"

INVALID_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
MULTISPACE = re.compile(r"[ \t]+")
BLOCKED_MARKERS = (
    "验证码",
    "人机验证",
    "安全验证",
    "captcha",
    "访问受限",
    "操作频繁",
    "请求过于频繁",
    "登录限制",
    "异常访问",
    "请完成验证",
)
NAV_NAMES = {
    "我的文档",
    "最近编辑",
    "星标",
    "回收站",
    "模板",
    "设置",
    "帮助",
    "登录",
    "登录/注册",
    "新建",
    "新建文档",
    "新建文件夹",
}
RESERVED_WINDOWS_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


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


class MubuExporterError(Exception):
    """可预期的页面读取或导出错误。"""


class LoginRequiredError(MubuExporterError):
    pass


class PageBlockedError(MubuExporterError):
    pass


class NoteExtractionError(MubuExporterError):
    pass


class StopRequested(MubuExporterError):
    pass


def clean_visible_text(value: str) -> str:
    """清理 DOM 可见文本，不改变主要文字内容。"""

    value = unescape(value or "")
    value = value.replace("\u00a0", " ").replace("\u200b", "")
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    lines = [MULTISPACE.sub(" ", line).strip() for line in value.split("\n")]
    return "\n".join(line for line in lines if line)


def safe_component(value: str, default: str = "未命名") -> str:
    """生成 Windows 可用的文件名或目录名。"""

    value = clean_visible_text(value).replace("\n", " ").strip()
    value = INVALID_FILENAME_CHARS.sub("_", value)
    value = value.rstrip(" .")
    if not value or value in {".", ".."}:
        value = default
    if value.upper().split(".", 1)[0] in RESERVED_WINDOWS_NAMES:
        value = f"_{value}"
    # Windows 路径过长会降低成功率，单个组件保留足够的可读长度。
    return value[:180].rstrip(" .") or default


def safe_source_url(url: str) -> str:
    """仅保留来源链接的页面部分，避免把查询参数带入 Markdown。"""

    try:
        parts = urlsplit(url)
        return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    except ValueError:
        return url


def route_path(url: str) -> str:
    """返回 URL 路径，不暴露查询参数或片段。"""

    try:
        return urlsplit(url).path.rstrip("/").casefold() or "/"
    except ValueError:
        return ""


def is_app_route(url: str) -> bool:
    path = route_path(url)
    return path == "/app" or path.startswith("/app/")


def is_document_route(url: str) -> bool:
    path = route_path(url)
    return path == "/doc" or path.startswith("/doc/") or path == "/document" or path.startswith("/document/")


def yaml_quote(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def is_blocked_text(text: str) -> bool:
    lowered = text.casefold()
    return any(marker.casefold() in lowered for marker in BLOCKED_MARKERS)


def normalize_level(value: Any, default: Optional[int] = None) -> Optional[int]:
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return max(parsed, 0)


@dataclass
class OutlineNode:
    text: str
    level: Optional[int] = None
    image_urls: List[str] = field(default_factory=list)


@dataclass
class Note:
    title: str
    source_url: str
    nodes: List[OutlineNode]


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


def render_note_markdown(note: Note, exported_at: Optional[datetime] = None) -> str:
    """把 DOM 读取到的主题节点降级为简单、可读的 Markdown。"""

    exported_at = exported_at or datetime.now().astimezone()
    title = clean_visible_text(note.title) or "未命名笔记"
    nodes = list(note.nodes)

    # 很多大纲编辑器会同时把文档名显示为第一根节点，避免重复输出。
    if nodes and clean_visible_text(nodes[0].text) == title:
        root = nodes.pop(0)
        if root.level is not None:
            for node in nodes:
                if node.level is not None:
                    node.level = max(0, node.level - root.level - 1)

    lines = [
        "---",
        f"source: {yaml_quote(safe_source_url(note.source_url))}",
        f"exported_at: {yaml_quote(exported_at.isoformat(timespec='seconds'))}",
        "---",
        "",
        f"# {title}",
        "",
    ]

    if not nodes:
        return "\n".join(lines).rstrip() + "\n"

    has_level_data = any(node.level is not None for node in nodes)
    for index, node in enumerate(nodes):
        text = clean_visible_text(node.text)
        images = [url.strip() for url in node.image_urls if url and url.strip()]
        image_markdown = [f"![图片]({url})" for url in images]
        if text:
            text = text.replace("\n", " ")
            if image_markdown:
                text = f"{text} {' '.join(image_markdown)}"
        elif image_markdown:
            text = " ".join(image_markdown)
        if not text:
            continue

        if not has_level_data:
            prefix = "- "
        else:
            level = max(node.level or 0, 0)
            prefix = ("  " * level) + "- "
        lines.append(prefix + text)

    return "\n".join(lines).rstrip() + "\n"


class MarkdownExporter:
    """只创建文件，不删除、不覆盖已经存在的文件。"""

    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self._directory_names: Dict[str, Dict[str, str]] = {}

    def _directory_component(self, parent: Path, original: str) -> str:
        parent_key = str(parent.resolve())
        by_original = self._directory_names.setdefault(parent_key, {})
        if original in by_original:
            return by_original[original]

        base = safe_component(original, default="未命名文件夹")
        used = set(by_original.values())
        candidate = base
        index = 2
        while candidate in used:
            candidate = f"{base} ({index})"
            index += 1
        by_original[original] = candidate
        return candidate

    def _open_unique_file(self, directory: Path, original_stem: str) -> Tuple[Path, Any]:
        base = safe_component(original_stem, default="未命名笔记")
        index = 1
        while True:
            suffix = "" if index == 1 else f" ({index})"
            candidate = directory / f"{base}{suffix}.md"
            try:
                return candidate, candidate.open("x", encoding="utf-8", newline="\n")
            except FileExistsError:
                index += 1

    def write_note(self, note: Note, folder_parts: Sequence[str]) -> Path:
        directory = self.root
        for part in folder_parts:
            component = self._directory_component(directory, part)
            directory = directory / component
            directory.mkdir(parents=True, exist_ok=True)

        output_path, stream = self._open_unique_file(directory, note.title)
        try:
            stream.write(render_note_markdown(note))
        finally:
            stream.close()
        return output_path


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


def _same_origin_url(current_url: str, href: str) -> Optional[str]:
    if not href or href.strip().lower().startswith(("javascript:", "mailto:", "data:")):
        return None
    try:
        absolute = urljoin(current_url, href.strip())
        current = urlsplit(current_url)
        target = urlsplit(absolute)
        if target.scheme not in {"http", "https"}:
            return None
        if target.netloc != current.netloc:
            return None
        return urlunsplit((target.scheme, target.netloc, target.path, target.query, ""))
    except ValueError:
        return None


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

    def ensure_not_blocked(self) -> None:
        text = self.body_text()
        if is_blocked_text(text):
            raise PageBlockedError("检测到验证码、访问限制或安全验证，未尝试绕过")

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

    def has_editor_content(self) -> bool:
        for selector in self.NODE_SELECTORS:
            if self._has_visible_selector(selector):
                return True
        return self._has_visible_selector('[contenteditable="true"]')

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
              .map(img => img.getAttribute('src') || '')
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
            images = [str(url).strip() for url in item.get("image_urls") or [] if str(url).strip()]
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
              .map(img => img.getAttribute('src') || '').filter(Boolean),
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
                    nodes[-1].image_urls.extend(str(u) for u in item["image_urls"] if u)
                else:
                    nodes.extend(
                        OutlineNode("", None, [str(u)])
                        for u in item["image_urls"]
                        if u
                    )
        return nodes

    def read_current_note(self, title_hint: Optional[str] = None) -> Note:
        self.wait_for_editor()
        title = self._extract_title(title_hint)
        nodes: List[OutlineNode] = []

        for selector in self.NODE_SELECTORS:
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


class MubuListReader:
    """从“我的文档”当前列表的可见 DOM 中收集文件夹和笔记入口。"""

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
        if self.stop_event.is_set():
            raise StopRequested("用户请求停止")
        try:
            self.page.mouse.wheel(0, 1200)
            self.page.locator("body").evaluate(
                """body => { const all=[body, ...body.querySelectorAll('*')];
                for (const el of all) { if (el.scrollHeight > el.clientHeight + 80)
                el.scrollTop = el.scrollHeight; } }"""
            )
        except Exception:
            pass
        self.page.wait_for_timeout(250)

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
    """只发现链接和文件夹结构，不读取笔记正文。"""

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
    """在遍历文件夹时立即按单篇逻辑打开、读取并保存每篇笔记。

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
                reader = MubuDomReader(page, self.stop_event)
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
                if MubuDomReader(page, self.stop_event).has_editor_content():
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
        reader = MubuDomReader(page, self.stop_event)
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
        reader = MubuDomReader(page, self.stop_event)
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
        reader = MubuDomReader(page, self.stop_event)
        if not reader.is_authenticated():
            raise LoginRequiredError("请先在打开的幕布窗口手动登录")
        output_dir = make_run_directory(base)
        self._emit("output", path=str(output_dir))
        discovery = DiscoveryEngine(
            page,
            self.stop_event,
            lambda level, message: self._log(level, message),
        )
        self._emit("progress", current=0, total=0, success=0, failure=0, message="正在扫描“我的文档”…")
        root_url = discovery.open_my_documents()
        exporter = MarkdownExporter(output_dir)
        traversal = BatchTraversal(
            page,
            self.context,
            self.stop_event,
            exporter,
            lambda current, total, success, failure, message: self._emit(
                "progress",
                current=current,
                total=total,
                success=success,
                failure=failure,
                message=message,
            ),
            lambda level, message: self._log(level, message),
        )
        processed, success, failure = traversal.run(root_url)
        if self.stop_event.is_set():
            raise StopRequested("用户已停止导出")
        if processed == 0:
            raise MubuExporterError("没有识别到可导出的笔记")
        self._log("info", f"批量导出完成，共处理 {processed} 篇，成功 {success} 篇，失败 {failure} 篇")
        total = processed
        self._emit(
            "progress",
            current=total,
            total=total,
            success=success,
            failure=failure,
            message="批量导出完成",
        )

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


def main() -> None:
    root = tk.Tk()
    try:
        ttk.Style(root).theme_use("clam")
    except tk.TclError:
        pass
    ExporterApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
