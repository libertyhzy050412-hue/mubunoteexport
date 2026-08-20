"""幕布笔记本地导出工具（MVP）。

本程序只通过 Playwright 读取已经登录的幕布页面 DOM、链接和可见文本。
它不调用幕布后端接口，不读取浏览器存储，不接触登录表单值，也不会在幕布中执行编辑、移动或删除操作。
"""

from __future__ import annotations

import json
import hashlib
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
BLOCKED_UI_SELECTORS = (
    'iframe[src*="captcha" i]',
    'iframe[src*="verify" i]',
    '[id*="captcha" i]',
    '[class*="captcha" i]',
    '[data-testid*="captcha" i]',
    '[id*="challenge" i]',
    '[class*="challenge" i]',
    '[data-testid*="challenge" i]',
    '[class*="security-check" i]',
    '[data-testid*="security-check" i]',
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
MAX_FOLDER_DEPTH = 64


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


class ListContainerNotFoundError(MubuExporterError):
    pass


class NavigationStateUnchangedError(MubuExporterError):
    pass


class EntryNotFoundError(MubuExporterError):
    pass


class ManifestValidationError(MubuExporterError):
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


@dataclass(frozen=True)
class EntryLocator:
    """用于在重新扫描后的 DOM 中定位同一个目录或笔记入口。"""

    name: str
    kind: str
    href: Optional[str] = None
    data_id: Optional[str] = None
    data_attr: Optional[str] = None
    occurrence: int = 0
    row_index: Optional[int] = None
    class_name: str = ""


@dataclass(frozen=True)
class FolderPath:
    """从“我的文档”根目录到当前目录的名称和入口点击链。"""

    parts: Tuple[str, ...] = tuple()
    locators: Tuple[EntryLocator, ...] = tuple()

    def child(self, entry: "ScannedEntry") -> "FolderPath":
        return FolderPath(
            parts=self.parts + (entry.name,),
            locators=self.locators + (entry.locator,),
        )


@dataclass(frozen=True)
class ScannedEntry:
    name: str
    kind: str
    locator: EntryLocator
    identity: str


@dataclass
class FolderSnapshot:
    path: FolderPath
    entries: List[ScannedEntry]
    fingerprint: str

    @classmethod
    def from_entries(
        cls,
        path: FolderPath,
        entries: Sequence[ScannedEntry],
    ) -> "FolderSnapshot":
        copied = list(entries)
        return cls(path=path, entries=copied, fingerprint=snapshot_fingerprint(copied))


@dataclass
class ManifestDocument:
    id: str
    title: str
    folder_parts: Tuple[str, ...]
    folder_path: FolderPath
    locator: EntryLocator
    href: Optional[str]
    status: str = "pending"


@dataclass
class ExportManifest:
    documents: List[ManifestDocument]
    folder_count: int
    document_count: int
    unknown_count: int


@dataclass
class ExportFailure:
    document_id: str
    title: str
    folder_parts: Tuple[str, ...]
    error_type: str
    attempts: int


@dataclass
class ExportReport:
    started_at: str
    finished_at: str
    scan_folders: int
    scan_documents: int
    scan_unknown: int
    processed: int
    success: int
    failure: int
    retried: int
    failures: List[ExportFailure] = field(default_factory=list)
    stopped: bool = False

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "scan": {
                "folders": self.scan_folders,
                "documents": self.scan_documents,
                "unknown": self.scan_unknown,
            },
            "export": {
                "processed": self.processed,
                "success": self.success,
                "failure": self.failure,
                "retried": self.retried,
            },
            "failures": [
                {
                    "id": item.document_id,
                    "title": item.title,
                    "folder_parts": list(item.folder_parts),
                    "error_type": item.error_type,
                    "attempts": item.attempts,
                }
                for item in self.failures
            ],
        }
        if self.stopped:
            payload["stopped"] = True
        return payload

    def __iter__(self):
        """兼容旧调用方的 processed, success, failure 解包方式。"""

        return iter((self.processed, self.success, self.failure))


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


def locator_identity(locator: EntryLocator) -> str:
    """按稳定性优先级生成入口 identity，不依赖当前 DOM 行号。"""

    if locator.href:
        return f"href:{locator.href}"
    if locator.data_attr and locator.data_id:
        return f"{locator.data_attr}:{locator.data_id}"
    if locator.data_id:
        return f"data-id:{locator.data_id}"
    return f"{locator.kind}:{locator.name}:{max(locator.occurrence, 0)}"


