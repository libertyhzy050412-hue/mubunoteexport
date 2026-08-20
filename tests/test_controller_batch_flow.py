import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mubu_exporter import (
    BrowserController,
    ExportManifest,
    ExportReport,
)


class ControllerBatchFlowTests(unittest.TestCase):
    def test_run_batch_uses_scanner_manifest_runner_and_writes_two_artifacts(self):
        events = []
        controller = BrowserController(lambda event, payload: events.append((event, payload)))
        controller.context = object()
        fake_page = type("FakePage", (), {"url": "https://mubu.com/app"})()
        output_base = None
        scanner_calls = []
        runner_calls = []

        class FakeScanner:
            def __init__(self, page, stop_event, **kwargs):
                scanner_calls.append((page, stop_event, kwargs))

            def scan(self, root_url):
                scanner_calls.append(("scan", root_url))
                return ExportManifest([], folder_count=0, document_count=0, unknown_count=0)

        class FakeRunner:
            def __init__(self, page, context, stop_event, exporter, *args, **kwargs):
                runner_calls.append(("init", page, context, kwargs))

            def run(self, manifest, report_path):
                runner_calls.append(("run", manifest, report_path))
                report = ExportReport(
                    started_at="2026-08-21T00:00:00+08:00",
                    finished_at="2026-08-21T00:00:01+08:00",
                    scan_folders=manifest.folder_count,
                    scan_documents=manifest.document_count,
                    scan_unknown=manifest.unknown_count,
                    processed=0,
                    success=0,
                    failure=0,
                    retried=0,
                )
                report_path.write_text("{}", encoding="utf-8")
                return report

        with tempfile.TemporaryDirectory() as temp_dir:
            output_base = Path(temp_dir)
            with patch.object(controller, "_select_logged_in_page", return_value=fake_page), \
                patch("mubu_exporter.MubuDomReader") as reader_cls, \
                patch("mubu_exporter.LibraryScanner", FakeScanner), \
                patch("mubu_exporter.ExportRunner", FakeRunner), \
                patch("mubu_exporter.BatchTraversal") as legacy_batch:
                reader_cls.return_value.is_authenticated.return_value = True
                controller._run_batch(output_base)

            created = list(output_base.glob("mubu_export_*"))
            self.assertEqual(len(created), 1)
            self.assertTrue((created[0] / "manifest.json").exists())
            self.assertTrue((created[0] / "export_report.json").exists())

        self.assertEqual(scanner_calls[1], ("scan", "https://mubu.com/app"))
        self.assertEqual(runner_calls[1][0], "run")
        legacy_batch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
