import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image
from PySide6.QtCore import QMimeData, QPoint, QPointF, QRect, QUrl
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QApplication

import widgets.collage_workspace as collage_workspace
from models.bsp_tree import (
    ImageState,
    SplitDirection,
    all_leaves,
    node_to_dict,
    split_leaf,
    update_leaf_image,
)
from utils.image_utils import thumbnail_cache
from widgets.collage_workspace import CollageWorkspace


class _Action:
    def __init__(self, text):
        self.text = text

    def setEnabled(self, _enabled):
        pass

    def setCheckable(self, _checkable):
        pass

    def setChecked(self, _checked):
        pass


class _Menu:
    chosen_text = "Split Left | Right"

    def __init__(self, _parent):
        self.actions = []

    def addAction(self, text):
        action = _Action(text)
        self.actions.append(action)
        return action

    def addSeparator(self):
        pass

    def exec(self, _position):
        return next(
            (action for action in self.actions if action.text == self.chosen_text),
            None,
        )


class _ContextEvent:
    def __init__(self, position):
        self._position = position

    def pos(self):
        return self._position

    def globalPos(self):
        return self._position


class _WheelEvent:
    def __init__(self, position):
        self._position = position

    def position(self):
        return QPointF(self._position)

    def angleDelta(self):
        return QPoint(0, 120)


class _DropEvent:
    def __init__(self, position, path):
        self._position = position
        self._mime_data = QMimeData()
        self._mime_data.setUrls([QUrl.fromLocalFile(path)])
        self.accepted = False

    def position(self):
        return QPointF(self._position)

    def mimeData(self):
        return self._mime_data

    def acceptProposedAction(self):
        self.accepted = True


class CollageWorkspaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()

    def tearDown(self):
        thumbnail_cache.invalidate(str(Path(self.temp_dir.name) / "image.png"))
        self.temp_dir.cleanup()

    def _image_path(self, color):
        path = str(Path(self.temp_dir.name) / "image.png")
        Image.new("RGBA", (4, 4), color).save(path)
        thumbnail_cache.load(path, collage_workspace.THUMB_MAX)
        return path

    def test_context_menu_split_is_undoable_and_redoable(self):
        workspace = CollageWorkspace()
        workspace.resize(640, 480)
        workspace._compute_layout()
        position = workspace._cells[0].rect.center()

        with patch.object(collage_workspace, "QMenu", _Menu):
            workspace.contextMenuEvent(_ContextEvent(position))

        self.assertEqual(len(all_leaves(workspace._root)), 3)
        workspace.undo()
        self.assertEqual(len(all_leaves(workspace._root)), 2)
        workspace.redo()
        self.assertEqual(len(all_leaves(workspace._root)), 3)

    def test_loaded_project_is_undoable(self):
        workspace = CollageWorkspace()
        saved = workspace.save_project()
        first_leaf = all_leaves(workspace._root)[0]
        saved["tree"] = node_to_dict(
            split_leaf(workspace._root, first_leaf.id, SplitDirection.VERTICAL)
        )
        workspace.load_project(saved)

        self.assertEqual(len(all_leaves(workspace._root)), 3)
        workspace.undo()
        self.assertEqual(len(all_leaves(workspace._root)), 2)

    def test_rotated_image_does_not_change_painter_transform(self):
        path = self._image_path((255, 0, 0, 255))
        workspace = CollageWorkspace()
        painter_image = QImage(20, 20, QImage.Format.Format_ARGB32)
        painter_image.fill(QColor("black"))
        painter = QPainter(painter_image)
        original_transform = painter.transform()

        try:
            workspace._draw_image(
                painter, ImageState(path=path, rotation=90), QRect(2, 2, 16, 16)
            )
            self.assertEqual(painter.transform(), original_transform)
        finally:
            painter.end()

    def test_dropped_image_is_undoable_and_redoable(self):
        path = self._image_path((255, 0, 0, 255))
        workspace = CollageWorkspace()
        workspace.resize(640, 480)
        workspace._compute_layout()
        position = workspace._cells[0].rect.center()
        event = _DropEvent(position, path)

        workspace.dropEvent(event)

        self.assertTrue(event.accepted)
        self.assertEqual(Path(all_leaves(workspace._root)[0].image.path), Path(path))
        workspace.undo()
        self.assertIsNone(all_leaves(workspace._root)[0].image)
        workspace.redo()
        self.assertEqual(Path(all_leaves(workspace._root)[0].image.path), Path(path))

    def test_zoom_is_undoable_and_redoable(self):
        path = self._image_path((255, 0, 0, 255))
        workspace = CollageWorkspace()
        workspace.resize(640, 480)
        first_leaf = all_leaves(workspace._root)[0]
        workspace._root = update_leaf_image(
            workspace._root, first_leaf.id, ImageState(path=path)
        )
        workspace._push_undo()
        workspace._compute_layout()
        position = workspace._cells[0].rect.center()

        workspace.wheelEvent(_WheelEvent(position))

        self.assertAlmostEqual(all_leaves(workspace._root)[0].image.zoom, 1.1)
        workspace.undo()
        self.assertEqual(all_leaves(workspace._root)[0].image.zoom, 1.0)
        workspace.redo()
        self.assertAlmostEqual(all_leaves(workspace._root)[0].image.zoom, 1.1)

    def test_opaque_export_composites_transparency_on_background(self):
        path = self._image_path((255, 0, 0, 0))
        workspace = CollageWorkspace()
        workspace._settings.background = QColor("#00ff00")
        leaf = all_leaves(workspace._root)[0]
        workspace._root = update_leaf_image(
            workspace._root, leaf.id, ImageState(path=path)
        )

        result = workspace.export_image(width=4, height=2, transparent=False)

        self.assertEqual(result.getpixel((0, 0)), (0, 255, 0))

    def test_transparent_export_preserves_source_alpha(self):
        path = self._image_path((255, 0, 0, 128))
        workspace = CollageWorkspace()
        leaf = all_leaves(workspace._root)[0]
        workspace._root = update_leaf_image(
            workspace._root, leaf.id, ImageState(path=path)
        )

        result = workspace.export_image(width=4, height=2, transparent=True)

        self.assertEqual(result.getpixel((0, 0)), (255, 0, 0, 128))


if __name__ == "__main__":
    unittest.main()