def snapshot_fingerprint(entries: Iterable[ScannedEntry]) -> str:
    """只根据当前目录入口 identity 计算状态指纹，不使用 URL。"""

    payload = "\n".join(sorted(entry.identity for entry in entries))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def make_manifest_document_id(
    folder_path: FolderPath,
    locator: EntryLocator,
) -> str:
    """生成不包含正文和浏览器存储的稳定 Manifest 文档 ID。"""

    path_identity = "\x1f".join(locator_identity(item) for item in folder_path.locators)
    payload = f"{path_identity}\n{locator_identity(locator)}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _locator_is_usable(locator: EntryLocator) -> bool:
    return bool(
        locator.href
        or (locator.data_attr and locator.data_id)
        or locator.name.strip()
    )


def validate_manifest(manifest: ExportManifest) -> None:
    """在正文导出前验证 Manifest 的基本完整性。"""

    if (
        not isinstance(manifest.folder_count, int)
        or not isinstance(manifest.document_count, int)
        or not isinstance(manifest.unknown_count, int)
    ):
        raise ManifestValidationError("Manifest 统计数量必须是整数")
    if (
        manifest.folder_count < 0
        or manifest.document_count < 0
        or manifest.unknown_count < 0
    ):
        raise ManifestValidationError("Manifest 统计数量不能为负数")
    if manifest.document_count != len(manifest.documents):
        raise ManifestValidationError("document_count 与 documents 长度不一致")

    seen_ids: set[str] = set()
    for document in manifest.documents:
        if not document.id or document.id in seen_ids:
            raise ManifestValidationError("Manifest 中存在重复或空 document id")
        seen_ids.add(document.id)
        if not document.title.strip():
            raise ManifestValidationError("Manifest 中存在空标题文档")
        if len(document.folder_parts) != len(document.folder_path.parts):
            raise ManifestValidationError("folder_parts 与 folder_path.parts 不一致")
        if len(document.folder_path.locators) != len(document.folder_parts):
            raise ManifestValidationError("folder_path locators 与目录层级不一致")
        if len(document.folder_parts) > MAX_FOLDER_DEPTH:
            raise ManifestValidationError("Manifest 中存在超过最大层级的目录")
        if any(not part.strip() or "\x00" in part for part in document.folder_parts):
            raise ManifestValidationError("Manifest 中存在非法目录名称")
        if not _locator_is_usable(document.locator):
            raise ManifestValidationError("Manifest 文档缺少可定位入口")
        if not (document.href or _locator_is_usable(document.locator)):
            raise ManifestValidationError("Manifest 文档既没有 href 也没有 locator")


MANIFEST_SCHEMA_VERSION = 2


def entry_locator_to_dict(locator: EntryLocator) -> Dict[str, Any]:
    return {
        "name": locator.name,
        "kind": locator.kind,
        "href": locator.href,
        "data_id": locator.data_id,
        "data_attr": locator.data_attr,
        "occurrence": locator.occurrence,
        "row_index": locator.row_index,
        "class_name": locator.class_name,
    }


def _entry_locator_from_dict(value: Any) -> EntryLocator:
    if not isinstance(value, dict):
        raise ManifestValidationError("Manifest locator 不是对象")
    name = value.get("name")
    kind = value.get("kind")
    if not isinstance(name, str) or not isinstance(kind, str):
        raise ManifestValidationError("Manifest locator 缺少 name 或 kind")
    occurrence = value.get("occurrence", 0)
    row_index = value.get("row_index")
    if not isinstance(occurrence, int) or (
        row_index is not None and not isinstance(row_index, int)
    ):
        raise ManifestValidationError("Manifest locator occurrence/row_index 无效")
    optional_strings = ("href", "data_id", "data_attr", "class_name")
    for key in optional_strings:
        item = value.get(key)
        if item is not None and not isinstance(item, str):
            raise ManifestValidationError(f"Manifest locator {key} 无效")
    return EntryLocator(
        name=name,
        kind=kind,
        href=value.get("href"),
        data_id=value.get("data_id"),
        data_attr=value.get("data_attr"),
        occurrence=occurrence,
        row_index=row_index,
        class_name=value.get("class_name") or "",
    )


