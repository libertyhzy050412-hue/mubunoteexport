import threading
import unittest

from mubu_exporter import DocumentListAdapter, FolderPath


class DocumentListAdapterTests(unittest.TestCase):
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
        cls.page = cls.browser.new_page(viewport={"width": 900, "height": 700})

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, "browser"):
            cls.browser.close()
        if hasattr(cls, "playwright"):
            cls.playwright.stop()

    def _fast_adapter(self):
        adapter = DocumentListAdapter(self.page, threading.Event())
        # 测试只验证扫描逻辑，不需要等待真实网络页面的渲染节奏。
        adapter.DOM_STABLE_INTERVAL_MS = 5
        adapter.DOM_STABLE_TIMEOUT_SECONDS = 0.5
        return adapter

    def test_scans_500_virtual_rows_without_scrolling_sidebars(self):
        self.page.set_content(
            """
            <style>
              body { margin: 0; }
              aside { height: 160px; overflow-y: auto; }
              .item { height: 24px; }
              .documents-list {
                position: relative;
                height: 240px;
                overflow-y: auto;
                border: 1px solid #ccc;
              }
              .spacer { position: relative; width: 100%; }
              .document-item {
                position: absolute;
                left: 0;
                right: 0;
                height: 28px;
              }
            </style>
            <aside>
              <div class="item" data-id="sidebar-1">侧栏入口 1</div>
              <div class="item" data-id="sidebar-2">侧栏入口 2</div>
            </aside>
            <main>
              <div class="documents-list" data-testid="document-list">
                <div class="spacer"></div>
              </div>
            </main>
            <script>
              const total = 500;
              const rowHeight = 28;
              const list = document.querySelector('.documents-list');
              const spacer = document.querySelector('.spacer');
              spacer.style.height = `${total * rowHeight}px`;
              function renderRows() {
                const first = Math.max(0, Math.floor(list.scrollTop / rowHeight) - 2);
                const last = Math.min(total, first + 34);
                spacer.replaceChildren();
                for (let index = first; index < last; index += 1) {
                  const row = document.createElement('div');
                  row.className = 'document-item';
                  row.dataset.id = `doc-${index}`;
                  row.dataset.type = 'document';
                  row.dataset.index = String(index);
                  row.style.top = `${index * rowHeight}px`;
                  row.textContent = `笔记 ${index}`;
                  spacer.appendChild(row);
                }
              }
              list.addEventListener('scroll', renderRows);
              renderRows();
            </script>
            """
        )
        adapter = self._fast_adapter()

        snapshot = adapter.scan_current_folder(
            FolderPath(), current_url="https://mubu.com/app"
        )

        self.assertEqual(len(snapshot.entries), 500)
        self.assertEqual(snapshot.entries[0].name, "笔记 0")
        self.assertEqual(snapshot.entries[-1].name, "笔记 499")
        self.assertTrue(all(entry.kind == "document" for entry in snapshot.entries))
        self.assertNotIn("侧栏入口 1", {entry.name for entry in snapshot.entries})
        self.assertEqual(len({entry.identity for entry in snapshot.entries}), 500)

    def test_classifies_folders_documents_and_unknown_rows_in_scoped_list(self):
        self.page.set_content(
            """
            <style>
              .documents-list { height: 220px; overflow-y: auto; }
              .row { height: 32px; }
            </style>
            <aside><div class="item" data-id="noise">侧栏噪声</div></aside>
            <main>
              <div class="documents-list" data-testid="document-list">
                <div class="row folder-item" data-folder-id="folder-1" data-type="folder">
                  Unity入门
                </div>
                <a class="row document-item" data-document-id="doc-1" href="/doc/doc-1">
                  Scene场景
                </a>
                <div class="row" data-id="separator-1" data-type="separator">分隔线</div>
                <div class="row document-item" data-id="doc-2">无链接笔记</div>
              </div>
            </main>
            """
        )
        adapter = self._fast_adapter()

        snapshot = adapter.scan_current_folder(
            FolderPath(), current_url="https://mubu.com/app"
        )
        by_name = {entry.name: entry for entry in snapshot.entries}

        self.assertEqual(by_name["Unity入门"].kind, "folder")
        self.assertEqual(by_name["Scene场景"].kind, "document")
        self.assertEqual(by_name["无链接笔记"].kind, "document")
        self.assertEqual(by_name["分隔线"].kind, "unknown")
        self.assertNotIn("侧栏噪声", by_name)
        self.assertEqual(by_name["Scene场景"].locator.href, "https://mubu.com/doc/doc-1")
        self.assertIsNone(by_name["无链接笔记"].locator.href)


if __name__ == "__main__":
    unittest.main()
