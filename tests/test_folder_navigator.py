import threading
import unittest

from mubu_exporter import (
    EntryLocator,
    FolderNavigator,
    FolderPath,
    NavigationStateUnchangedError,
)


class FolderNavigatorTests(unittest.TestCase):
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

    def _navigator(self, timeout=1.0):
        navigator = FolderNavigator(self.page, threading.Event(), root_url=None)
        navigator.list_adapter.DOM_STABLE_INTERVAL_MS = 5
        navigator.list_adapter.DOM_STABLE_TIMEOUT_SECONDS = 0.5
        navigator.NAVIGATION_TIMEOUT_SECONDS = timeout
        navigator.NAVIGATION_POLL_INTERVAL_MS = 5
        return navigator

    def _set_nested_same_name_page(self):
        self.page.set_content(
            """
            <style>
              .documents-list { height: 180px; overflow-y: auto; }
              .row { height: 32px; }
            </style>
            <div data-testid="breadcrumb"></div>
            <main>
              <div class="documents-list" data-testid="document-list"></div>
            </main>
            <script>
            (() => {
              const states = {
                root: {
                  label: '我的文档',
                  rows: [{ id: 'folder-a', type: 'folder', name: '同名文件夹' }]
                },
                first: {
                  label: '我的文档 / 同名文件夹',
                  rows: [{ id: 'folder-b', type: 'folder', name: '同名文件夹' }]
                },
                second: {
                  label: '我的文档 / 同名文件夹 / 同名文件夹',
                  rows: [{ id: 'doc-final', type: 'document', name: '最终笔记' }]
                }
              };
              let state = 'root';
              const list = document.querySelector('.documents-list');
              const breadcrumb = document.querySelector('[data-testid="breadcrumb"]');
              function render() {
                const current = states[state];
                breadcrumb.textContent = current.label;
                list.replaceChildren();
                for (const item of current.rows) {
                  const row = document.createElement('div');
                  row.className = item.type === 'folder' ? 'row folder-item' : 'row document-item';
                  row.dataset.id = item.id;
                  row.dataset.type = item.type;
                  row.textContent = item.name;
                  row.addEventListener('click', () => {
                    if (item.id === 'folder-a') state = 'first';
                    if (item.id === 'folder-b') state = 'second';
                    render();
                  });
                  list.appendChild(row);
                }
              }
              render();
            })();
            </script>
            """
        )

    def test_replay_path_preserves_nested_same_name_folders_on_same_app_url(self):
        self._set_nested_same_name_page()
        navigator = self._navigator()

        root = navigator.goto_root()
        first = root.entries[0]
        first_snapshot = navigator.click_entry(first, root)
        second = first_snapshot.entries[0]
        path = FolderPath(
            parts=("同名文件夹", "同名文件夹"),
            locators=(first.locator, second.locator),
        )
        # 无 root_url 的单元测试模式不会主动重载页面；显式把 SPA 状态恢复到根目录。
        self._set_nested_same_name_page()

        final = navigator.replay_path(path)

        self.assertEqual(final.path, path)
        self.assertEqual([entry.name for entry in final.entries], ["最终笔记"])
        self.assertEqual(self.page.url, "about:blank")

    def test_click_with_unchanged_spa_state_raises(self):
        self.page.set_content(
            """
            <style>.documents-list { height: 180px; overflow-y: auto; }</style>
            <div data-testid="breadcrumb">我的文档</div>
            <main>
              <div class="documents-list" data-testid="document-list">
                <div class="row folder-item" data-id="unchanged" data-type="folder">
                  不会改变
                </div>
              </div>
            </main>
            """
        )
        navigator = self._navigator(timeout=0.25)

        before = navigator.goto_root()
        with self.assertRaises(NavigationStateUnchangedError):
            navigator.click_entry(before.entries[0], before)

    def test_verify_navigation_accepts_breadcrumb_change_when_rows_are_identical(self):
        navigator = self._navigator()
        path = FolderPath(parts=("同名",), locators=(EntryLocator("同名", "folder"),))
        from mubu_exporter import FolderSnapshot, ScannedEntry, snapshot_fingerprint

        entry = ScannedEntry(
            name="笔记",
            kind="document",
            locator=EntryLocator("笔记", "document", data_id="d1"),
            identity="data-id:d1",
        )
        first = FolderSnapshot.from_entries(FolderPath(), [entry])
        second = FolderSnapshot.from_entries(path, [entry])
        self.assertTrue(
            navigator.verify_navigation(first, second, ("我的文档",), ("我的文档 / 同名",))
        )
        self.assertEqual(first.fingerprint, snapshot_fingerprint([entry]))


if __name__ == "__main__":
    unittest.main()