def folder_path_to_dict(path: FolderPath) -> Dict[str, Any]:
    return {
        "parts": list(path.parts),
        "locators": [entry_locator_to_dict(locator) for locator in path.locators],
    }


def _folder_path_from_dict(value: Any) -> FolderPath:
    if not isinstance(value, dict):
        raise ManifestValidationError("Manifest folder_path 不是对象")
    parts = value.get("parts")
    locators = value.get("locators")
    if not isinstance(parts, list) or not all(isinstance(part, str) for part in parts):
        raise ManifestValidationError("Manifest folder_path.parts 无效")
    if not isinstance(locators, list):
        raise ManifestValidationError("Manifest folder_path.locators 无效")
    return FolderPath(
        parts=tuple(parts),
        locators=tuple(_entry_locator_from_dict(locator) for locator in locators),
    )


def manifest_to_dict(manifest: ExportManifest) -> Dict[str, Any]:
    """只序列化目录定位信息和统计，不序列化正文或浏览器隐私数据。"""

    validate_manifest(manifest)
    return {
        "version": MANIFEST_SCHEMA_VERSION,
        "folder_count": manifest.folder_count,
        "document_count": manifest.document_count,
        "unknown_count": manifest.unknown_count,
        "documents": [
            {
                "id": document.id,
                "title": document.title,
                "folder_parts": list(document.folder_parts),
                "folder_path": folder_path_to_dict(document.folder_path),
                "href": document.href,
                "locator": entry_locator_to_dict(document.locator),
                "status": document.status,
            }
            for document in manifest.documents
        ],
    }


def manifest_from_dict(value: Any) -> ExportManifest:
    if not isinstance(value, dict):
        raise ManifestValidationError("Manifest 根节点不是对象")
    version = value.get("version", MANIFEST_SCHEMA_VERSION)
    if version != MANIFEST_SCHEMA_VERSION:
        raise ManifestValidationError(f"不支持的 Manifest 版本：{version}")
    documents_value = value.get("documents")
    if not isinstance(documents_value, list):
        raise ManifestValidationError("Manifest documents 不是数组")

    documents: List[ManifestDocument] = []
    for item in documents_value:
        if not isinstance(item, dict):
            raise ManifestValidationError("Manifest 文档项不是对象")
        document_id = item.get("id")
        title = item.get("title")
        folder_parts = item.get("folder_parts")
        if not isinstance(document_id, str) or not isinstance(title, str):
            raise ManifestValidationError("Manifest 文档缺少 id 或 title")
        if not isinstance(folder_parts, list) or not all(
            isinstance(part, str) for part in folder_parts
        ):
            raise ManifestValidationError("Manifest folder_parts 无效")
        folder_path = _folder_path_from_dict(item.get("folder_path"))
        locator = _entry_locator_from_dict(item.get("locator"))
        href = item.get("href")
        status = item.get("status", "pending")
        if href is not None and not isinstance(href, str):
            raise ManifestValidationError("Manifest href 无效")
        if not isinstance(status, str):
            raise ManifestValidationError("Manifest status 无效")
        documents.append(
            ManifestDocument(
                id=document_id,
                title=title,
                folder_parts=tuple(folder_parts),
                folder_path=folder_path,
                locator=locator,
                href=href,
                status=status,
            )
        )

    manifest = ExportManifest(
        documents=documents,
        folder_count=value.get("folder_count", 0),
        document_count=value.get("document_count", len(documents)),
        unknown_count=value.get("unknown_count", 0),
    )
    validate_manifest(manifest)
    return manifest


def write_manifest(manifest: ExportManifest, path: Path) -> Path:
    """以 UTF-8 写出 Manifest；目标通常位于本次新的导出目录中。"""

    payload = json.dumps(
        manifest_to_dict(manifest),
        ensure_ascii=False,
        indent=2,
    ) + "\n"
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload, encoding="utf-8", newline="\n")
    return path


def read_manifest(path: Path) -> ExportManifest:
    path = Path(path)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ManifestValidationError(f"无法读取 Manifest：{path}") from exc
    return manifest_from_dict(payload)


