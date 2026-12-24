import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image
from PySide6.QtCore import QSettings, Qt
from PySide6.QtGui import QCloseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

import main_window
import utils.thumbnail_loader as loader_module
from main_window import MainWindow
from models.bsp_tree import ImageState, all_leaves, update_leaf_image
from utils.image_utils import thumbnail_cache
from utils.thumbnail_loader import ThumbnailLoader, thumbnail_loader
from widgets.collage_workspace import THUMB_MAX, CollageWorkspace
from widgets.collection_panel import THUMB

Button = QMessageBox.StandardButton


class _TestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)

    def _image(self, name="a.png"):
        path = str(self.dir / name)
        Image.new("RGB", (40, 20), (255, 0, 0)).save(path)
        self.addCleanup(thumbnail_cache.invalidate, path)
        return path

    def _wait(self, condition):
        deadline = time.monotonic() + 10
        while not condition():
            self.assertLess(time.monotonic(), deadline, "timed out")
            self.app.processEvents()
            time.sleep(0.005)


class ProjectTests(_TestCase):
    def setUp(self):
        super().setUp()
        for module in ("main_window", "widgets.collection_panel"):
            patcher = patch(f"{module}.QSettings", lambda _org, app: QSettings(
                str(self.dir / f"{app}.ini"), QSettings.Format.IniFormat))
            patcher.start()
            self.addCleanup(patcher.stop)
        self.window = MainWindow()
        self.addCleanup(self.window.deleteLater)
        self.project = self.dir / "p.collage"

    def _change(self):
        self.window._settings_bar._gap_spin.setValue(
            self.window._settings_bar._gap_spin.value() + 1)

    def _close(self, answer=None):
        """Returns (was the user asked, was the window closed)."""
        event = QCloseEvent()
        with patch.object(main_window.QMessageBox, "question",
                          return_value=answer) as question:
            self.window.closeEvent(event)
        return question.called, event.isAccepted()

    def _pick(self, method, path):
        return patch.object(main_window.QFileDialog, method,
                            return_value=(str(path), ""))

    def test_unchanged_project_closes_without_question(self):
        self.assertEqual(self._close(), (False, True))

    def test_every_kind_of_change_is_noticed(self):
        workspace = self.window._workspace
        leaf = all_leaves(workspace._root)[0]
        path = self._image()
        changes = {
            "settings": self._change,
            "collection": lambda: self.window._collection.add_image(path),
            "image": lambda: setattr(workspace, "_root", update_leaf_image(
                workspace._root, leaf.id, ImageState(path=path))),
        }
        for name, change in changes.items():
            with self.subTest(name):
                self.window._saved_state = self.window._project_state()
                change()
                self.assertEqual(self._close(Button.Cancel), (True, False))

    def test_discard_closes(self):
        self._change()
        self.assertEqual(self._close(Button.Discard), (True, True))

    def test_save_on_close_writes_file(self):
        self._change()
        with self._pick("getSaveFileName", self.project):
            self.assertEqual(self._close(Button.Save), (True, True))
        self.assertTrue(self.project.exists())
        self.assertEqual(self._close(), (False, True))

    def test_cancelled_or_failed_save_keeps_window_open(self):
        self._change()
        with self._pick("getSaveFileName", ""):
            self.assertEqual(self._close(Button.Save), (True, False))
        with self._pick("getSaveFileName", self.dir / "missing" / "p.collage"), \
                patch.object(main_window.QMessageBox, "critical") as critical:
            self.assertEqual(self._close(Button.Save), (True, False))
        critical.assert_called_once()

    def test_load_asks_first_and_loaded_project_is_unchanged(self):
        self.window._collection.add_image(self._image())
        self._change()
        self.assertTrue(self.window._write_project(str(self.project)))
        self._change()
        with self._pick("getOpenFileName", self.project) as pick, \
                patch.object(main_window.QMessageBox, "question") as question:
            question.return_value = Button.Cancel
            self.window._load()
            pick.assert_not_called()
            question.return_value = Button.Discard
            self.window._load()
        self.assertEqual(self.window._workspace.current_settings.gap_px, 1)
        self.assertEqual(self._close(), (False, True))

    def test_ctrl_s_saves(self):
        self.window._project_path = str(self.project)
        self.window.show()
        self.window.activateWindow()
        self._wait(self.window.isActiveWindow)
        QTest.keyClick(self.window._workspace, Qt.Key.Key_S,
                       Qt.KeyboardModifier.ControlModifier)
        self.assertTrue(self.project.exists())
        self.window.hide()

    def test_collection_shows_thumbnail_once_loaded(self):
        path = self._image()
        collection = self.window._collection
        collection.add_image(path)
        collection.add_image(path)
        self.assertEqual(collection.paths(), [path])
        self._wait(lambda: thumbnail_cache.get(path, THUMB) is not None)
        icon = collection._list.item(0).icon().pixmap(THUMB, THUMB)
        self.assertEqual(
            icon.toImage().pixelColor(icon.width() // 2, icon.height() // 2)
            .getRgb()[:3], (255, 0, 0))


class ThumbnailLoaderTests(_TestCase):
    def test_request_does_not_block(self):
        loader = ThumbnailLoader()
        self.addCleanup(loader.shutdown)
        path = self._image()
        release = threading.Event()
        self.addCleanup(release.set)
        original = loader_module.load_qimage
        threads = []

        def slow(*args):
            threads.append(threading.current_thread())
            release.wait(10)
            return original(*args)

        with patch.object(loader_module, "load_qimage", slow):
            self.assertIsNone(loader.request(path, 64))
            self.assertIsNone(loader.request(path, 64))
            release.set()
            self._wait(lambda: loader.request(path, 64) is not None)
        self.assertEqual(len(threads), 1)
        self.assertIsNot(threads[0], threading.main_thread())

    def test_failed_file_is_retried_only_after_it_changed(self):
        loader = ThumbnailLoader()
        self.addCleanup(loader.shutdown)
        path = str(self.dir / "a.png")
        finished = []
        loader.ready.connect(lambda *args: finished.append(args))
        loader.request(path, 64)
        self._wait(lambda: finished)
        self.assertTrue(loader.has_failed(path, 64))
        loader.request(path, 64)
        self.assertFalse(loader._pending)
        self._image()
        self._wait(lambda: loader.request(path, 64) is not None)

    def test_shutdown_drops_queued_work(self):
        loader = ThumbnailLoader()
        for i in range(50):
            loader.request(self._image(f"{i}.png"), 64)
        loader.shutdown()
        self.assertIsNone(loader.request(self._image("late.png"), 64))
        self.assertFalse(loader._pending)

    def test_workspace_repaints_when_preview_is_loaded(self):
        path = self._image()
        workspace = CollageWorkspace()
        workspace.resize(920, 620)
        leaf = all_leaves(workspace._root)[0]
        workspace._root = update_leaf_image(
            workspace._root, leaf.id, ImageState(path=path))
        workspace._compute_layout()

        def corner():
            rect = workspace._cells[0].rect
            return workspace.grab().toImage().pixelColor(
                rect.left() + 20, rect.top() + 20).getRgb()[:3]

        self.assertNotEqual(corner(), (255, 0, 0))
        with patch.object(workspace, "update") as update:
            self._wait(lambda: update.called)
        self.assertIsNotNone(thumbnail_loader.request(path, THUMB_MAX))
        self.assertEqual(corner(), (255, 0, 0))


if __name__ == "__main__":
    unittest.main()
