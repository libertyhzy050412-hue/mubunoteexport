"""Markdown 渲染和安全写入。"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional, Sequence, Tuple

from ..common import (
    ManifestValidationError,
    clean_visible_text,
    safe_component,
    safe_source_url,
    yaml_quote,
)
from ..models import EntryLocator, Note, locator_identity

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



__all__ = ["MarkdownExporter", "render_note_markdown"]
