import threading
import unittest

from mubu_exporter import (
    MubuDomReader,
    MubuListReader,
    PageBlockedError,
    render_note_markdown,
)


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

    def test_read_1000_node_virtualized_outline(self):
        self.page.set_content(
            """
            <style>
              body { margin: 0; }
              .editor-scroll {
                position: relative;
                height: 240px;
                overflow-y: auto;
              }
              .spacer { position: relative; width: 100%; }
              .node-content {
                position: absolute;
                left: 0;
                right: 0;
                height: 28px;
              }
            </style>
            <main>
              <h1>长笔记</h1>
              <section class="editor-scroll" data-testid="editor">
                <div class="spacer"></div>
              </section>
            </main>
            <script>
            (() => {
              const total = 1000;
              const rowHeight = 28;
              const editor = document.querySelector('.editor-scroll');
              const spacer = document.querySelector('.spacer');
              spacer.style.height = `${total * rowHeight}px`;
              function renderRows() {
                const first = Math.max(0, Math.floor(editor.scrollTop / rowHeight) - 2);
                const last = Math.min(total, first + 50);
                spacer.replaceChildren();
                for (let index = first; index < last; index += 1) {
                  const node = document.createElement('div');
                  node.className = 'node-content';
                  node.dataset.nodeId = `node-${index}`;
                  node.dataset.level = String(index % 3);
                  node.style.top = `${index * rowHeight}px`;
                  node.textContent = `主题节点 ${index}`;
                  spacer.appendChild(node);
                }
              }
              editor.addEventListener('scroll', renderRows);
              renderRows();
            })();
            </script>
            """
        )
        reader = MubuDomReader(self.page, threading.Event())
        reader.VIRTUAL_STABLE_INTERVAL_MS = 5
        reader.VIRTUAL_STABLE_TIMEOUT_SECONDS = 0.5

        note = reader.read_current_note()
        markdown = render_note_markdown(note)

        self.assertEqual(len(note.nodes), 1000)
        self.assertIn("主题节点 0", markdown)
        self.assertIn("主题节点 999", markdown)

    def test_blocked_words_in_note_body_do_not_trigger_blocked_page(self):
        self.page.set_content(
            """
            <main class="editor">
              <h1>验证码实现笔记</h1>
              <div data-node-id="root">captcha、网站验证码和安全验证是普通正文内容</div>
            </main>
            """
        )
        reader = MubuDomReader(self.page, threading.Event())

        reader.ensure_not_blocked()
        note = reader.read_current_note()

        self.assertEqual(note.title, "验证码实现笔记")

    def test_visible_captcha_overlay_triggers_blocked_page(self):
        self.page.set_content(
            """
            <main><div>普通页面</div></main>
            <div id="captcha-overlay" style="display:block; width:300px; height:120px">
              请完成验证码验证
            </div>
            """
        )
        reader = MubuDomReader(self.page, threading.Event())

        with self.assertRaises(PageBlockedError):
            reader.ensure_not_blocked()


if __name__ == "__main__":
    unittest.main()
