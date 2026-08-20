import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from mubu_exporter import (
    MarkdownExporter,
    Note,
    OutlineNode,
    make_run_directory,
    render_note_markdown,
    safe_component,
    safe_source_url,
)


class ExporterTests(unittest.TestCase):
    def test_safe_component_handles_windows_names_and_reserved_names(self):
        self.assertEqual(safe_component('a<b>c:"d/e\\f|g?h*i'), "a_b_c__d_e_f_g_h_i")
        self.assertEqual(safe_component("CON"), "_CON")
        self.assertEqual(safe_component("  ...  "), "未命名")

    def test_source_url_drops_query_and_fragment(self):
        self.assertEqual(
            safe_source_url("https://mubu.com/doc/example?view=edit#top"),
            "https://mubu.com/doc/example",
        )

    def test_render_keeps_hierarchy_and_image_url(self):
        note = Note(
            title="Unity入门",
            source_url="https://mubu.com/doc/abc?x=1",
            nodes=[
                OutlineNode("场景", level=0),
                OutlineNode("Hierarchy", level=1),
                OutlineNode("图片说明", level=2, image_urls=["https://img.example/a.png"]),
            ],
        )
        content = render_note_markdown(
            note, datetime(2026, 8, 20, 12, 34, 56, tzinfo=timezone.utc)
        )
        self.assertIn('source: "https://mubu.com/doc/abc"', content)
        self.assertIn("exported_at: \"2026-08-20T12:34:56+00:00\"", content)
        self.assertIn("# Unity入门", content)
        self.assertIn("- 场景", content)
        self.assertIn("  - Hierarchy", content)
        self.assertIn("    - 图片说明 ![图片](https://img.example/a.png)", content)

    def test_export_does_not_overwrite_duplicate_note(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            exporter = MarkdownExporter(Path(temp_dir))
            note = Note("同名笔记", "https://mubu.com/doc/one", [OutlineNode("内容")])
            first = exporter.write_note(note, ("文件夹",))
            second = exporter.write_note(note, ("文件夹",))
            self.assertTrue(first.exists())
            self.assertTrue(second.exists())
            self.assertNotEqual(first, second)
            self.assertIn(" (2).md", second.name)

    def test_run_directory_is_timestamped_and_unique(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            first = make_run_directory(base)
            second = make_run_directory(base)
            self.assertTrue(first.name.startswith("mubu_export_"))
            self.assertTrue(second.name.startswith("mubu_export_"))
            self.assertNotEqual(first, second)


if __name__ == "__main__":
    unittest.main()
