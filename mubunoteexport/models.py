"""V2 的数据模型、Manifest 序列化和报告落盘。"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .common import (
    MAX_FOLDER_DEPTH,
    ManifestValidationError,
    clean_visible_text,
    safe_source_url,
)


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
        if tuple(document.folder_parts) != tuple(document.folder_path.parts):
            raise ManifestValidationError("folder_parts 与 folder_path.parts 不一致")
        if len(document.folder_path.locators) != len(document.folder_parts):
            raise ManifestValidationError("folder_path locators 与目录层级不一致")
        if len(document.folder_parts) > MAX_FOLDER_DEPTH:
            raise ManifestValidationError("Manifest 中存在超过最大层级的目录")
        if any(not part.strip() or "\x00" in part for part in document.folder_parts):
            raise ManifestValidationError("Manifest 中存在非法目录名称")
        if not _locator_is_usable(document.locator):
            raise ManifestValidationError("Manifest 文档缺少可定位入口")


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


__all__ = [
    "EntryLocator",
    "ExportFailure",
    "ExportManifest",
    "ExportReport",
    "FolderPath",
    "FolderSnapshot",
    "MANIFEST_SCHEMA_VERSION",
    "ManifestDocument",
    "Note",
    "OutlineNode",
    "ScannedEntry",
    "entry_locator_to_dict",
    "folder_path_to_dict",
    "locator_identity",
    "make_manifest_document_id",
    "manifest_from_dict",
    "manifest_to_dict",
    "read_manifest",
    "snapshot_fingerprint",
    "validate_manifest",
    "write_export_report",
    "write_manifest",
]
