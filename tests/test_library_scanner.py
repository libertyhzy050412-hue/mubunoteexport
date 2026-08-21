import tempfile
import threading
import unittest
from pathlib import Path

from mubu_exporter import (
    ExportRunner,
    LibraryScanner,
    MarkdownExporter,
    StopRequested,
    validate_manifest,
)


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

    def test_full_pipeline_preserves_multilevel_tree_and_same_named_siblings(self):
        self.page.set_content(
            """
            <style>
              .documents-list { height: 220px; overflow-y: auto; }
              .row { height: 30px; }
            </style>
            <nav><button id="root-button">我的文档</button></nav>
            <div data-testid="breadcrumb"></div>
            <main><div class="documents-list" data-testid="document-list"></div></main>
            <script>
            (() => {
              const states = {
                root: { label: '我的文档', rows: [
                  { id: 'a', type: 'folder', name: 'A' },
                  { id: 'b', type: 'folder', name: 'B' },
                  { id: 'learn-1', type: 'folder', name: '学习' },
                  { id: 'learn-2', type: 'folder', name: '学习' }
                ]},
                a: { label: '我的文档 / A', rows: [
                  { id: 'a1', type: 'folder', name: 'A1' },
                  { id: 'note2', type: 'document', name: 'note2' }
                ]},
                a1: { label: '我的文档 / A / A1', rows: [
                  { id: 'note1', type: 'document', name: 'note1' }
                ]},
                b: { label: '我的文档 / B', rows: [
                  { id: 'note3', type: 'document', name: 'note3' }
                ]},
                'learn-1': { label: '我的文档 / 学习', rows: [
                  { id: 'learn-note-1', type: 'document', name: '学习笔记1' }
                ]},
                'learn-2': { label: '我的文档 / 学习', rows: [
                  { id: 'learn-note-2', type: 'document', name: '学习笔记2' }
                ]}
              };
              const folderTransitions = { a: 'a', a1: 'a1', b: 'b', 'learn-1': 'learn-1', 'learn-2': 'learn-2' };
              const noteTitles = {
                note1: 'note1', note2: 'note2', note3: 'note3',
                'learn-note-1': '学习笔记1', 'learn-note-2': '学习笔记2'
              };
              let state = 'root';
              const main = document.querySelector('main');
              const breadcrumb = document.querySelector('[data-testid="breadcrumb"]');
              function render() {
                if (state.startsWith('note:')) {
                  const id = state.slice(5);
                  main.innerHTML = '<section class="editor"><h1>' + noteTitles[id] +
                    '</h1><div data-node-id="root">正文 ' + noteTitles[id] + '</div></section>';
                  return;
                }
                const current = states[state];
                breadcrumb.textContent = current.label;
                main.innerHTML = '<div class="documents-list" data-testid="document-list"></div>';
                const list = main.querySelector('.documents-list');
                current.rows.forEach((item, index) => {
                  const row = document.createElement('div');
                  row.className = item.type === 'folder' ? 'row folder-item' : 'row document-item';
                  row.dataset.id = item.id;
                  row.dataset.type = item.type;
                  row.dataset.index = String(index);
                  row.textContent = item.name;
                  row.addEventListener('click', () => {
                    if (item.type === 'folder') state = folderTransitions[item.id];
                    else state = 'note:' + item.id;
                    render();
                  });
                  list.appendChild(row);
                });
              }
              document.querySelector('#root-button').addEventListener('click', () => { state = 'root'; render(); });
              render();
            })();
            </script>
            """
        )
        scanner = self._scanner()
        manifest = scanner.scan()

        self.assertEqual(manifest.folder_count, 5)
        self.assertEqual(manifest.document_count, 5)
        with tempfile.TemporaryDirectory() as temp_dir:
            runner = ExportRunner(
                self.page,
                self.page.context,
                threading.Event(),
                MarkdownExporter(Path(temp_dir)),
                root_url=None,
            )
            runner.navigator.list_adapter.DOM_STABLE_INTERVAL_MS = 5
            runner.navigator.list_adapter.DOM_STABLE_TIMEOUT_SECONDS = 0.5
            runner.navigator.NAVIGATION_TIMEOUT_SECONDS = 1.0
            runner.navigator.NAVIGATION_POLL_INTERVAL_MS = 5
            report = runner.run(manifest)

            self.assertEqual((report.success, report.failure), (5, 0))
            self.assertTrue((Path(temp_dir) / "A" / "A1" / "note1.md").exists())
            self.assertTrue((Path(temp_dir) / "A" / "note2.md").exists())
            self.assertTrue((Path(temp_dir) / "B" / "note3.md").exists())
            self.assertTrue((Path(temp_dir) / "学习" / "学习笔记1.md").exists())
            self.assertTrue((Path(temp_dir) / "学习 (2)" / "学习笔记2.md").exists())

    def test_repeated_last_child_does_not_block_following_top_level_folder(self):
        self.page.set_content(
            """
            <style>.documents-list { height: 180px; overflow-y: auto; }</style>
            <nav><button id="root-button">我的文档</button></nav>
            <main><div class="documents-list" data-testid="document-list"></div></main>
            <script>
            (() => {
              let state = 'root';
              const main = document.querySelector('main');
              function render() {
                const rows = state === 'root'
                  ? [{id:'unity', type:'folder', name:'Unity入门'}, {id:'music', type:'folder', name:'音乐'}]
                  : state === 'unity'
                    ? [{id:'last', type:'folder', name:'最后子文件夹'}]
                    : [{id:'music-note', type:'document', name:'乐理'}];
                main.innerHTML = '<div class="documents-list" data-testid="document-list"></div>';
                const list = main.querySelector('.documents-list');
                rows.forEach(item => {
                  const row = document.createElement('div');
                  row.className = item.type === 'folder' ? 'row folder-item' : 'row document-item';
                  row.dataset.id = item.id;
                  row.dataset.type = item.type;
                  row.textContent = item.name;
                  if (item.id === 'unity') row.onclick = () => { state = 'unity'; render(); };
                  if (item.id === 'music') row.onclick = () => { state = 'music'; render(); };
                  // last 子文件夹故意点击后保持原状态，模拟 SPA 重复目录。
                  list.appendChild(row);
                });
              }
              document.querySelector('#root-button').onclick = () => { state = 'root'; render(); };
              render();
            })();
            </script>
            """
        )
        scanner = self._scanner(timeout=0.2)

        manifest = scanner.scan()

        self.assertEqual([document.title for document in manifest.documents], ["乐理"])
        self.assertEqual(manifest.documents[0].folder_parts, ("音乐",))

    def test_nested_same_named_folders_are_exported_as_nested_directories(self):
        self.page.set_content(
            """
            <style>.documents-list { height: 180px; overflow-y: auto; }</style>
            <nav><button id="root-button">我的文档</button></nav>
            <main><div class="documents-list" data-testid="document-list"></div></main>
            <script>
            (() => {
              let state = 'root';
              const main = document.querySelector('main');
              const states = {
                root: [{id:'outer', type:'folder', name:'学习'}],
                outer: [{id:'inner', type:'folder', name:'学习'}],
                inner: [{id:'note', type:'document', name:'嵌套笔记'}]
              };
              function render() {
                if (state === 'note') {
                  main.innerHTML = '<section class="editor"><h1>嵌套笔记</h1>' +
                    '<div data-node-id="root">正文</div></section>';
                  return;
                }
                main.innerHTML = '<div class="documents-list" data-testid="document-list"></div>';
                const list = main.querySelector('.documents-list');
                states[state].forEach(item => {
                  const row = document.createElement('div');
                  row.className = item.type === 'folder' ? 'row folder-item' : 'row document-item';
                  row.dataset.id = item.id;
                  row.dataset.type = item.type;
                  row.textContent = item.name;
                  row.onclick = () => { state = item.id === 'note' ? 'note' : item.id; render(); };
                  list.appendChild(row);
                });
              }
              document.querySelector('#root-button').onclick = () => { state = 'root'; render(); };
              render();
            })();
            </script>
            """
        )
        scanner = self._scanner()
        manifest = scanner.scan()

        self.assertEqual(manifest.folder_count, 2)
        self.assertEqual(manifest.document_count, 1)
        self.assertEqual(manifest.documents[0].folder_parts, ("学习", "学习"))
        with tempfile.TemporaryDirectory() as temp_dir:
            runner = ExportRunner(
                self.page,
                self.page.context,
                threading.Event(),
                MarkdownExporter(Path(temp_dir)),
                root_url=None,
            )
            runner.navigator.list_adapter.DOM_STABLE_INTERVAL_MS = 5
            runner.navigator.list_adapter.DOM_STABLE_TIMEOUT_SECONDS = 0.5
            runner.navigator.NAVIGATION_TIMEOUT_SECONDS = 1.0
            runner.navigator.NAVIGATION_POLL_INTERVAL_MS = 5
            report = runner.run(manifest)

            self.assertEqual((report.success, report.failure), (1, 0))
            self.assertTrue(
                (Path(temp_dir) / "学习" / "学习" / "嵌套笔记.md").exists()
            )

    def test_stop_during_scan_keeps_a_valid_partial_manifest(self):
        self.page.set_content(
            """
            <style>.documents-list { height: 180px; overflow-y: auto; }</style>
            <nav><button id="root-button">我的文档</button></nav>
            <main><div class="documents-list" data-testid="document-list">
              <div class="row document-item" data-id="d1" data-type="document">笔记</div>
            </div></main>
            """
        )
        stop_event = threading.Event()
        scanner = LibraryScanner(
            self.page,
            stop_event,
            root_url=None,
            progress=lambda _message: stop_event.set(),
        )
        scanner.navigator.list_adapter.DOM_STABLE_INTERVAL_MS = 5
        scanner.navigator.list_adapter.DOM_STABLE_TIMEOUT_SECONDS = 0.5

        with self.assertRaises(StopRequested):
            scanner.scan()

        validate_manifest(scanner.partial_manifest)
        self.assertEqual(scanner.partial_manifest.document_count, 0)


if __name__ == "__main__":
    unittest.main()
