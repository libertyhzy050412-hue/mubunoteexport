import json
import tempfile
import threading
import unittest
from pathlib import Path

from mubu_exporter import (
    EntryLocator,
    ExportManifest,
    ExportRunner,
    FolderPath,
    ManifestDocument,
    MarkdownExporter,
    NoteExtractionError,
    PageBlockedError,
    make_manifest_document_id,
)


class ExportReportTests(unittest.TestCase):
    @staticmethod
    def _manifest(title="重试笔记"):
        folder_locator = EntryLocator(
            "测试目录", "folder", data_id="folder-1", data_attr="data-id"
        )
        path = FolderPath(("测试目录",), (folder_locator,))
        document_locator = EntryLocator(
            title, "document", data_id="doc-1", data_attr="data-id"
        )
        document = ManifestDocument(
            id=make_manifest_document_id(path, document_locator),
            title=title,
            folder_parts=path.parts,
            folder_path=path,
            locator=document_locator,
            href=None,
        )
        return ExportManifest([document], folder_count=1, document_count=1, unknown_count=0)

    def test_retryable_failure_is_retried_once_and_report_is_written(self):
        class FlakyRunner(ExportRunner):
            def __init__(self, target, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.target = target
                self.calls = 0

            def export_document(self, document):
                self.calls += 1
                if self.calls == 1:
                    raise NoteExtractionError("临时 DOM 尚未稳定")
                self.target.write_text("已导出", encoding="utf-8")
                return self.target

        with tempfile.TemporaryDirectory() as temp_dir:
            target = Path(temp_dir) / "note.md"
            report_path = Path(temp_dir) / "export_report.json"
            runner = FlakyRunner(
                target,
                object(),
                None,
                threading.Event(),
                MarkdownExporter(Path(temp_dir) / "output"),
            )
            report = runner.run(self._manifest(), report_path)

            raw = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(runner.calls, 2)
            self.assertEqual(report.retried, 1)
            self.assertEqual(report.success, 1)
            self.assertEqual(report.failure, 0)
            self.assertEqual(raw["export"]["retried"], 1)
            self.assertEqual(raw["failures"], [])
            self.assertEqual(target.read_text(encoding="utf-8"), "已导出")

    def test_blocked_page_is_not_retried_and_failure_contains_no_body(self):
        class BlockedRunner(ExportRunner):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.calls = 0

            def export_document(self, _document):
                self.calls += 1
                raise PageBlockedError("页面被阻断")

        with tempfile.TemporaryDirectory() as temp_dir:
            report = BlockedRunner(
                object(),
                None,
                threading.Event(),
                MarkdownExporter(Path(temp_dir) / "output"),
            ).run(self._manifest())

        self.assertEqual(report.retried, 0)
        self.assertEqual(report.failure, 1)
        self.assertEqual(report.failures[0].attempts, 1)
        payload = report.to_dict()
        self.assertNotIn("body", json.dumps(payload, ensure_ascii=False))
        self.assertNotIn("页面被阻断", json.dumps(payload, ensure_ascii=False))

    def test_stop_returns_report_and_keeps_processed_count_at_zero(self):
        stop_event = threading.Event()
        stop_event.set()
        with tempfile.TemporaryDirectory() as temp_dir:
            report = ExportRunner(
                object(),
                None,
                stop_event,
                MarkdownExporter(Path(temp_dir) / "output"),
            ).run(self._manifest())

        self.assertTrue(report.stopped)
        self.assertEqual(report.processed, 0)
        self.assertEqual(report.success, 0)
        self.assertEqual(report.failure, 0)


if __name__ == "__main__":
    unittest.main()
