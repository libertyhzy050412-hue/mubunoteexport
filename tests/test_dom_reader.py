import threading
import unittest

from mubu_exporter import MubuDomReader, MubuListReader, render_note_markdown


class DomReaderTests(unittest.TestCase):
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
        cls.page = cls.browser.new_page()

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, "browser"):
            cls.browser.close()
        if hasattr(cls, "playwright"):
            cls.playwright.stop()

    def test_read_visible_outline_nodes_and_image_url(self):
        self.page.set_content(
            """
            <main>
              <h1>单篇 DOM 测试</h1>
              <section class="editor">
                <div data-node-id="root" data-level="0">根主题</div>
                <div data-node-id="child" data-level="1">
                  子主题 <img src="https://img.example/test.png">
                </div>
              </section>
            </main>
            """
        )
        reader = MubuDomReader(self.page, threading.Event())
        note = reader.read_current_note()
        markdown = render_note_markdown(note)
        self.assertEqual(note.title, "单篇 DOM 测试")
        self.assertIn("- 根主题", markdown)
        self.assertIn("  - 子主题 ![图片](https://img.example/test.png)", markdown)

    def test_collect_folder_and_document_links_from_visible_dom(self):
        self.page.set_content(
            """
            <nav>我的文档</nav>
            <main>
              <a href="/folder/f1">Unity入门</a>
              <a href="/doc/d1">1.Scene场景</a>
            </main>
            """
        )
        reader = MubuListReader(self.page, threading.Event())
        # set_content 使用 about:blank；生产页面会传入 mubu.com 的当前 URL。
        entries = reader.collect("https://mubu.com/home")
        by_name = {entry.name: entry for entry in entries}
        self.assertEqual(by_name["Unity入门"].kind, "folder")
        self.assertEqual(by_name["1.Scene场景"].kind, "document")

    def test_collect_clickable_list_rows_without_href(self):
        self.page.set_content(
            """
            <main class="documents-list">
              <div class="item"><span>Unity入门</span></div>
              <div class="list-item"><span>1.Scene场景</span></div>
            </main>
            """
        )
        reader = MubuListReader(self.page, threading.Event())
        entries = reader.collect("https://mubu.com/app")
        names = {entry.name for entry in entries}
        self.assertIn("Unity入门", names)
        self.assertIn("1.Scene场景", names)


if __name__ == "__main__":
    unittest.main()
