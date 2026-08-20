import threading
import unittest

from mubu_exporter import LibraryScanner


class LibraryScannerTests(unittest.TestCase):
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

    def _scanner(self, timeout=1.0):
        scanner = LibraryScanner(
            self.page,
            threading.Event(),
            root_url=None,
        )
        scanner.navigator.list_adapter.DOM_STABLE_INTERVAL_MS = 5
        scanner.navigator.list_adapter.DOM_STABLE_TIMEOUT_SECONDS = 0.5
        scanner.navigator.NAVIGATION_TIMEOUT_SECONDS = timeout
        scanner.navigator.NAVIGATION_POLL_INTERVAL_MS = 5
        return scanner

    def test_scans_all_nested_folders_into_manifest_without_writing_notes(self):
        self.page.set_content(
            """
            <style>
              .documents-list { height: 220px; overflow-y: auto; }
              .row { height: 30px; }
            </style>
            <nav><button id="root-button">我的文档</button></nav>
            <div data-testid="breadcrumb"></div>
            <main>
              <div class="documents-list" data-testid="document-list"></div>
            </main>
            <script>
            (() => {
              const states = {
                root: {
                  label: '我的文档',
                  rows: [
                    { id: 'unity', type: 'folder', name: 'Unity入门' },
                    { id: 'music', type: 'folder', name: '音乐' },
                    { id: 'root-note', type: 'document', name: '根目录笔记' }
                  ]
                },
                unity: {
                  label: '我的文档 / Unity入门',
                  rows: [
                    { id: 'interface', type: 'folder', name: 'Unity界面基础' },
                    { id: 'principle', type: 'folder', name: 'Unity工作原理' },
                    { id: 'unity-note', type: 'document', name: 'Unity总览' }
                  ]
                },
                interface: {
                  label: '我的文档 / Unity入门 / Unity界面基础',
                  rows: [
                    { id: 'scene', type: 'document', name: 'Scene场景' },
                    { id: 'hierarchy', type: 'document', name: 'Hierarchy' }
                  ]
                },
                principle: {
                  label: '我的文档 / Unity入门 / Unity工作原理',
                  rows: [{ id: 'rules', type: 'document', name: '脚本基本规则' }]
                },
                music: {
                  label: '我的文档 / 音乐',
                  rows: [{ id: 'music-theory', type: 'document', name: '乐理' }]
                }
              };
              let state = 'root';
              const list = document.querySelector('.documents-list');
              const breadcrumb = document.querySelector('[data-testid="breadcrumb"]');
              const transitions = {
                unity: 'unity', music: 'music', interface: 'interface', principle: 'principle'
              };
              function render() {
                const current = states[state];
                breadcrumb.textContent = current.label;
                list.replaceChildren();
                current.rows.forEach((item, index) => {
                  const row = document.createElement('div');
                  row.className = item.type === 'folder' ? 'row folder-item' : 'row document-item';
                  row.dataset.id = item.id;
                  row.dataset.type = item.type;
                  row.dataset.index = String(index);
                  row.textContent = item.name;
                  if (transitions[item.id]) {
                    row.addEventListener('click', () => { state = transitions[item.id]; render(); });
                  }
                  list.appendChild(row);
                });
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
        scanner = self._scanner()

        manifest = scanner.scan()

        self.assertEqual(manifest.folder_count, 4)
        self.assertEqual(manifest.document_count, 6)
        self.assertEqual(manifest.unknown_count, 0)
        by_title = {document.title: document for document in manifest.documents}
        self.assertEqual(by_title["Scene场景"].folder_parts, ("Unity入门", "Unity界面基础"))
        self.assertEqual(by_title["脚本基本规则"].folder_parts, ("Unity入门", "Unity工作原理"))
        self.assertEqual(by_title["乐理"].folder_parts, ("音乐",))
        self.assertTrue(all(document.status == "pending" for document in manifest.documents))

    def test_unknown_unchanged_entry_is_counted_and_does_not_stop_other_documents(self):
        self.page.set_content(
            """
            <style>
              .documents-list { height: 180px; overflow-y: auto; }
              .row { height: 30px; }
            </style>
            <nav><button id="root-button">我的文档</button></nav>
            <main>
              <div class="documents-list" data-testid="document-list">
                <div class="row" data-id="unknown-item">无法分类的入口</div>
                <div class="row document-item" data-id="safe-doc" data-type="document">
                  可以读取的笔记
                </div>
              </div>
            </main>
            <script>
              document.querySelector('#root-button').addEventListener('click', () => {});
            </script>
            """
        )
        scanner = self._scanner(timeout=0.25)

        manifest = scanner.scan()

        self.assertEqual(manifest.unknown_count, 1)
        self.assertEqual(manifest.document_count, 1)
        self.assertEqual(manifest.documents[0].title, "可以读取的笔记")


if __name__ == "__main__":
    unittest.main()
