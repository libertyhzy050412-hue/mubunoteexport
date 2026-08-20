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
    make_manifest_document_id,
)


class ExportRunnerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from playwright.sync_api import Error as PlaywrightError
            from playwright.sync_api import sync_playwright
        except ImportError:
            raise unittest.SkipTest("Playwright 未安装")
        cls.playwright = sync_playwright().start()
        try:
            cls.browser = cls.playwright.chromium.launch(headless=True)
        except PlaywrightError:
            cls.playwright.stop()
            raise unittest.SkipTest("Playwright Chromium 未安装")
        cls.context = cls.browser.new_context(viewport={"width": 900, "height": 700})
        cls.page = cls.context.new_page()

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, "browser"):
            cls.context.close()
            cls.browser.close()
        if hasattr(cls, "playwright"):
            cls.playwright.stop()

    def _runner(self, exporter):
        runner = ExportRunner(
            self.page,
            self.page.context,
            threading.Event(),
            exporter,
            root_url=None,
        )
        runner.navigator.list_adapter.DOM_STABLE_INTERVAL_MS = 5
        runner.navigator.list_adapter.DOM_STABLE_TIMEOUT_SECONDS = 0.5
        runner.navigator.NAVIGATION_TIMEOUT_SECONDS = 1.0
        runner.navigator.NAVIGATION_POLL_INTERVAL_MS = 5
        return runner

    @staticmethod
    def _document(folder_path, locator, title, href=None):
        return ManifestDocument(
            id=make_manifest_document_id(folder_path, locator),
            title=title,
            folder_parts=folder_path.parts,
            folder_path=folder_path,
            locator=locator,
            href=href,
        )

    def test_no_href_document_replays_folder_path_and_writes_nested_directory(self):
        self.page.set_content(
            """
            <style>
              .documents-list { height: 180px; overflow-y: auto; }
              .row { height: 30px; }
            </style>
            <nav><button id="root-button">我的文档</button></nav>
            <main><div class="documents-list" data-testid="document-list"></div></main>
            <script>
            (() => {
              let state = 'root';
              const main = document.querySelector('main');
              function render() {
                if (state === 'note') {
                  main.innerHTML = '<section class="editor"><h1>Scene场景</h1>' +
                    '<div data-node-id="root">内容节点</div></section>';
                  return;
                }
                main.innerHTML = '<div class="documents-list" data-testid="document-list"></div>';
                const list = main.querySelector('.documents-list');
                const row = document.createElement('div');
                row.className = state === 'root' ? 'row folder-item' : 'row document-item';
                row.dataset.id = state === 'root' ? 'folder-1' : 'doc-1';
                row.dataset.type = state === 'root' ? 'folder' : 'document';
                row.textContent = state === 'root' ? 'Unity入门' : 'Scene场景';
                row.addEventListener('click', () => {
                  state = state === 'root' ? 'folder' : 'note';
                  render();
                });
                list.appendChild(row);
              }
              document.querySelector('#root-button').addEventListener('click', () => {
                state = 'root';
                render();
              });
              render();
            })();
            </script>
            """
        )
        folder_locator = EntryLocator(
            "Unity入门", "folder", data_id="folder-1", data_attr="data-id"
        )
        folder_path = FolderPath(("Unity入门",), (folder_locator,))
        document_locator = EntryLocator(
            "Scene场景", "document", data_id="doc-1", data_attr="data-id"
        )
        document = self._document(folder_path, document_locator, "Scene场景")

        with tempfile.TemporaryDirectory() as temp_dir:
            runner = self._runner(MarkdownExporter(Path(temp_dir)))
            output = runner.export_document(document)
            expected = Path(temp_dir) / "Unity入门" / "Scene场景.md"

            self.assertEqual(output, expected)
            self.assertTrue(expected.exists())
            self.assertIn("内容节点", expected.read_text(encoding="utf-8"))

    def test_href_document_uses_separate_note_page_and_keeps_list_page_untouched(self):
        self.page.set_content("<main>目录页面</main>")
        folder_locator = EntryLocator(
            "Unity入门", "folder", data_id="folder-1", data_attr="data-id"
        )
        folder_path = FolderPath(("Unity入门",), (folder_locator,))
        document_locator = EntryLocator(
            "Href笔记", "document", href="https://mubu.com/doc/href-1"
        )
        document = self._document(
            folder_path,
            document_locator,
            "Href笔记",
            href="https://mubu.com/doc/href-1",
        )

        with tempfile.TemporaryDirectory() as temp_dir:
            runner = self._runner(MarkdownExporter(Path(temp_dir)))
            runner._navigate_note_page = lambda note_page, _href: note_page.set_content(
                '<main><h1>Href笔记</h1><div data-node-id="root">独立标签页内容</div></main>'
            )
            output = runner.export_document(document)

            self.assertEqual(output.relative_to(Path(temp_dir)), Path("Unity入门/Href笔记.md"))
            self.assertEqual(self.page.locator("main").inner_text(), "目录页面")
            self.assertIn("独立标签页内容", output.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