def write_export_report(report: ExportReport, path: Path) -> Path:
    """写出不包含正文的导出统计和失败摘要。"""

    payload = json.dumps(report.to_dict(), ensure_ascii=False, indent=2) + "\n"
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload, encoding="utf-8", newline="\n")
    return path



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

    def _directory_component(
        self,
        parent: Path,
        original: str,
        stable_identity: Optional[str] = None,
    ) -> str:
        parent_key = str(parent.resolve())
        by_identity = self._directory_names.setdefault(parent_key, {})
        identity = stable_identity or f"name:{original}"
        if identity in by_identity:
            return by_identity[identity]

        base = safe_component(original, default="未命名文件夹")
        used = set(by_identity.values())
        candidate = base
        index = 2
        while candidate in used:
            candidate = f"{base} ({index})"
            index += 1
        by_identity[identity] = candidate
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

    def write_note(
        self,
        note: Note,
        folder_parts: Sequence[str],
        folder_locators: Optional[Sequence[EntryLocator]] = None,
    ) -> Path:
        if folder_locators is not None and len(folder_locators) != len(folder_parts):
            raise ManifestValidationError("folder_locators 与 folder_parts 长度不一致")
        directory = self.root
        for index, part in enumerate(folder_parts):
            stable_identity = None
            if folder_locators is not None:
                stable_identity = locator_identity(folder_locators[index])
            component = self._directory_component(directory, part, stable_identity)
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
    EDITOR_STRUCTURE_SELECTORS = (
        '[contenteditable="true"]',
        "[data-node-id]",
        "[data-node]",
        "[data-outline-node]",
        "[data-level]",
        "[data-depth]",
        ".outline-item",
        '[class*="outline-item"]',
        '[class*="node-content"]',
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
                    images = [
                        str(url).strip()
                        for url in raw.get("image_urls") or []
                        if str(url).strip()
                    ]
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
            const role = (el.getAttribute('role') || '').toLowerCase();
            const testid = (el.getAttribute('data-testid') || '').toLowerCase();
            const cls = String(el.className || '').toLowerCase();
            return role === 'main' || role === 'list' || role === 'tree' ||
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
          return best || document.scrollingElement || document.documentElement;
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
            href = _same_origin_url(current_url, str(raw.get("href") or ""))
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


class LibraryScanner:
    """只扫描目录结构并生成 Manifest，不读取笔记正文、不写导出文件。"""

    MAX_FOLDER_DEPTH = MAX_FOLDER_DEPTH
    MAX_STATES_PER_PATH = 3

    def __init__(
        self,
        page: Any,
        stop_event: threading.Event,
        root_url: Optional[str] = None,
        log: Optional[Callable[[str, str], None]] = None,
        progress: Optional[Callable[[str], None]] = None,
        navigator: Optional[FolderNavigator] = None,
    ):
        self.page = page
        self.stop_event = stop_event
        self.root_url = root_url
        self.log = log or (lambda _level, _message: None)
        self.progress = progress or (lambda _message: None)
        self.navigator = navigator or FolderNavigator(
            page,
            stop_event,
            root_url=root_url,
            log=self.log,
        )
        self.partial_manifest = ExportManifest([], folder_count=0, document_count=0, unknown_count=0)

    def _check_stop(self) -> None:
        if self.stop_event.is_set():
            raise StopRequested("用户请求停止")

    @staticmethod
    def _folder_path_key(path: FolderPath) -> str:
        return "\x1f".join(locator_identity(locator) for locator in path.locators)

    @classmethod
    def _folder_state_key(cls, path: FolderPath, fingerprint: str) -> str:
        return f"{cls._folder_path_key(path)}|{fingerprint}"

    def _notify(self, message: str) -> None:
        try:
            self.progress(message)
        except Exception:
            pass

    def _document_from_entry(
        self,
        folder_path: FolderPath,
        entry: ScannedEntry,
        href: Optional[str] = None,
    ) -> ManifestDocument:
        return ManifestDocument(
            id=make_manifest_document_id(folder_path, entry.locator),
            title=entry.name,
            folder_parts=tuple(folder_path.parts),
            folder_path=folder_path,
            locator=entry.locator,
            href=href if href is not None else entry.locator.href,
        )

    def scan(self, root_url: Optional[str] = None) -> ExportManifest:
        """BFS 扫描根目录到所有子目录，正文阶段由 ExportRunner 单独完成。"""

        self._check_stop()
        if root_url is not None:
            self.root_url = root_url
        self.navigator.root_url = self.root_url
        pending: List[FolderPath] = [FolderPath()]
        queued_paths = {self._folder_path_key(FolderPath())}
        seen_folder_states: set[str] = set()
        path_state_counts: Dict[str, int] = {}
        documents: List[ManifestDocument] = []
        document_ids: set[str] = set()
        folder_count = 0
        unknown_count = 0

        def sync_partial() -> None:
            self.partial_manifest = ExportManifest(
                documents=list(documents),
                folder_count=folder_count,
                document_count=len(documents),
                unknown_count=unknown_count,
            )

        sync_partial()

        while pending:
            self._check_stop()
            folder_path = pending.pop(0)
            label = "/".join(folder_path.parts) or "根目录"
            self._notify(f"正在扫描：{label}")
            self.log("info", f"扫描文件夹：{label}")
            try:
                snapshot = self.navigator.replay_path(folder_path)
            except StopRequested:
                raise
            except Exception as exc:
                if not folder_path.parts:
                    raise MubuExporterError("“我的文档”页面没有识别到文件夹或笔记入口") from exc
                self.log("error", f"跳过文件夹 {label}：{type(exc).__name__}")
                continue

            path_key = self._folder_path_key(folder_path)
            state_key = self._folder_state_key(folder_path, snapshot.fingerprint)
            path_state_counts[path_key] = path_state_counts.get(path_key, 0) + 1
            if state_key in seen_folder_states:
                self.log("error", f"检测到重复目录状态，已跳过：{label}")
                continue
            if path_state_counts[path_key] > self.MAX_STATES_PER_PATH:
                self.log("error", f"目录状态变化超过上限，已跳过：{label}")
                continue
            seen_folder_states.add(state_key)
            if not snapshot.entries:
                if not folder_path.parts:
                    raise MubuExporterError("“我的文档”页面没有识别到文件夹或笔记入口")
                self.log("error", f"文件夹没有识别到入口：{label}")
                continue

            for entry in snapshot.entries:
                self._check_stop()
                if entry.kind == "folder":
                    child_path = folder_path.child(entry)
                    if len(child_path.parts) > self.MAX_FOLDER_DEPTH:
                        self.log(
                            "error",
                            f"跳过文件夹 {safe_component(entry.name)}：超过最大目录层级 {self.MAX_FOLDER_DEPTH}",
                        )
                        continue
                    child_key = self._folder_path_key(child_path)
                    if child_key not in queued_paths:
                        queued_paths.add(child_key)
                        pending.append(child_path)
                        folder_count += 1
                        sync_partial()
                    continue

                if entry.kind == "document":
                    document = self._document_from_entry(folder_path, entry)
                    if document.id not in document_ids:
                        document_ids.add(document.id)
                        documents.append(document)
                        sync_partial()
                    continue

                unknown_count += 1
                sync_partial()
                try:
                    result_kind, child_snapshot, note_href = self.navigator.inspect_unknown(
                        entry,
                        snapshot,
                    )
                    if result_kind == "document":
                        document = self._document_from_entry(
                            folder_path,
                            entry,
                            href=note_href,
                        )
                        if document.id not in document_ids:
                            document_ids.add(document.id)
                            documents.append(document)
                            sync_partial()
                    elif result_kind == "folder" and child_snapshot is not None:
                        child_path = folder_path.child(entry)
                        if len(child_path.parts) > self.MAX_FOLDER_DEPTH:
                            self.log(
                                "error",
                                f"跳过文件夹 {safe_component(entry.name)}：超过最大目录层级 {self.MAX_FOLDER_DEPTH}",
                            )
                            continue
                        child_key = self._folder_path_key(child_path)
                        if child_key not in queued_paths:
                            queued_paths.add(child_key)
                            pending.append(child_path)
                            folder_count += 1
                            sync_partial()
                except StopRequested:
                    raise
                except Exception as exc:
                    self.log(
                        "error",
                        f"无法判断入口类型，已跳过 {safe_component(entry.name)}：{type(exc).__name__}",
                    )

        manifest = ExportManifest(
            documents=documents,
            folder_count=folder_count,
            document_count=len(documents),
            unknown_count=unknown_count,
        )
        self.partial_manifest = manifest
        validate_manifest(manifest)
        return manifest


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
        self._emit("progress", current=0, total=0, success=0, failure=0, message="正在扫描“我的文档”…")
        root_url = str(page.url)
        scanner = LibraryScanner(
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
        runner = ExportRunner(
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
