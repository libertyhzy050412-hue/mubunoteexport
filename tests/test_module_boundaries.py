import unittest

from mubu_exporter import (
    BrowserController as MainBrowserController,
    DocumentListAdapter as MainDocumentListAdapter,
    ExportRunner as MainExportRunner,
    FolderNavigator as MainFolderNavigator,
    LibraryScanner as MainLibraryScanner,
)
from mubunoteexport.browser.controller import BrowserController
from mubunoteexport.browser.document_list_adapter import DocumentListAdapter
from mubunoteexport.browser.folder_navigator import FolderNavigator
from mubunoteexport.browser.library_scanner import LibraryScanner
from mubunoteexport.export.runner import ExportRunner
from mubunoteexport.models import ExportManifest, FolderPath


class ModuleBoundaryTests(unittest.TestCase):
    def test_package_boundaries_reexport_one_implementation(self):
        self.assertIs(BrowserController, MainBrowserController)
        self.assertIs(DocumentListAdapter, MainDocumentListAdapter)
        self.assertIs(FolderNavigator, MainFolderNavigator)
        self.assertIs(LibraryScanner, MainLibraryScanner)
        self.assertIs(ExportRunner, MainExportRunner)
        self.assertEqual(ExportManifest([], 0, 0, 0).documents, [])
        self.assertEqual(FolderPath().parts, tuple())


if __name__ == "__main__":
    unittest.main()
