import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from mubu_exporter import BatchTraversal, MarkdownExporter, StopRequested


class BatchFlowTests(unittest.TestCase):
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

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, "browser"):
            cls.browser.close()
        if hasattr(cls, "playwright"):
            cls.playwright.stop()

    def test_batch_note_export_uses_single_note_reader_and_folder_path(self):
        context = self.browser.new_context()
        page = context.new_page()
        page.set_content(
            """
            <main>
              <h1>批量单篇测试</h1>
              <section class="editor">
                <div data-node-id="root" data-level="0">主题</div>
              </section>
            </main>
            """
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            exporter = MarkdownExporter(Path(temp_dir))
            # 该测试要求批量流程暴露与单篇导出相同的页面读取接缝。
            traversal = BatchTraversal(page, context, threading.Event(), exporter, lambda *_: None, lambda *_: None)
            output = traversal.export_note_page(page, ("Unity入门", "基础"), "批量单篇测试")
            self.assertEqual(output.parent.name, "基础")
            self.assertEqual(output.parent.parent.name, "Unity入门")
            self.assertTrue(output.exists())
        context.close()

    def test_batch_traversal_opens_doc_page_and_preserves_folder_path(self):
        pages = {
            "/app": """
                <nav>我的文档</nav>
                <main><a href='/folder/unity'>Unity入门</a></main>
            """,
            "/folder/unity": """
                <main><a href='/doc/scene'>1.Scene场景</a></main>
            """,
            "/doc/scene": """
                <main>
                  <h1>1.Scene场景</h1>
                  <section class='editor'>
                    <div data-node-id='root' data-level='0'>Scene 内容</div>
                  </section>
                </main>
            """,
        }

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler API
                body = pages.get(self.path, "<main>not found</main>")
                encoded = body.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, *_args):
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        context = self.browser.new_context()
        page = context.new_page()
        base_url = f"http://127.0.0.1:{server.server_port}"
        try:
            page.goto(base_url + "/app")
            with tempfile.TemporaryDirectory() as temp_dir:
                exporter = MarkdownExporter(Path(temp_dir))
                traversal = BatchTraversal(
                    page,
                    context,
                    threading.Event(),
                    exporter,
                    lambda *_: None,
                    lambda *_: None,
                )
                processed, success, failure = traversal.run(base_url + "/app")
                output = Path(temp_dir) / "Unity入门" / "1.Scene场景.md"
                self.assertEqual((processed, success, failure), (1, 1, 0))
                self.assertTrue(output.exists())
                self.assertIn("Scene 内容", output.read_text(encoding="utf-8"))
        finally:
            context.close()
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_batch_traversal_does_not_recurse_when_spa_folder_state_repeats(self):
        """同一 /app 路由下重复的子文件夹不能制造无限嵌套。"""

        pages = {
            "/app": """
                <main>
                  <div id="list"></div>
                  <script>
                    const states = {
                      root: [
                        {id: "unity", type: "folder", name: "Unity入门"},
                        {id: "other", type: "folder", name: "其他大文件夹"}
                      ],
                      unity: [
                        {id: "last", type: "folder", name: "最后子文件夹"},
                        {id: "unity-note", type: "document", name: "Unity笔记", href: "/doc/unity"}
                      ],
                      last: [
                        {id: "last", type: "folder", name: "最后子文件夹"}
                      ],
                      other: [
                        {id: "other-note", type: "document", name: "其他笔记", href: "/doc/other"}
                      ]
                    };
                    let current = "root";
                    function render() {
                      document.getElementById("list").innerHTML = states[current].map(item => {
                        if (item.href) {
                          return `<a class="item" data-id="${item.id}" data-type="${item.type}" href="${item.href}">${item.name}</a>`;
                        }
                        return `<div class="item" data-id="${item.id}" data-type="${item.type}">${item.name}</div>`;
                      }).join("");
                    }
                    document.addEventListener("click", event => {
                      const row = event.target.closest(".item");
                      if (!row || row.tagName === "A") return;
                      current = row.dataset.id;
                      render();
                    });
                    render();
                  </script>
                </main>
            """,
            "/doc/unity": """
                <main><h1>Unity笔记</h1><section class="editor">
                  <div data-node-id="root" data-level="0">Unity 内容</div>
                </section></main>
            """,
            "/doc/other": """
                <main><h1>其他笔记</h1><section class="editor">
                  <div data-node-id="root" data-level="0">其他 内容</div>
                </section></main>
            """,
        }

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler API
                body = pages.get(self.path, "<main>not found</main>")
                encoded = body.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, *_args):
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        context = self.browser.new_context()
        page = context.new_page()
        base_url = f"http://127.0.0.1:{server.server_port}"
        stop_event = threading.Event()
        click_count = [0]
        try:
            page.goto(base_url + "/app")
            with tempfile.TemporaryDirectory() as temp_dir:
                exporter = MarkdownExporter(Path(temp_dir))
                traversal = BatchTraversal(
                    page,
                    context,
                    stop_event,
                    exporter,
                    lambda *_: None,
                    lambda *_: None,
                )

                # 让回归场景只验证遍历状态，不把等待时间放大。
                def fast_navigate(url):
                    page.goto(url, wait_until="domcontentloaded")
                    traversal.discovery.dom_reader.ensure_not_blocked()

                def fast_click(entry):
                    click_count[0] += 1
                    if click_count[0] > 12:
                        stop_event.set()
                    locator = page.locator(
                        f'[{entry.data_attr}="{entry.data_id}"]'
                    ).first
                    locator.click()
                    return page.url

                traversal.discovery._navigate = fast_navigate
                traversal.discovery._click_entry = fast_click

                try:
                    processed, success, failure = traversal.run(base_url + "/app")
                except StopRequested as exc:
                    self.fail(
                        f"遍历在同 URL 自循环文件夹处持续运行，未能安全结束：{exc}"
                    )

                self.assertEqual((processed, success, failure), (2, 2, 0))
                self.assertTrue(
                    (Path(temp_dir) / "Unity入门" / "Unity笔记.md").exists()
                )
                self.assertTrue(
                    (Path(temp_dir) / "其他大文件夹" / "其他笔记.md").exists()
                )
                nested_dirs = [
                    path
                    for path in (Path(temp_dir) / "Unity入门").rglob("*")
                    if path.is_dir()
                ]
                self.assertEqual(nested_dirs, [])
        finally:
            context.close()
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
