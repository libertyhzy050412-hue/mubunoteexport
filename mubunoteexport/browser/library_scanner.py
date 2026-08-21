"""仅扫描目录结构并生成 Manifest。"""

from __future__ import annotations

import threading
from typing import Any, Callable, Dict, List, Optional

from ..common import (
    MAX_FOLDER_DEPTH,
    MubuExporterError,
    StopRequested,
    safe_component,
)
from ..models import (
    ExportManifest,
    FolderPath,
    ManifestDocument,
    ScannedEntry,
    make_manifest_document_id,
    locator_identity,
    validate_manifest,
)
from .folder_navigator import FolderNavigator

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


__all__ = ["LibraryScanner"]
