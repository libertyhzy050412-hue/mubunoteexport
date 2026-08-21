import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from mubu_exporter import (
    EntryLocator,
    ExportManifest,
    FolderPath,
    FolderSnapshot,
    ManifestDocument,
    MarkdownExporter,
    Note,
    OutlineNode,
    ScannedEntry,
    ManifestValidationError,
    locator_identity,
    make_run_directory,
    make_manifest_document_id,
    manifest_from_dict,
    manifest_to_dict,
    read_manifest,
    render_note_markdown,
    safe_component,
    safe_source_url,
    same_origin_url,
    snapshot_fingerprint,
    validate_manifest,
    write_manifest,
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

    def test_same_origin_locator_url_drops_query_and_fragment(self):
        self.assertEqual(
            same_origin_url(
                "https://mubu.com/app",
                "/doc/example?token=should-not-be-saved#top",
            ),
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

    def test_same_named_folder_identities_do_not_merge(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            exporter = MarkdownExporter(Path(temp_dir))
            note = Note("笔记", "https://mubu.com/doc/one", [OutlineNode("内容")])
            first_folder = EntryLocator("同名", "folder", data_id="f1", data_attr="data-id")
            second_folder = EntryLocator("同名", "folder", data_id="f2", data_attr="data-id")

            first = exporter.write_note(note, ("同名",), (first_folder,))
            second = exporter.write_note(note, ("同名",), (second_folder,))
            first_again = exporter.write_note(note, ("同名",), (first_folder,))

            self.assertNotEqual(first.parent, second.parent)
            self.assertEqual(first_again.parent, first.parent)

    def test_run_directory_is_timestamped_and_unique(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            first = make_run_directory(base)
            second = make_run_directory(base)
            self.assertTrue(first.name.startswith("mubu_export_"))
            self.assertTrue(second.name.startswith("mubu_export_"))
            self.assertNotEqual(first, second)

    def test_entry_locator_identity_prefers_stable_fields(self):
        href_locator = EntryLocator("笔记", "document", href="https://mubu.com/doc/1")
        data_locator = EntryLocator(
            "笔记", "document", data_attr="data-document-id", data_id="d1"
        )
        first_fallback = EntryLocator("学习", "folder", occurrence=0)
        second_fallback = EntryLocator("学习", "folder", occurrence=1)

        self.assertEqual(locator_identity(href_locator), "href:https://mubu.com/doc/1")
        self.assertEqual(locator_identity(data_locator), "data-document-id:d1")
        self.assertNotEqual(locator_identity(first_fallback), locator_identity(second_fallback))

    def test_folder_path_and_snapshot_fingerprint_are_stable(self):
        root = FolderPath()
        folder_locator = EntryLocator("Unity入门", "folder", data_id="f1", data_attr="data-id")
        folder_entry = ScannedEntry(
            "Unity入门", "folder", folder_locator, locator_identity(folder_locator)
        )
        path = root.child(folder_entry)
        document_locator = EntryLocator("Scene", "document", occurrence=0)
        entries = [
            ScannedEntry("Scene", "document", document_locator, locator_identity(document_locator)),
            folder_entry,
        ]
        reversed_entries = list(reversed(entries))

        snapshot = FolderSnapshot.from_entries(path, entries)
        self.assertEqual(path.parts, ("Unity入门",))
        self.assertEqual(path.locators, (folder_locator,))
        self.assertEqual(snapshot.fingerprint, snapshot_fingerprint(reversed_entries))
        self.assertEqual(snapshot.path, path)

    def test_manifest_validation_accepts_nested_document_and_rejects_duplicate_id(self):
        folder_locator = EntryLocator("Unity入门", "folder", data_attr="data-id", data_id="f1")
        folder_path = FolderPath(("Unity入门",), (folder_locator,))
        document_locator = EntryLocator("Scene", "document", href="https://mubu.com/doc/scene")
        document = ManifestDocument(
            id=make_manifest_document_id(folder_path, document_locator),
            title="Scene",
            folder_parts=("Unity入门",),
            folder_path=folder_path,
            locator=document_locator,
            href=document_locator.href,
        )
        manifest = ExportManifest([document], folder_count=1, document_count=1, unknown_count=0)

        validate_manifest(manifest)
        duplicate = ExportManifest(
            [document, document], folder_count=1, document_count=2, unknown_count=0
        )
        with self.assertRaises(ManifestValidationError):
            validate_manifest(duplicate)

        mismatched_path = ManifestDocument(
            id="mismatch",
            title="Scene",
            folder_parts=("另一个目录",),
            folder_path=folder_path,
            locator=document_locator,
            href=document_locator.href,
        )
        with self.assertRaises(ManifestValidationError):
            validate_manifest(
                ExportManifest([mismatched_path], 1, 1, 0)
            )

    def test_manifest_round_trip_keeps_nested_locator_chain_and_chinese(self):
        first_folder = EntryLocator(
            "同名文件夹", "folder", data_id="folder-a", data_attr="data-id"
        )
        second_folder = EntryLocator(
            "同名文件夹", "folder", data_id="folder-b", data_attr="data-id"
        )
        document_locator = EntryLocator(
            "最终笔记", "document", data_id="doc-1", data_attr="data-id"
        )
        folder_path = FolderPath(
            parts=("同名文件夹", "同名文件夹"),
            locators=(first_folder, second_folder),
        )
        document = ManifestDocument(
            id=make_manifest_document_id(folder_path, document_locator),
            title="最终笔记",
            folder_parts=folder_path.parts,
            folder_path=folder_path,
            locator=document_locator,
            href=None,
        )
        manifest = ExportManifest(
            [document], folder_count=2, document_count=1, unknown_count=0
        )

        payload = manifest_to_dict(manifest)
        restored = manifest_from_dict(payload)

        self.assertEqual(restored.documents[0].folder_parts, folder_path.parts)
        self.assertEqual(restored.documents[0].folder_path.locators, folder_path.locators)
        self.assertEqual(restored.documents[0].locator, document_locator)
        self.assertEqual(payload["documents"][0]["title"], "最终笔记")
        self.assertNotIn("body", payload["documents"][0])
        self.assertNotIn("content", payload["documents"][0])

    def test_write_and_read_manifest_uses_utf8_json(self):
        locator = EntryLocator("笔记", "document", data_id="d1", data_attr="data-id")
        folder = EntryLocator("中文目录", "folder", data_id="f1", data_attr="data-id")
        path = FolderPath(parts=("中文目录",), locators=(folder,))
        document = ManifestDocument(
            id=make_manifest_document_id(path, locator),
            title="笔记",
            folder_parts=path.parts,
            folder_path=path,
            locator=locator,
            href=None,
        )
        manifest = ExportManifest(
            [document], folder_count=1, document_count=1, unknown_count=0
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            manifest_path = write_manifest(manifest, Path(temp_dir) / "manifest.json")
            raw = manifest_path.read_text(encoding="utf-8")
            restored = read_manifest(manifest_path)

        self.assertIn("中文目录", raw)
        self.assertIn("笔记", raw)
        self.assertEqual(restored.documents[0].title, "笔记")


if __name__ == "__main__":
    unittest.main()
