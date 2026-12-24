import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image
from PySide6.QtCore import QEvent, QPoint, QPointF, QSettings, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication

import widgets.collage_workspace as collage_workspace
import widgets.collection_panel as collection_panel
from main_window import MainWindow
from models.bsp_tree import ImageState, all_leaves, update_leaf_image
from models.floating_image import FloatingImage
from tests.test_collage_workspace import (
    _ContextEvent, _DropEvent, _Menu, _WheelEvent,
)
from utils.image_utils import thumbnail_cache
from widgets.collage_workspace import CollageWorkspace

RED = (255, 0, 0)
BLUE = (0, 0, 255)
WHITE = (255, 255, 255)
EMPTY = (0, 0, 0, 0)
INSERT = "Als frei schwebend einfügen"


class FreeFloatTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.red = self._image("red.png", RED)
        self.blue = self._image("blue.png", BLUE)

    def _image(self, name, color):
        path = str(self.dir / name)
        Image.new("RGB", (30, 20), color).save(path)
        thumbnail_cache.load(path, collage_workspace.THUMB_MAX)
        self.addCleanup(thumbnail_cache.invalidate, path)
        return path

    def _workspace(self, cells=(), floats=()):
        workspace = CollageWorkspace()
        workspace.resize(920, 620)
        for leaf, path in zip(all_leaves(workspace._root), cells):
            workspace._root = update_leaf_image(
                workspace._root, leaf.id, ImageState(path=path))
        workspace._floats = list(floats)
        workspace._undo_stack.clear()
        workspace._push_undo()
        workspace._compute_layout()
        return workspace

    @staticmethod
    def _cells(workspace):
        return [leaf.image and Path(leaf.image.path).name
                for leaf in all_leaves(workspace._root)]

    @staticmethod
    def _names(workspace):
        return [Path(image.path).name for image in workspace._floats]

    @staticmethod
    def _cell_center(workspace, index=0):
        workspace._compute_layout()
        return workspace._cells[index].rect.center()

    def _choose(self, workspace, text, position):
        with patch.object(collage_workspace, "QMenu", _Menu), \
                patch.object(_Menu, "chosen_text", text):
            workspace.contextMenuEvent(_ContextEvent(position))

    def _toggle_all(self, workspace, on):
        settings = workspace.current_settings
        settings.free_float = on
        workspace.apply_settings(settings)

    # -- Independence from the grid --------------------------------------

    def test_floating_image_leaves_its_cell_free_for_a_new_image(self):
        workspace = self._workspace(cells=[self.red])
        center = self._cell_center(workspace)
        self._choose(workspace, "Free Float", center)
        self.assertEqual(self._cells(workspace), [None, None])
        self.assertEqual(self._names(workspace), ["red.png"])

        # Drop right onto the floating image: it goes to the cell below
        workspace.dropEvent(_DropEvent(center, self.blue))
        self.assertEqual(self._cells(workspace), ["blue.png", None])
        self.assertEqual(self._names(workspace), ["red.png"])

        workspace.undo()
        self.assertEqual(self._cells(workspace), [None, None])
        self.assertEqual(self._names(workspace), ["red.png"])
        workspace.undo()
        self.assertEqual(self._cells(workspace), ["red.png", None])
        self.assertEqual(self._names(workspace), [])

    def test_removing_the_former_cell_keeps_the_floating_image(self):
        workspace = self._workspace(cells=[self.red])
        self._choose(workspace, "Free Float", self._cell_center(workspace))
        canvas = workspace._canvas_rect()
        self._choose(workspace, "Remove Cell",
                     canvas.topLeft() + QPoint(5, 5))
        self.assertEqual(len(all_leaves(workspace._root)), 1)
        self.assertEqual(self._names(workspace), ["red.png"])

    def test_unchecking_free_float_returns_image_to_its_empty_cell(self):
        workspace = self._workspace(cells=[self.red])
        center = self._cell_center(workspace)
        self._choose(workspace, "Free Float", center)
        self._choose(workspace, "Free Float", center)
        self.assertEqual(self._cells(workspace), ["red.png", None])
        self.assertEqual(self._names(workspace), [])

    def test_image_never_replaces_the_image_of_an_occupied_cell(self):
        workspace = self._workspace(cells=[self.red])
        center = self._cell_center(workspace)
        self._choose(workspace, "Free Float", center)
        workspace.dropEvent(_DropEvent(center, self.blue))
        self.assertIsNone(workspace._dock_target(workspace._floats[0]))
        self._choose(workspace, "Free Float", center)
        self.assertEqual(self._cells(workspace), ["blue.png", None])
        self.assertEqual(self._names(workspace), ["red.png"])

    # -- Free Float (all) ------------------------------------------------

    def test_toggle_all_floats_and_returns_images(self):
        workspace = self._workspace(cells=[self.red, self.blue])
        self._toggle_all(workspace, True)
        self.assertEqual(self._cells(workspace), [None, None])
        self.assertEqual(self._names(workspace), ["red.png", "blue.png"])
        workspace.dropEvent(_DropEvent(self._cell_center(workspace), self.red))
        self.assertEqual(self._cells(workspace), [None, None])
        self._toggle_all(workspace, False)
        self.assertEqual(self._cells(workspace), ["red.png", "blue.png"])
        self.assertEqual(self._names(workspace), ["red.png"])

    # -- Editing ---------------------------------------------------------

    def test_wheel_zoom_is_undoable_and_redoable(self):
        workspace = self._workspace(floats=[FloatingImage(self.red)])
        workspace.wheelEvent(_WheelEvent(workspace._canvas_rect().center()))
        self.assertAlmostEqual(workspace._floats[0].zoom, 1.1)
        workspace.undo()
        self.assertEqual(workspace._floats[0].zoom, 1.0)
        workspace.redo()
        self.assertAlmostEqual(workspace._floats[0].zoom, 1.1)

    def test_drag_moves_image_and_is_undoable(self):
        workspace = self._workspace(floats=[FloatingImage(self.red)])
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
        self.assertAlmostEqual(workspace._floats[0].x, 0.6, places=2)
        workspace.undo()
        self.assertEqual(workspace._floats[0].x, 0.5)

    def test_context_menu_actions(self):
        workspace = self._workspace(
            floats=[FloatingImage(self.red), FloatingImage(self.blue)])
        center = workspace._canvas_rect().center()
        self._choose(workspace, "Send to Back", center)
        self.assertEqual(self._names(workspace), ["blue.png", "red.png"])
        self._choose(workspace, "Rotate 90° CW", center)
        self.assertEqual(workspace._floats[1].rotation, 90)
        self._choose(workspace, "Remove Image", center)
        self.assertEqual(self._names(workspace), ["blue.png"])

    def test_unreadable_image_can_still_be_removed(self):
        workspace = self._workspace(
            floats=[FloatingImage(str(self.dir / "missing.png"))])
        self._choose(workspace, "Remove Image", workspace._canvas_rect().center())
        self.assertEqual(workspace._floats, [])

    # -- Frame -----------------------------------------------------------

    def test_frame_follows_gap_and_can_be_turned_off(self):
        workspace = self._workspace(
            cells=[self.blue, self.blue],
            floats=[FloatingImage(self.red, x=0.25)])

        def pixels(transparent=False):
            # The image starts at x = 212; look beyond, in and behind the frame
            image = workspace.export_image(1920, 1280, transparent)
            return [image.getpixel((x, 640)) for x in (160, 190, 220)]

        self.assertEqual(pixels(), [BLUE, BLUE, RED])
        workspace._settings.gap_px = 40
        self.assertEqual(pixels(), [BLUE, WHITE, RED])
        self.assertEqual(pixels(True), [(*BLUE, 255), EMPTY, (*RED, 255)])

        preview = workspace.grab().toImage()
        canvas = workspace._canvas_rect()
        shown = [preview.pixelColor(
            canvas.left() + x * canvas.width() // 1920,
            canvas.center().y()).getRgb()[:3] for x in (160, 190, 220)]
        self.assertEqual(shown, [BLUE, WHITE, RED])

        self._choose(workspace, "Show Frame",
                     canvas.topLeft() + QPoint(canvas.width() // 4,
                                               canvas.height() // 2))
        self.assertFalse(workspace._floats[0].frame)
        self.assertEqual(pixels(), [BLUE, BLUE, RED])

    # -- Export and project files ----------------------------------------

    def test_order_controls_export(self):
        for paths, expected in (((self.red, self.blue), BLUE),
                                ((self.blue, self.red), RED)):
            workspace = self._workspace(floats=map(FloatingImage, paths))
            image = workspace.export_image(300, 200, False)
            self.assertEqual(image.getpixel((150, 100)), expected)

    def test_missing_floating_image_is_reported(self):
        missing = str(self.dir / "missing.png")
        workspace = self._workspace(floats=[FloatingImage(missing)])
        workspace.export_image(60, 40, False)
        self.assertEqual(workspace.export_errors, [missing])

    def test_project_round_trip(self):
        workspace = self._workspace(cells=[self.blue], floats=[
            FloatingImage(self.red, x=0.3, zoom=2.0, rotation=90, frame=False)])
        self._toggle_all(workspace, True)
        other = CollageWorkspace()
        other.load_project(workspace.save_project())
        self.assertEqual(other._floats, workspace._floats)
        self.assertEqual(self._cells(other), [None, None])
        self.assertTrue(other._settings.free_float)

    def test_older_project_with_floats_in_cells_is_converted(self):
        def leaf(cell_id, path, **extra):
            return {"type": "leaf", "id": cell_id,
                    "image": {"path": path, **extra}}

        def project(free_float):
            return {
                "settings": {"free_float": free_float},
                "tree": {
                    "type": "split", "id": "s", "direction": "horizontal",
                    "ratio": 0.5,
                    "first": leaf("a", self.red, free_float=True, layer=2,
                                  float_x=0.2, float_y=0.7),
                    "second": leaf("b", self.blue, free_float=False),
                },
            }

        workspace = CollageWorkspace()
        workspace.load_project(project(False))
        self.assertEqual(self._cells(workspace), [None, "blue.png"])
        image, = workspace._floats
        self.assertEqual((image.x, image.y, image.home), (0.2, 0.7, "a"))

        workspace.load_project(project(True))
        self.assertEqual(self._cells(workspace), [None, None])
        self.assertEqual(self._names(workspace), ["blue.png", "red.png"])
        self.assertEqual((workspace._floats[0].x, workspace._floats[0].y),
                         (0.75, 0.5))

    # -- Collection ------------------------------------------------------

    def test_insert_from_collection_as_floating(self):
        settings = patch("main_window.QSettings", lambda _org, app: QSettings(
            str(self.dir / f"{app}.ini"), QSettings.Format.IniFormat))
        with settings, patch.object(collection_panel, "QSettings",
                                    lambda _org, app: QSettings(
                                        str(self.dir / f"{app}.ini"),
                                        QSettings.Format.IniFormat)):
            window = MainWindow()
        self.addCleanup(window.deleteLater)
        window.resize(1200, 700)
        window._collection.set_paths([self.red, self.blue])
        images = window._collection._list
        images.doItemsLayout()
        workspace = window._workspace
        images.item(0).setSelected(True)
        images.item(1).setSelected(True)
        position = images.visualItemRect(images.item(0)).center()
        with patch.object(collection_panel, "QMenu", _Menu), \
                patch.object(_Menu, "chosen_text", INSERT):
            images.contextMenuEvent(_ContextEvent(position))
        self.assertEqual(self._names(workspace), ["red.png", "blue.png"])
        self.assertNotEqual(workspace._floats[0].x, workspace._floats[1].x)
        self.assertEqual(self._cells(workspace), [None, None])
        workspace.undo()
        self.assertEqual(workspace._floats, [])


if __name__ == "__main__":
    unittest.main()
