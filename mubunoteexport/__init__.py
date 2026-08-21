"""幕布导出器的职责化公共入口。"""

from .common import (
    EntryNotFoundError,
    ListContainerNotFoundError,
    LoginRequiredError,
    ManifestValidationError,
    MubuExporterError,
    NavigationStateUnchangedError,
    NoteExtractionError,
    PageBlockedError,
    StopRequested,
)
from .models import (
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
    read_manifest,
    validate_manifest,
    write_export_report,
    write_manifest,
)
from .browser.controller import BrowserController
from .browser.document_list_adapter import DocumentListAdapter
from .browser.folder_navigator import FolderNavigator
from .browser.library_scanner import LibraryScanner
from .browser.note_reader import MubuDomReader
from .export.markdown import MarkdownExporter, render_note_markdown
from .export.runner import ExportRunner


def __getattr__(name: str):
    if name == "main":
        from mubunoteexport.app import main

        return main
    raise AttributeError(name)


__all__ = [
    "BrowserController",
    "DocumentListAdapter",
    "EntryLocator",
    "EntryNotFoundError",
    "ExportFailure",
    "ExportManifest",
    "ExportReport",
    "ExportRunner",
    "FolderNavigator",
    "FolderPath",
    "FolderSnapshot",
    "LibraryScanner",
    "ListContainerNotFoundError",
    "LoginRequiredError",
    "ManifestValidationError",
    "ManifestDocument",
    "MubuExporterError",
    "MubuDomReader",
    "NavigationStateUnchangedError",
    "Note",
    "NoteExtractionError",
    "OutlineNode",
    "PageBlockedError",
    "ScannedEntry",
    "StopRequested",
    "main",
    "MarkdownExporter",
    "read_manifest",
    "render_note_markdown",
    "validate_manifest",
    "write_export_report",
    "write_manifest",
]
