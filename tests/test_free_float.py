import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication

import widgets.collage_workspace as collage_workspace
from models.bsp_tree import ImageState, all_leaves, update_leaf_image
from tests.test_collage_workspace import _ContextEvent, _Menu, _WheelEvent
from utils.image_utils import thumbnail_cache
from widgets.collage_workspace import CollageWorkspace

RED = (255, 0, 0)
BLUE = (0, 0, 255)


class FreeFloatTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)

    def _image(self, name, color):
        path = str(self.dir / name)
        Image.new("RGB", (30, 20), color).save(path)
        thumbnail_cache.load(path, collage_workspace.THUMB_MAX)
        self.addCleanup(thumbnail_cache.invalidate, path)
        return path

    def _workspace(self, *images):
        workspace = CollageWorkspace()
        workspace.resize(920, 620)
        for leaf, image in zip(all_leaves(workspace._root), images):
            workspace._root = update_leaf_image(workspace._root, leaf.id, image)
        workspace._undo_stack.clear()
        workspace._push_undo()
        workspace._compute_layout()
        return workspace

    def _floating(self, **changes):
        values = {"path": self._image("a.png", RED), "free_float": True,
                  "float_x": 0.5, "float_y": 0.5, **changes}
        return ImageState(**values)

    @staticmethod
    def _images(workspace):
        return [leaf.image for leaf in all_leaves(workspace._root) if leaf.image]

    def _choose(self, workspace, text, position):
        with patch.object(collage_workspace, "QMenu", _Menu), \
                patch.object(_Menu, "chosen_text", text):
            workspace.contextMenuEvent(_ContextEvent(position))

    def test_wheel_zoom_is_undoable_and_redoable(self):
        workspace = self._workspace(self._floating())
        workspace.wheelEvent(_WheelEvent(workspace._canvas_rect().center()))
        self.assertAlmostEqual(self._images(workspace)[0].zoom, 1.1)
        workspace.undo()
        self.assertEqual(self._images(workspace)[0].zoom, 1.0)
        workspace.redo()
        self.assertAlmostEqual(self._images(workspace)[0].zoom, 1.1)

    def test_drag_moves_image_and_is_undoable(self):
        workspace = self._workspace(self._floating())
        canvas = workspace._canvas_rect()
        start = canvas.center()
        end = start + QPoint(canvas.width() // 10, 0)
        for kind, handler, position in (
            (QEvent.Type.MouseButtonPress, workspace.mousePressEvent, start),
            (QEvent.Type.MouseMove, workspace.mouseMoveEvent, end),
            (QEvent.Type.MouseButtonRelease, workspace.mouseReleaseEvent, end),
        ):
            handler(QMouseEvent(
                kind, QPointF(position), QPointF(position),
                Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.NoModifier))
        self.assertAlmostEqual(self._images(workspace)[0].float_x, 0.6, places=2)
        workspace.undo()
        self.assertEqual(self._images(workspace)[0].float_x, 0.5)

    def test_split_offsets_the_copy_and_keeps_it_on_the_canvas(self):
        for start in (0.5, 1.0):
            with self.subTest(start):
                workspace = self._workspace(
                    self._floating(float_x=start, float_y=start))
                rect = workspace._floating_rect(
                    all_leaves(workspace._root)[0], workspace._canvas_rect())
                inside = (rect.topLeft() + QPointF(5, 5)).toPoint()
                self._choose(workspace, "Split Top | Bottom", inside)
                first, second = self._images(workspace)
                self.assertNotEqual((first.float_x, first.float_y),
                                    (second.float_x, second.float_y))
                self.assertLessEqual(max(second.float_x, second.float_y), 1.0)

    def test_reset_moves_image_back_to_its_cell(self):
        workspace = self._workspace(self._floating(zoom=2.0))
        self._choose(workspace, "Reset Pan / Zoom",
                     workspace._canvas_rect().center())
        workspace._compute_layout()
        image = self._images(workspace)[0]
        self.assertEqual((image.zoom, image.float_x, image.float_y),
                         (1.0, None, None))
        rect = workspace._floating_rect(
            all_leaves(workspace._root)[0], workspace._canvas_rect())
        self.assertTrue(workspace._cells[0].rect.contains(rect.center().toPoint()))

    def test_layer_order_controls_export(self):
        for red_layer, expected in ((1, RED), (-1, BLUE)):
            with self.subTest(red_layer):
                workspace = self._workspace(
                    self._floating(layer=red_layer),
                    self._floating(path=self._image("b.png", BLUE)))
                image = workspace.export_image(300, 200, False)
                self.assertEqual(image.getpixel((150, 100)), expected)

    def test_missing_floating_image_is_reported(self):
        missing = str(self.dir / "missing.png")
        workspace = self._workspace(self._floating(path=missing))
        workspace.export_image(60, 40, False)
        self.assertEqual(workspace.export_errors, [missing])

    def test_project_round_trip(self):
        workspace = self._workspace(self._floating(float_x=0.3, layer=4))
        workspace._settings.free_float = True
        other = CollageWorkspace()
        other.load_project(workspace.save_project())
        self.assertEqual(self._images(other), self._images(workspace))
        self.assertTrue(other._settings.free_float)


if __name__ == "__main__":
    unittest.main()
