import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image
from PySide6.QtCore import QPoint, QPointF, QSettings
from PySide6.QtWidgets import QApplication

import main_window
import widgets.collage_workspace as collage_workspace
from main_window import MainWindow
from models.bsp_tree import (
    ImageState, all_leaves, update_leaf_image,
)
from utils.image_utils import resize_visible, thumbnail_cache
from widgets.collage_workspace import CollageWorkspace
from widgets.export_dialog import ExportDialog

RED = (255, 0, 0)
WHITE = (255, 255, 255)


class _WheelEvent:
    def __init__(self, position, delta):
        self._position = position
        self._delta = delta

    def position(self):
        return QPointF(self._position)

    def angleDelta(self):
        return self._delta


class RegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        # Keep the tests away from the user's real settings
        QSettings.setDefaultFormat(QSettings.Format.IniFormat)
        for module in ("main_window", "widgets.export_dialog",
                       "widgets.collection_panel"):
            patcher = patch(f"{module}.QSettings", self._settings)
            patcher.start()
            self.addCleanup(patcher.stop)
        ExportDialog._session_params = None
        self.addCleanup(setattr, ExportDialog, "_session_params", None)

    def _settings(self, _org, app):
        return QSettings(str(self.dir / f"{app}.ini"), QSettings.Format.IniFormat)

    def _image(self, size=(40, 20), color=RED):
        path = str(self.dir / f"{size[0]}x{size[1]}.png")
        Image.new("RGB", size, color).save(path)
        thumbnail_cache.load(path, collage_workspace.THUMB_MAX)
        self.addCleanup(thumbnail_cache.invalidate, path)
        return path

    def _workspace(self, **image):
        workspace = CollageWorkspace()
        workspace.resize(920, 620)
        self._place(workspace, **image)
        workspace._undo_stack.clear()
        workspace._push_undo()
        workspace._compute_layout()
        return workspace

    @staticmethod
    def _place(workspace, **image):
        leaf = all_leaves(workspace._root)[0]
        workspace._root = update_leaf_image(
            workspace._root, leaf.id, ImageState(**image))

    @staticmethod
    def _zoom(workspace):
        return all_leaves(workspace._root)[0].image.zoom

    def _scroll(self, workspace, dx=0, dy=120):
        workspace.wheelEvent(_WheelEvent(
            workspace._cells[0].rect.center(), QPoint(dx, dy)))
        workspace._compute_layout()

    # -- Mouse wheel ---------------------------------------------------

    def test_horizontal_scroll_does_not_zoom(self):
        workspace = self._workspace(path=self._image())
        self._scroll(workspace, dx=120, dy=0)
        self.assertEqual(self._zoom(workspace), 1.0)

    def test_fast_wheel_ticks_are_one_undo_step(self):
        workspace = self._workspace(path=self._image())
        with patch.object(collage_workspace.time, "monotonic", return_value=1.0):
            for _ in range(5):
                self._scroll(workspace)
        self.assertGreater(self._zoom(workspace), 1.5)
        workspace.undo()
        self.assertEqual(self._zoom(workspace), 1.0)

    def test_slow_wheel_ticks_are_separate_undo_steps(self):
        workspace = self._workspace(path=self._image())
        for now in (1.0, 5.0):
            with patch.object(collage_workspace.time, "monotonic", return_value=now):
                self._scroll(workspace)
        workspace.undo()
        self.assertAlmostEqual(self._zoom(workspace), 1.1)

    def test_wheel_at_zoom_limit_keeps_the_initial_undo_step(self):
        workspace = self._workspace(path=self._image(), zoom=10.0)
        with patch.object(collage_workspace.time, "monotonic", return_value=1.0):
            self._scroll(workspace)
            self._scroll(workspace, dy=-120)
        self.assertLess(self._zoom(workspace), 10.0)
        workspace.undo()
        self.assertEqual(self._zoom(workspace), 10.0)

    # -- Preview -------------------------------------------------------

    def test_rotated_portrait_image_covers_its_cell_in_preview(self):
        workspace = self._workspace(path=self._image((20, 40)), rotation=90)
        preview = workspace.grab().toImage()
        cell = workspace._cells[0].rect
        for fx in (0.05, 0.5, 0.95):
            for fy in (0.05, 0.5, 0.95):
                pixel = preview.pixelColor(
                    int(cell.left() + fx * cell.width()),
                    int(cell.top() + fy * cell.height()))
                self.assertEqual(pixel.getRgb()[:3], RED, (fx, fy))

    # -- Loading -------------------------------------------------------

    def test_broken_project_leaves_current_project_untouched(self):
        workspace = self._workspace(path=self._image())
        before = workspace.save_project()
        broken = {"settings": {"aspect_w": 1, "aspect_h": 1, "gap_px": 9}}
        with self.assertRaises(KeyError):
            workspace.load_project(broken)
        self.assertEqual(workspace.save_project(), before)

    # -- Export --------------------------------------------------------

    def test_gap_scales_with_export_size(self):
        workspace = self._workspace(path=self._image())
        leaf = all_leaves(workspace._root)[1]
        workspace._root = update_leaf_image(
            workspace._root, leaf.id, ImageState(path=self._image()))
        workspace._settings.gap_px = 60
        for width in (1920, 3840):
            image = workspace.export_image(width, width * 2 // 3, False)
            row = [image.getpixel((x, width // 3))
                   for x in range(width // 4, width * 3 // 4)]
            self.assertEqual(row.count(WHITE), 60 * width // 1920)

    def test_empty_cells_export_as_background(self):
        image = CollageWorkspace().export_image(60, 40, False)
        self.assertEqual(image.getpixel((10, 10)), WHITE)

    def test_missing_image_is_reported(self):
        missing = str(self.dir / "missing.png")
        workspace = self._workspace(path=missing)
        workspace.export_image(60, 40, False)
        self.assertEqual(workspace.export_errors, [missing])
        self._place(workspace, path=self._image())
        workspace.export_image(60, 40, False)
        self.assertEqual(workspace.export_errors, [])

    def test_resize_visible_matches_full_resize(self):
        source = Image.radial_gradient("L").convert("RGBA")
        full = source.resize((1000, 1000), Image.LANCZOS)
        part, position = resize_visible(source, (1000, 1000), (-300, -200), (100, 80))
        self.assertEqual((part.size, position), ((100, 80), (0, 0)))
        expected = full.crop((300, 200, 400, 280))
        for x, y in ((0, 0), (50, 40), (99, 79)):
            for a, b in zip(part.getpixel((x, y)), expected.getpixel((x, y))):
                self.assertAlmostEqual(a, b, delta=2)

    def test_resize_visible_outside_clip(self):
        source = Image.new("RGBA", (10, 10))
        self.assertIsNone(resize_visible(source, (10, 10), (50, 0), (20, 20)))

    def _export(self, path, missing=False, **params):
        window = MainWindow()
        self.addCleanup(window.deleteLater)
        image = str(self.dir / "missing.png") if missing else self._image()
        self._place(window._workspace, path=image)
        params = {"path": str(path), "width": 60, "height": 40,
                  "transparent": False, **params}
        # Replace the whole dialog: patching methods of a Qt class crashes
        # some PySide6 versions.
        with patch.object(main_window, "ExportDialog") as dialog, \
                patch.object(main_window, "QMessageBox") as box:
            dialog.return_value.exec.return_value = dialog.DialogCode.Accepted
            dialog.return_value.get_params.return_value = params
            window._export()
        return box

    def test_tiff_compression_is_applied(self):
        expected = {"none": "raw", "lzw": "tiff_lzw",
                    "deflate": "tiff_adobe_deflate", "packbits": "packbits"}
        for name, stored in expected.items():
            with self.subTest(name):
                path = self.dir / f"{name}.tiff"
                self._export(path, format="TIFF", compression=name)
                with Image.open(path) as image:
                    self.assertEqual(image.info["compression"], stored)

    def test_export_warns_about_missing_images(self):
        box = self._export(self.dir / "a.png", missing=True,
                           format="PNG", compress_level=6)
        box.warning.assert_called_once()
        box.information.assert_not_called()

    # -- Export dialog -------------------------------------------------

    def test_preset_format_selects_matching_options_and_extension(self):
        path = str(self.dir / "x.png")
        dialog = ExportDialog(3, 2, str(self.dir), preset_params={
            "format": "PNG", "path": path, "requested_path": path})
        self.assertEqual(dialog._stack.currentIndex(),
                         ExportDialog.FORMATS.index("PNG"))
        self.assertEqual(dialog._path_edit.text(), path)

    def test_format_change_keeps_dots_in_file_name(self):
        dialog = ExportDialog(3, 2, str(self.dir))
        dialog._path_edit.setText(str(self.dir / "Trip.2024"))
        dialog._fmt_combo.setCurrentText("PNG")
        self.assertEqual(Path(dialog._path_edit.text()).name, "Trip.2024.png")
        dialog._fmt_combo.setCurrentText("WebP")
        self.assertEqual(Path(dialog._path_edit.text()).name, "Trip.2024.webp")


if __name__ == "__main__":
    unittest.main()
