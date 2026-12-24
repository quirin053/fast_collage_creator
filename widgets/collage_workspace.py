"""
Collage workspace widget.

Responsibilities:
  - Render the BSP-tree layout (cells + images) using QPainter
  - Allow draggable borders (shared borders move together; Shift = single)
  - Allow pan/zoom of images within their cells (mouse drag + scroll)
  - Accept image drops onto cells
  - Provide a context-menu to split/remove cells, clear/rotate images
  - Provide undo/redo via a simple snapshot stack
"""
from __future__ import annotations

import copy
import time
from dataclasses import dataclass, replace
from typing import Optional

from PySide6.QtCore import (
    QPoint, QPointF, QRect, QRectF, Qt, Signal,
)
from PySide6.QtGui import (
    QBrush, QColor, QContextMenuEvent, QCursor, QDragEnterEvent,
    QDragMoveEvent, QDropEvent, QKeyEvent, QMouseEvent, QPainter,
    QPen, QPixmap, QWheelEvent,
)
from PySide6.QtWidgets import QApplication, QMenu, QWidget

from models.bsp_tree import (
    ImageState, LeafNode, Node, SplitDirection, SplitNode,
    all_leaves, find_valid_crossing, find_node,
    make_default_tree,
    node_from_dict, node_to_dict,
    remove_leaf, rotate_split, split_leaf, try_merge_borders,
    update_leaf_image,
)
from models.floating_image import (
    FloatingImage, float_from_dict, float_to_dict, migrate_cell_floats,
)
from utils.image_utils import resize_visible, thumbnail_cache
from utils.thumbnail_loader import thumbnail_loader
from widgets.settings_bar import CanvasSettings

# -----------------------------------------------------------------------
# Constants
# -----------------------------------------------------------------------
HIT_RADIUS = 6        # pixels – how close to a border the cursor must be
ALIGN_TOL = 2         # pixels – tolerance for grouping co-linear borders
SNAP_TOL = 6          # pixels – tolerance for snap/unify preview during drag
MAX_UNDO = 50         # maximum undo steps
THUMB_MAX = 1024      # max dimension for in-canvas preview thumbnails
FLOAT_SIZE = 0.28     # default size of floating images (fraction of the canvas)
UNDO_MERGE_SECS = 0.6 # wheel ticks closer together than this share one undo step


# -----------------------------------------------------------------------
# Data classes
# -----------------------------------------------------------------------
@dataclass
class BorderInfo:
    """Describes one draggable border produced by a SplitNode."""
    node_id: str
    direction: SplitDirection   # direction of the SPLIT (H=left|right, V=top|bottom)
    # Absolute pixel position of the divider line
    # For HORIZONTAL split: x coordinate of the vertical line
    # For VERTICAL   split: y coordinate of the horizontal line
    position: float
    # The pixel rect of the split node's allocated area
    rect: QRect


@dataclass
class CellInfo:
    """Maps a leaf to its pixel rect in the workspace."""
    node_id: str
    rect: QRect


# -----------------------------------------------------------------------
# Collage Workspace
# -----------------------------------------------------------------------
class CollageWorkspace(QWidget):
    """The central canvas for building the collage."""

    tree_changed = Signal()         # emitted after any structural change

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAcceptDrops(True)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

        self._settings: CanvasSettings = CanvasSettings()
        self._root: Node = make_default_tree()
        self._floats: list[FloatingImage] = []   # back to front
        self._float_all: bool = self._settings.free_float

        # Layout cache (rebuilt on repaint / resize)
        self._cells: list[CellInfo] = []
        self._borders: list[BorderInfo] = []

        # Drag state for borders
        self._dragging_borders: list[BorderInfo] = []
        self._drag_start_pos: float = 0.0         # absolute pixel at drag start
        self._drag_start_ratios: dict[str, float] = {}  # node_id → original ratio
        self._shift_drag: bool = False             # Shift was held at drag start
        self._snap_candidates: list[BorderInfo] = []  # borders that would merge
        self._snap_target_ids: set[str] = set()    # node_ids of snap candidates

        # Drag state for image pan
        self._panning_cell: Optional[str] = None  # leaf node_id
        self._pan_start_mouse: QPoint = QPoint()
        self._pan_start_value: tuple[float, float] = (0.0, 0.0)
        self._floating_drag_id: Optional[str] = None
        self._floating_drag_start: QPoint = QPoint()
        self._floating_start_value: tuple[float, float] = (0.0, 0.0)

        # Hover state
        self._hovered_border: Optional[BorderInfo] = None
        self._hovered_cell: Optional[str] = None

        # Drop highlight
        self._drop_target_cell: Optional[str] = None

        # Undo stack (stores serialised trees)
        self._undo_stack: list[dict] = []
        self._redo_stack: list[dict] = []
        self._undo_merge_key: Optional[str] = None
        self._undo_merge_time: float = 0.0
        self._push_undo()   # save initial state

        # Paths that could not be read during the last export_image() call
        self.export_errors: list[str] = []

        # Repaint when a preview has been loaded in the background
        thumbnail_loader.ready.connect(self._on_thumbnail_ready)

        # Background fill
        self.setAutoFillBackground(True)
        bg = self.palette()
        bg.setColor(self.backgroundRole(), QColor("#3a3a3a"))
        self.setPalette(bg)

    # ===================================================================
    # Public API
    # ===================================================================

    def apply_settings(self, settings: CanvasSettings) -> None:
        self._settings = settings
        if settings.free_float != self._float_all:
            self._float_all = settings.free_float
            self._push_undo()
            if self._float_all:
                self._detach_cells([ln for ln in all_leaves(self._root) if ln.image])
            else:
                for image in list(self._floats):
                    self._dock_float(image, image.home)
            self._push_undo()
            self.tree_changed.emit()
        self._invalidate_layout()

    def undo(self) -> None:
        if len(self._undo_stack) < 2:
            return
        self._undo_merge_key = None
        self._redo_stack.append(self._undo_stack.pop())
        self._restore(self._undo_stack[-1])
        self._invalidate_layout()
        self.tree_changed.emit()

    def redo(self) -> None:
        if not self._redo_stack:
            return
        self._undo_merge_key = None
        state = self._redo_stack.pop()
        self._undo_stack.append(state)
        self._restore(state)
        self._invalidate_layout()
        self.tree_changed.emit()

    def save_project(self) -> dict:
        return {
            "version": 1,
            "settings": {
                "aspect_w":  self._settings.aspect_w,
                "aspect_h":  self._settings.aspect_h,
                "width":     self._settings.width,
                "height":    self._settings.height,
                "gap_px":    self._settings.gap_px,
                "background": self._settings.background.name(),
                "free_float": self._settings.free_float,
            },
            **self._state(),
        }

    @property
    def current_settings(self):
        return self._settings

    def load_project(self, data: dict) -> None:
        from math import gcd
        # Parse everything that can fail first, so that a broken file leaves the
        # current project untouched.
        s = data.get("settings", {})
        tree, floats = data["tree"], data.get("floats")
        if floats is None:      # older file: floating images stored in cells
            tree, floats = migrate_cell_floats(tree, bool(s.get("free_float")))
        else:
            floats = [float_from_dict(d) for d in floats]
        root = node_from_dict(tree)
        # Restore aspect ratio — prefer explicit fields, fall back to deriving
        # from width/height for backward compatibility with old project files.
        if "aspect_w" in s and "aspect_h" in s:
            aspect = (int(s["aspect_w"]), int(s["aspect_h"]))
        else:
            w = int(s.get("width", 1920))
            h = int(s.get("height", 1080))
            g = max(gcd(w, h), 1)
            aspect = (w // g, h // g)
        gap_px = int(s.get("gap_px", 0))
        background = QColor(s.get("background", "#ffffff"))
        free_float = bool(s.get("free_float", False))

        self._push_undo()
        self._settings.set_aspect(*aspect)
        self._settings.gap_px = gap_px
        self._settings.background = background
        self._settings.free_float = self._float_all = free_float
        self._root = root
        self._floats = floats
        self._invalidate_layout()
        self._push_undo()
        self.tree_changed.emit()

    # ===================================================================
    # Layout computation
    # ===================================================================

    def _canvas_rect(self) -> QRect:
        """The pixel rect used for rendering inside the widget."""
        w, h = self.width(), self.height()
        aspect = self._settings.width / max(self._settings.height, 1)
        if w / max(h, 1) > aspect:
            rh = h - 20
            rw = int(rh * aspect)
        else:
            rw = w - 20
            rh = int(rw / aspect)
        rx = (w - rw) // 2
        ry = (h - rh) // 2
        return QRect(rx, ry, rw, rh)

    def _compute_layout(self) -> None:
        self._cells = []
        self._borders = []
        self._traverse(self._root, self._canvas_rect())

    def _traverse(self, node: Node, rect: QRect) -> None:
        if isinstance(node, LeafNode):
            self._cells.append(CellInfo(node.id, QRect(rect)))
            return
        # SplitNode
        if node.direction == SplitDirection.HORIZONTAL:
            # Vertical divider line  (left | right)
            split_x = rect.left() + node.ratio * rect.width()
            self._borders.append(BorderInfo(
                node_id=node.id,
                direction=SplitDirection.HORIZONTAL,
                position=split_x,
                rect=QRect(rect),
            ))
            left_rect = QRect(rect.left(), rect.top(),
                              int(split_x - rect.left()), rect.height())
            right_rect = QRect(int(split_x), rect.top(),
                               rect.right() - int(split_x) + 1, rect.height())
            self._traverse(node.first, left_rect)
            self._traverse(node.second, right_rect)
        else:
            # Horizontal divider line (top / bottom)
            split_y = rect.top() + node.ratio * rect.height()
            self._borders.append(BorderInfo(
                node_id=node.id,
                direction=SplitDirection.VERTICAL,
                position=split_y,
                rect=QRect(rect),
            ))
            top_rect = QRect(rect.left(), rect.top(),
                             rect.width(), int(split_y - rect.top()))
            bottom_rect = QRect(rect.left(), int(split_y),
                                rect.width(), rect.bottom() - int(split_y) + 1)
            self._traverse(node.first, top_rect)
            self._traverse(node.second, bottom_rect)

    def _invalidate_layout(self) -> None:
        self._cells = []
        self._borders = []
        self.update()

    # ===================================================================
    # Painting
    # ===================================================================

    def paintEvent(self, _event) -> None:  # noqa: N802
        self._compute_layout()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        canvas = self._canvas_rect()

        # -- Canvas background (gap colour)
        gap_colour = self._settings.background
        painter.fillRect(canvas, QBrush(gap_colour))

        gap = self._settings.gap_px
        # Scale gap from export-pixels to widget-pixels
        px_per_export_px = canvas.width() / max(self._settings.width, 1)
        ui_gap = max(1, int(gap * px_per_export_px))

        # -- Draw each cell
        for cell in self._cells:
            cell_rect = cell.rect.adjusted(
                ui_gap // 2, ui_gap // 2,
                -(ui_gap - ui_gap // 2), -(ui_gap - ui_gap // 2),
            )
            if cell_rect.width() < 1 or cell_rect.height() < 1:
                continue

            # Background of empty cell
            painter.fillRect(cell_rect,
                             QBrush(QColor("#555555") if cell.node_id != self._hovered_cell
                                    else QColor("#666666")))

            # Image
            leaf = self._get_leaf(cell.node_id)
            if leaf and leaf.image:
                self._draw_image(painter, leaf.image, cell_rect)
            else:
                # Empty placeholder
                pen = QPen(QColor("#888888"))
                pen.setStyle(Qt.PenStyle.DashLine)
                painter.setPen(pen)
                painter.drawRect(cell_rect.adjusted(2, 2, -2, -2))
                painter.setPen(QColor("#999999"))
                painter.drawText(cell_rect, Qt.AlignmentFlag.AlignCenter,
                                 "Drop image here")

            # Drop highlight overlay
            if cell.node_id == self._drop_target_cell:
                painter.fillRect(cell_rect,
                                 QBrush(QColor(100, 160, 255, 80)))
                pen = QPen(QColor(100, 160, 255), 3)
                painter.setPen(pen)
                painter.drawRect(cell_rect)

        # -- Draw borders
        snap_ids = self._snap_target_ids
        dragging_ids = {b.node_id for b in self._dragging_borders}
        snap_colour = QColor("#44cc88")  # green/cyan for snap preview

        for border in self._borders:
            is_hovered = (
                self._hovered_border is not None
                and self._hovered_border.node_id == border.node_id
            )
            is_dragging = border.node_id in dragging_ids
            is_snap = border.node_id in snap_ids

            if is_snap:
                # Snap candidate: highlight in green
                colour = snap_colour
                width = 3
            elif is_dragging:
                if snap_ids:
                    # Dragged border when snap is active: also green
                    colour = snap_colour
                else:
                    colour = QColor("#ffcc00")
                width = 3
            elif is_hovered:
                colour = QColor("#aaddff")
                width = 2
            else:
                colour = gap_colour
                width = ui_gap

            pen = QPen(colour, width)
            pen.setCapStyle(Qt.PenCapStyle.FlatCap)  # stay inside the canvas
            painter.setPen(pen)
            p = int(border.position)
            r = border.rect
            if border.direction == SplitDirection.HORIZONTAL:
                painter.drawLine(p, r.top(), p, r.bottom())
            else:
                painter.drawLine(r.left(), p, r.right(), p)

        # Floating images are always above the grid and its borders.
        frame = ui_gap if gap > 0 else 0
        for image in self._floats:
            self._draw_floating_image(
                painter, image, canvas, frame if image.frame else 0)

        # -- Canvas border
        pen = QPen(QColor("#222222"), 1)
        painter.setPen(pen)
        painter.drawRect(canvas)

        painter.end()

    def _on_thumbnail_ready(self, _path: str, size: int) -> None:
        if size == THUMB_MAX:
            self.update()

    def _floating_rect(self, image: FloatingImage, canvas: QRect) -> QRectF:
        pixmap = thumbnail_loader.request(image.path, THUMB_MAX)
        if pixmap is None or pixmap.isNull():
            img_w, img_h = 3, 2     # placeholder while loading or if unreadable
        else:
            img_w, img_h = pixmap.width(), pixmap.height()
        if image.rotation in (90, 270):
            img_w, img_h = img_h, img_w

        scale = image.zoom * min(canvas.width() * FLOAT_SIZE / max(img_w, 1),
                                 canvas.height() * FLOAT_SIZE / max(img_h, 1))
        width, height = img_w * scale, img_h * scale
        return QRectF(
            canvas.left() + image.x * canvas.width() - width / 2,
            canvas.top() + image.y * canvas.height() - height / 2,
            width, height,
        )

    def _draw_floating_image(self, painter: QPainter, image: FloatingImage,
                             canvas: QRect, frame: int) -> None:
        pixmap = thumbnail_loader.request(image.path, THUMB_MAX)
        target = self._floating_rect(image, canvas)
        painter.save()
        painter.setClipRect(canvas)
        if frame:
            for rect in _frame_rects(target.x(), target.y(),
                                     target.width(), target.height(), frame):
                painter.fillRect(QRectF(*rect), self._settings.background)
        if pixmap is None or pixmap.isNull():
            failed = thumbnail_loader.has_failed(image.path, THUMB_MAX)
            painter.fillRect(target, QColor("#555555"))
            painter.setPen(QColor("#bbbbbb"))
            painter.drawText(target, Qt.AlignmentFlag.AlignCenter,
                             "Cannot read image" if failed else "Loading…")
        else:
            width, height = target.width(), target.height()
            if image.rotation in (90, 270):
                width, height = height, width
            painter.translate(target.center())
            painter.rotate(image.rotation)
            painter.drawPixmap(QRectF(-width / 2, -height / 2, width, height),
                               pixmap, QRectF(pixmap.rect()))
        painter.restore()

    def _draw_image(self, painter: QPainter,
                    img_state: ImageState, rect: QRect) -> None:
        pixmap: Optional[QPixmap] = thumbnail_loader.request(
            img_state.path, THUMB_MAX)
        if pixmap is None or pixmap.isNull():
            failed = thumbnail_loader.has_failed(img_state.path, THUMB_MAX)
            painter.setPen(QColor("#999999"))
            painter.drawText(rect, Qt.AlignmentFlag.AlignCenter,
                             "Cannot read image" if failed else "Loading…")
            return

        painter.save()
        painter.setClipRect(rect)

        # Size as displayed, i.e. after rotation (matches export_image)
        img_w = pixmap.width()
        img_h = pixmap.height()
        if img_state.rotation in (90, 270):
            img_w, img_h = img_h, img_w
        cell_w = rect.width()
        cell_h = rect.height()

        # "Cover" scale
        base_scale = max(cell_w / max(img_w, 1), cell_h / max(img_h, 1))
        scale = base_scale * img_state.zoom

        # Pan expressed as fraction of cell dimension
        # pan_x=0 → image centred horizontally
        painter.translate(
            rect.left() + cell_w / 2 + img_state.pan_x * cell_w,
            rect.top() + cell_h / 2 + img_state.pan_y * cell_h,
        )
        painter.rotate(img_state.rotation)

        src_w = pixmap.width() * scale
        src_h = pixmap.height() * scale
        target = QRectF(-src_w / 2, -src_h / 2, src_w, src_h)
        painter.drawPixmap(target, pixmap, QRectF(pixmap.rect()))
        painter.restore()

    # ===================================================================
    # Mouse events
    # ===================================================================

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        pos = event.position().toPoint()

        if event.button() == Qt.MouseButton.LeftButton:
            floating = self._floating_image_at(pos)
            if floating is not None:
                self._floating_drag_id = floating.id
                self._floating_drag_start = pos
                self._floating_start_value = (floating.x, floating.y)
                self.setCursor(QCursor(Qt.CursorShape.ClosedHandCursor))
                return
            # Try to hit a border first
            border = self._border_at(pos)
            if border is not None:
                self._start_border_drag(border, pos, event.modifiers())
                return
            # Otherwise start panning inside a cell
            cell = self._cell_at(pos)
            if cell is not None:
                self._panning_cell = cell.node_id
                self._pan_start_mouse = pos
                leaf = self._get_leaf(cell.node_id)
                if leaf and leaf.image:
                    self._pan_start_value = (leaf.image.pan_x, leaf.image.pan_y)
                else:
                    self._pan_start_value = (0.0, 0.0)
                self.setCursor(QCursor(Qt.CursorShape.ClosedHandCursor))

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        pos = event.position().toPoint()

        if self._dragging_borders:
            self._update_border_drag(pos)
            return

        if self._panning_cell is not None:
            self._update_pan(pos)
            return
        if self._floating_drag_id is not None:
            self._update_floating_drag(pos)
            return

        # Update hover
        self._update_hover(pos)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            if self._dragging_borders:
                # Attempt merge if snap candidates exist
                if self._snap_candidates and self._dragging_borders:
                    dragged = self._dragging_borders[0]
                    candidate = self._snap_candidates[0]
                    merged = try_merge_borders(
                        self._root, dragged.node_id, candidate.node_id)
                    if merged is not None:
                        self._root = merged

                self._push_undo()
                self._dragging_borders = []
                self._drag_start_ratios = {}
                self._shift_drag = False
                self._snap_candidates = []
                self._snap_target_ids = set()
                self.tree_changed.emit()
            if self._panning_cell is not None:
                self._push_undo()
                self._panning_cell = None
                self.setCursor(QCursor(Qt.CursorShape.ArrowCursor))
            if self._floating_drag_id is not None:
                self._update_floating_drag(event.position().toPoint())
                self._push_undo()
                self._floating_drag_id = None
                self.setCursor(QCursor(Qt.CursorShape.ArrowCursor))

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802
        pos = event.position().toPoint()
        delta = event.angleDelta().y()
        if delta == 0:      # purely horizontal scroll
            return
        factor = 1.1 if delta > 0 else 1 / 1.1

        floating = self._floating_image_at(pos)
        if floating is not None:
            self._update_float(
                floating.id, zoom=max(0.1, min(10.0, floating.zoom * factor)))
            self._push_undo(merge_key=f"zoom:{floating.id}")
            return

        cell = self._cell_at(pos)
        leaf = self._get_leaf(cell.node_id) if cell else None
        if leaf is None or leaf.image is None:
            return
        new_image = copy.copy(leaf.image)
        new_image.zoom = max(0.1, min(10.0, leaf.image.zoom * factor))
        # Re-clamp pan for the new zoom level
        cw = max(cell.rect.width(), 1)
        ch = max(cell.rect.height(), 1)
        new_image.pan_x, new_image.pan_y = _clamp_pan(
            new_image.pan_x, new_image.pan_y, new_image, cw, ch)
        self._root = update_leaf_image(self._root, leaf.id, new_image)
        self._invalidate_layout()
        self._push_undo(merge_key=f"zoom:{leaf.id}")

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        if event.key() == Qt.Key.Key_Z and event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                self.redo()
            else:
                self.undo()
        elif event.key() == Qt.Key.Key_Y and event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self.redo()
        else:
            super().keyPressEvent(event)

    # ===================================================================
    # Context menu
    # ===================================================================

    def contextMenuEvent(self, event: QContextMenuEvent) -> None:  # noqa: N802
        pos = event.pos()
        floating = self._floating_image_at(pos)
        if floating is not None:
            self._floating_context_menu(floating, event.globalPos())
            return
        cell = self._cell_at(pos)
        leaf = self._get_leaf(cell.node_id) if cell else None
        if leaf is None:
            return

        menu = QMenu(self)

        # Split actions
        split_h = menu.addAction("Split Left | Right")
        split_v = menu.addAction("Split Top | Bottom")
        menu.addSeparator()

        # Remove cell
        can_remove = not isinstance(self._root, LeafNode) or self._root.id != leaf.id
        remove_act = menu.addAction("Remove Cell")
        remove_act.setEnabled(can_remove and _count_leaves(self._root) > 1)
        menu.addSeparator()

        # Image actions
        clear_act = menu.addAction("Clear Image")
        clear_act.setEnabled(leaf.image is not None)
        rotate_cw = menu.addAction("Rotate 90° CW")
        rotate_cw.setEnabled(leaf.image is not None)
        rotate_ccw = menu.addAction("Rotate 90° CCW")
        rotate_ccw.setEnabled(leaf.image is not None)
        fit_act = menu.addAction("Reset Pan / Zoom")
        fit_act.setEnabled(leaf.image is not None)
        free_float_act = menu.addAction("Free Float")
        free_float_act.setCheckable(True)
        free_float_act.setChecked(False)
        free_float_act.setEnabled(leaf.image is not None)

        chosen = menu.exec(event.globalPos())
        if chosen is None:
            return

        self._push_undo()
        if chosen == split_h:
            old_ids = {ln.id for ln in all_leaves(self._root)}
            self._root = split_leaf(
                self._root, leaf.id, SplitDirection.HORIZONTAL)
            self._copy_image_to_new_leaf(old_ids, leaf)
        elif chosen == split_v:
            old_ids = {ln.id for ln in all_leaves(self._root)}
            self._root = split_leaf(
                self._root, leaf.id, SplitDirection.VERTICAL)
            self._copy_image_to_new_leaf(old_ids, leaf)
        elif chosen == remove_act and can_remove:
            new_root = remove_leaf(self._root, leaf.id)
            if new_root is not None:
                self._root = new_root
        elif chosen == clear_act:
            self._root = update_leaf_image(self._root, leaf.id, None)
        elif chosen == rotate_cw and leaf.image:
            img = copy.copy(leaf.image)
            img.rotation = (img.rotation + 90) % 360
            self._root = update_leaf_image(self._root, leaf.id, img)
        elif chosen == rotate_ccw and leaf.image:
            img = copy.copy(leaf.image)
            img.rotation = (img.rotation - 90) % 360
            self._root = update_leaf_image(self._root, leaf.id, img)
        elif chosen == fit_act and leaf.image:
            img = copy.copy(leaf.image)
            img.pan_x, img.pan_y, img.zoom = 0.0, 0.0, 1.0
            self._root = update_leaf_image(self._root, leaf.id, img)
        elif chosen == free_float_act and leaf.image:
            self._detach_cells([leaf])

        self._invalidate_layout()
        self._push_undo()
        self.tree_changed.emit()

    def _floating_context_menu(self, image: FloatingImage,
                               global_pos: QPoint) -> None:
        menu = QMenu(self)
        dock_target = self._dock_target(image)
        free_float_act = menu.addAction("Free Float")
        free_float_act.setCheckable(True)
        free_float_act.setChecked(True)
        free_float_act.setEnabled(dock_target is not None)
        frame_act = menu.addAction("Show Frame")
        frame_act.setCheckable(True)
        frame_act.setChecked(image.frame)
        frame_act.setEnabled(self._settings.gap_px > 0)
        menu.addSeparator()
        front_act = menu.addAction("Bring to Front")
        back_act = menu.addAction("Send to Back")
        menu.addSeparator()
        rotate_cw = menu.addAction("Rotate 90° CW")
        rotate_ccw = menu.addAction("Rotate 90° CCW")
        reset_act = menu.addAction("Reset Zoom")
        remove_act = menu.addAction("Remove Image")

        chosen = menu.exec(global_pos)
        if chosen is None:
            return

        self._push_undo()
        others = [f for f in self._floats if f.id != image.id]
        if chosen == free_float_act:
            self._dock_float(image, dock_target)
        elif chosen == frame_act:
            self._update_float(image.id, frame=not image.frame)
        elif chosen == front_act:
            self._floats = [*others, image]
        elif chosen == back_act:
            self._floats = [image, *others]
        elif chosen == rotate_cw:
            self._update_float(image.id, rotation=(image.rotation + 90) % 360)
        elif chosen == rotate_ccw:
            self._update_float(image.id, rotation=(image.rotation - 90) % 360)
        elif chosen == reset_act:
            self._update_float(image.id, zoom=1.0)
        elif chosen == remove_act:
            self._floats = others
        self._invalidate_layout()
        self._push_undo()
        self.tree_changed.emit()

    # ===================================================================
    # Floating images
    # ===================================================================

    def add_floating(self, paths: list[str]) -> None:
        """Insert images as floating objects around the canvas centre."""
        if not paths:
            return
        self._push_undo()
        for path in paths:
            # Cascade, so that images do not hide each other completely
            step = len(self._floats) % 8 * 0.04
            self._floats = [*self._floats,
                            FloatingImage(path, x=0.36 + step, y=0.36 + step)]
        self._push_undo()
        self.update()
        self.tree_changed.emit()

    def _update_float(self, float_id: str, **changes) -> None:
        self._floats = [replace(f, **changes) if f.id == float_id else f
                        for f in self._floats]
        self.update()

    def _canvas_fraction(self, pos: QPoint) -> tuple[float, float]:
        canvas = self._canvas_rect()
        return (
            max(0.0, min(1.0, (pos.x() - canvas.left()) / max(canvas.width(), 1))),
            max(0.0, min(1.0, (pos.y() - canvas.top()) / max(canvas.height(), 1))),
        )

    def _detach_cells(self, leaves: list[LeafNode]) -> None:
        """Turn the images of these cells into floating ones."""
        self._compute_layout()
        rects = {c.node_id: c.rect for c in self._cells}
        for leaf in leaves:
            x, y = self._canvas_fraction(rects[leaf.id].center())
            self._floats = [*self._floats, FloatingImage(
                leaf.image.path, x=x, y=y,
                rotation=leaf.image.rotation, home=leaf.id)]
            self._root = update_leaf_image(self._root, leaf.id, None)

    def _dock_target(self, image: FloatingImage) -> Optional[str]:
        """The empty cell an image can go to: its former one, or the one
        below its centre."""
        canvas = self._canvas_rect()
        below = self._cell_at(QPoint(
            canvas.left() + int(image.x * (canvas.width() - 1)),
            canvas.top() + int(image.y * (canvas.height() - 1))))
        for cell_id in (image.home, below.node_id if below else None):
            leaf = self._get_leaf(cell_id) if cell_id else None
            if leaf is not None and leaf.image is None:
                return cell_id
        return None

    def _dock_float(self, image: FloatingImage, cell_id: Optional[str]) -> None:
        """Put a floating image into a cell, unless that is gone or occupied."""
        leaf = self._get_leaf(cell_id) if cell_id else None
        if leaf is None or leaf.image is not None:
            return
        self._root = update_leaf_image(self._root, leaf.id, ImageState(
            path=image.path, rotation=image.rotation))
        self._floats = [f for f in self._floats if f.id != image.id]

    # ===================================================================
    # Drag & Drop (image files → cells)
    # ===================================================================

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # noqa: N802
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:  # noqa: N802
        if event.mimeData().hasUrls():
            cell = self._cell_at(event.position().toPoint())
            # With "Free Float (all)" the image is not dropped into the cell
            self._drop_target_cell = (
                cell.node_id if cell and not self._float_all else None)
            self.update()
            event.acceptProposedAction()

    def dragLeaveEvent(self, _event) -> None:  # noqa: N802
        self._drop_target_cell = None
        self.update()

    def dropEvent(self, event: QDropEvent) -> None:  # noqa: N802
        self._drop_target_cell = None
        pos = event.position().toPoint()
        cell = self._cell_at(pos)
        if cell is None:
            self.update()
            return

        urls = [u for u in event.mimeData().urls() if u.isLocalFile()]
        if not urls:
            self.update()
            return

        # When multiple images are dragged onto one cell, use only the first
        path = urls[0].toLocalFile()
        self._push_undo()
        if self._float_all:
            x, y = self._canvas_fraction(pos)
            self._floats = [*self._floats, FloatingImage(path, x=x, y=y)]
        else:
            self._root = update_leaf_image(
                self._root, cell.node_id, ImageState(path=path))
        self._invalidate_layout()
        self._push_undo()
        self.tree_changed.emit()
        event.acceptProposedAction()

    # ===================================================================
    # Border dragging helpers
    # ===================================================================

    def _start_border_drag(self, border: BorderInfo, pos: QPoint,
                           modifiers: Qt.KeyboardModifier) -> None:
        if border.direction == SplitDirection.HORIZONTAL:
            self._drag_start_pos = float(pos.x())
        else:
            self._drag_start_pos = float(pos.y())

        self._snap_candidates = []
        self._snap_target_ids = set()
        self._shift_drag = bool(modifiers & Qt.KeyboardModifier.ShiftModifier)

        if self._shift_drag:
            # --- Shift+drag: rotate the split so its border segments
            # become independently movable (only when both children are
            # perpendicular splits at matching ratios). ---
            rect_t = (float(border.rect.left()), float(border.rect.top()),
                      float(border.rect.width()), float(border.rect.height()))
            crossing = find_valid_crossing(
                self._root, border.node_id, rect_t)

            if crossing is not None:
                self._push_undo()
                rotated = rotate_split(self._root, border.node_id)
                if rotated is not None:
                    self._root = rotated
                    # Re-compute layout and grab the segment under cursor.
                    self._compute_layout()
                    border = self._border_at(pos)
                    if border is None:
                        self._dragging_borders = []
                        return

            grouped = [border]
        else:
            # --- Normal drag: move all co-linear borders together ---
            grouped = self._find_aligned_borders(border)

        self._dragging_borders = grouped
        # Store original ratios for each border
        self._drag_start_ratios = {}
        for b in grouped:
            node = self._get_split(b.node_id)
            if node:
                self._drag_start_ratios[b.node_id] = node.ratio

    def _update_border_drag(self, pos: QPoint) -> None:
        if not self._dragging_borders:
            return

        ref = self._dragging_borders[0]
        if ref.direction == SplitDirection.HORIZONTAL:
            current_pos = float(pos.x())
        else:
            current_pos = float(pos.y())

        delta = current_pos - self._drag_start_pos

        for b in self._dragging_borders:
            node = self._get_split(b.node_id)
            if node is None:
                continue
            original_ratio = self._drag_start_ratios.get(b.node_id, node.ratio)
            if b.direction == SplitDirection.HORIZONTAL:
                dim = b.rect.width()
                original_abs = b.rect.left() + original_ratio * dim
                new_abs = original_abs + delta
                new_ratio = (new_abs - b.rect.left()) / max(dim, 1)
            else:
                dim = b.rect.height()
                original_abs = b.rect.top() + original_ratio * dim
                new_abs = original_abs + delta
                new_ratio = (new_abs - b.rect.top()) / max(dim, 1)

            new_ratio = max(0.05, min(0.95, new_ratio))
            self._set_split_ratio(b.node_id, new_ratio)

        # --- Snap / unify detection ---
        self._snap_candidates = []
        self._snap_target_ids = set()
        shift_held = bool(
            QApplication.keyboardModifiers() & Qt.KeyboardModifier.ShiftModifier
        )
        if self._shift_drag and not shift_held:
            # Shift was held at start (split mode) but released now — enable snap.
            self._detect_snap_candidates()
        elif not self._shift_drag:
            # Normal drag — no snap needed (borders already move together).
            pass

        self._invalidate_layout()

    def _detect_snap_candidates(self) -> None:
        """Find co-linear borders near the currently dragged border(s)."""
        if not self._dragging_borders:
            return

        # Temporarily compute layout to get current positions.
        self._compute_layout()

        dragged_ids = {b.node_id for b in self._dragging_borders}
        for dragged_b in self._dragging_borders:
            # Find the updated border info from the freshly computed layout.
            updated = next((b for b in self._borders
                            if b.node_id == dragged_b.node_id), None)
            if updated is None:
                continue
            for candidate in self._borders:
                if candidate.node_id in dragged_ids:
                    continue
                if candidate.direction != updated.direction:
                    continue
                if abs(candidate.position - updated.position) <= SNAP_TOL:
                    self._snap_candidates.append(candidate)
                    self._snap_target_ids.add(candidate.node_id)

    def _find_aligned_borders(self, target: BorderInfo) -> list[BorderInfo]:
        """Return all borders of the same orientation at the same pixel position."""
        result = [target]
        for b in self._borders:
            if b.node_id == target.node_id:
                continue
            if b.direction != target.direction:
                continue
            if abs(b.position - target.position) <= ALIGN_TOL:
                result.append(b)
        return result

    # ===================================================================
    # Hover
    # ===================================================================

    def _update_hover(self, pos: QPoint) -> None:
        floating = self._floating_image_at(pos)
        border = self._border_at(pos)
        old_border = self._hovered_border
        self._hovered_border = None if floating else border

        cell = self._cell_at(pos)
        old_cell = self._hovered_cell
        self._hovered_cell = cell.node_id if cell else None

        if floating is not None:
            self.setCursor(QCursor(Qt.CursorShape.OpenHandCursor))
        elif border is not None:
            if border.direction == SplitDirection.HORIZONTAL:
                self.setCursor(QCursor(Qt.CursorShape.SizeHorCursor))
            else:
                self.setCursor(QCursor(Qt.CursorShape.SizeVerCursor))
        elif self._cell_at(pos) is not None:
            leaf = self._get_leaf(self._hovered_cell) if self._hovered_cell else None
            if leaf and leaf.image:
                self.setCursor(QCursor(Qt.CursorShape.OpenHandCursor))
            else:
                self.setCursor(QCursor(Qt.CursorShape.ArrowCursor))
        else:
            self.setCursor(QCursor(Qt.CursorShape.ArrowCursor))

        if old_border != self._hovered_border or old_cell != self._hovered_cell:
            self.update()

    # ===================================================================
    # Pan helpers
    # ===================================================================

    def _update_pan(self, pos: QPoint) -> None:
        if self._panning_cell is None:
            return
        leaf = self._get_leaf(self._panning_cell)
        if leaf is None or leaf.image is None:
            return

        cell_info = next(
            (c for c in self._cells if c.node_id == self._panning_cell), None)
        if cell_info is None:
            return

        dx = pos.x() - self._pan_start_mouse.x()
        dy = pos.y() - self._pan_start_mouse.y()

        cw = max(cell_info.rect.width(), 1)
        ch = max(cell_info.rect.height(), 1)
        new_pan_x = self._pan_start_value[0] + dx / cw
        new_pan_y = self._pan_start_value[1] + dy / ch

        # Clamp so the image can never be dragged to reveal the cell background.
        new_pan_x, new_pan_y = _clamp_pan(
            new_pan_x, new_pan_y,
            leaf.image, cw, ch,
        )

        new_image = copy.copy(leaf.image)
        new_image.pan_x = new_pan_x
        new_image.pan_y = new_pan_y
        self._root = update_leaf_image(self._root, leaf.id, new_image)
        self._invalidate_layout()

    def _floating_image_at(self, pos: QPoint) -> Optional[FloatingImage]:
        canvas = self._canvas_rect()
        if not canvas.contains(pos):
            return None
        for image in reversed(self._floats):
            if self._floating_rect(image, canvas).contains(QPointF(pos)):
                return image
        return None

    def _update_floating_drag(self, pos: QPoint) -> None:
        if self._floating_drag_id is None:
            return
        canvas = self._canvas_rect()
        delta = pos - self._floating_drag_start
        x = self._floating_start_value[0] + delta.x() / max(canvas.width(), 1)
        y = self._floating_start_value[1] + delta.y() / max(canvas.height(), 1)
        self._update_float(self._floating_drag_id,
                           x=max(0.0, min(1.0, x)), y=max(0.0, min(1.0, y)))

    # ===================================================================
    # Hit testing
    # ===================================================================

    def _border_at(self, pos: QPoint) -> Optional[BorderInfo]:
        if not self._borders:
            self._compute_layout()
        best: Optional[BorderInfo] = None
        best_dist = HIT_RADIUS + 1
        for b in self._borders:
            if b.direction == SplitDirection.HORIZONTAL:
                # Vertical line at x = b.position, clamped to b.rect
                if b.rect.top() <= pos.y() <= b.rect.bottom():
                    dist = abs(pos.x() - b.position)
                    if dist < best_dist:
                        best_dist = dist
                        best = b
            else:
                if b.rect.left() <= pos.x() <= b.rect.right():
                    dist = abs(pos.y() - b.position)
                    if dist < best_dist:
                        best_dist = dist
                        best = b
        return best

    def _cell_at(self, pos: QPoint) -> Optional[CellInfo]:
        if not self._cells:
            self._compute_layout()
        for c in self._cells:
            if c.rect.contains(pos):
                return c
        return None

    # ===================================================================
    # Tree helpers
    # ===================================================================

    def _get_leaf(self, node_id: str) -> Optional[LeafNode]:
        node = find_node(self._root, node_id)
        return node if isinstance(node, LeafNode) else None

    def _get_split(self, node_id: str) -> Optional[SplitNode]:
        node = find_node(self._root, node_id)
        return node if isinstance(node, SplitNode) else None

    def _set_split_ratio(self, node_id: str, ratio: float) -> None:
        self._root = _set_ratio(self._root, node_id, ratio)

    def _rect_for_split(self, split_id: str) -> Optional[tuple[float, float, float, float]]:
        """Walk the tree to compute the pixel rect allocated to *split_id*.
        Returns (left, top, width, height) or None if not found."""
        canvas = self._canvas_rect()
        return _find_node_rect(
            self._root, split_id,
            (float(canvas.left()), float(canvas.top()),
             float(canvas.width()), float(canvas.height()))
        )

    def _copy_image_to_new_leaf(self, old_ids: set[str],
                                 source_leaf: LeafNode) -> None:
        """After a split, find the newly created leaf and give it the same
        image as *source_leaf* (so both halves show the same picture)."""
        if source_leaf.image is None:
            return
        new_ids = {ln.id for ln in all_leaves(self._root)}
        fresh = new_ids - old_ids
        for new_id in fresh:
            self._root = update_leaf_image(
                self._root, new_id, copy.deepcopy(source_leaf.image))

    # ===================================================================
    # Undo / redo
    # ===================================================================

    def _state(self) -> dict:
        """The images and their layout as a JSON-compatible dict."""
        return {
            "tree": node_to_dict(self._root),
            "floats": [float_to_dict(f) for f in self._floats],
        }

    def _restore(self, state: dict) -> None:
        self._root = node_from_dict(state["tree"])
        self._floats = [float_from_dict(d) for d in state["floats"]]

    def _push_undo(self, merge_key: str | None = None) -> None:
        """Record the current state as an undo step.

        Consecutive calls with the same *merge_key* in quick succession
        (e.g. mouse-wheel ticks) update one step instead of adding many.
        """
        state = self._state()
        now = time.monotonic()
        merge = (
            merge_key is not None
            and merge_key == self._undo_merge_key
            and now - self._undo_merge_time < UNDO_MERGE_SECS
        )
        unchanged = bool(self._undo_stack) and self._undo_stack[-1] == state
        # Never merge into a step this key did not create itself
        self._undo_merge_key = merge_key if merge or not unchanged else None
        self._undo_merge_time = now
        if merge:
            self._undo_stack[-1] = state
            return
        if unchanged:
            return
        self._undo_stack.append(state)
        if len(self._undo_stack) > MAX_UNDO:
            self._undo_stack.pop(0)
        self._redo_stack.clear()

    # ===================================================================
    # Export
    # ===================================================================

    def export_image(
        self,
        width: int | None = None,
        height: int | None = None,
        transparent: bool | None = None,
    ) -> Optional[object]:  # Return type is Pillow Image
        """Render the collage at full export resolution using Pillow.

        *width* / *height* override the canvas preview resolution when
        provided (e.g. when exporting at a DPI-scaled resolution).
        *transparent* overrides the transparent_bg flag in CanvasSettings.
        """
        from PIL import Image as PILImage

        W = width  if width  is not None else self._settings.width
        H = height if height is not None else self._settings.height
        # gap_px refers to the preview resolution; scale it to the export size
        gap = round(self._settings.gap_px * W / max(self._settings.width, 1))
        bg = self._settings.background
        self.export_errors = []
        if transparent is None:
            transparent = self._settings.transparent_bg

        if transparent:
            out = PILImage.new("RGBA", (W, H), (0, 0, 0, 0))
        else:
            out = PILImage.new(
                "RGB", (W, H),
                (bg.red(), bg.green(), bg.blue()),
            )

        # Compute layout at export scale
        root_rect = QRect(0, 0, W, H)
        cells: list[CellInfo] = []
        borders_dummy: list[BorderInfo] = []
        _traverse_export(self._root, root_rect, cells, borders_dummy)

        for cell in cells:
            r = cell.rect.adjusted(
                gap // 2, gap // 2,
                -(gap - gap // 2), -(gap - gap // 2),
            )
            if r.width() < 1 or r.height() < 1:
                continue
            leaf = self._get_leaf(cell.node_id)
            if leaf is None or leaf.image is None:
                continue    # empty cells show the background

            img = self._open_for_export(leaf.image.path, leaf.image.rotation)
            if img is None:
                continue

            cw, ch = r.width(), r.height()
            iw, ih = img.size
            scale = max(cw / max(iw, 1), ch / max(ih, 1)) * leaf.image.zoom
            new_iw = max(1, int(iw * scale))
            new_ih = max(1, int(ih * scale))
            ox = int((cw - new_iw) / 2 + leaf.image.pan_x * cw)
            oy = int((ch - new_ih) / 2 + leaf.image.pan_y * ch)

            visible = resize_visible(img, (new_iw, new_ih), (ox, oy), (cw, ch))
            if visible is None:
                continue
            crop, (dx, dy) = visible
            dest = (r.left() + dx, r.top() + dy)
            if transparent:
                out.alpha_composite(crop, dest)
            else:
                out.paste(crop, dest, mask=crop.getchannel("A"))

        for image in self._floats:
            img = self._open_for_export(image.path, image.rotation)
            if img is None:
                continue
            iw, ih = img.size
            scale = image.zoom * min(W * FLOAT_SIZE / max(iw, 1),
                                     H * FLOAT_SIZE / max(ih, 1))
            new_iw = max(1, int(iw * scale))
            new_ih = max(1, int(ih * scale))
            left = int(image.x * W - new_iw / 2)
            top = int(image.y * H - new_ih / 2)

            if image.frame and gap > 0:
                # Like the gap: background colour, or see-through
                colour = ((0, 0, 0, 0) if transparent
                          else (bg.red(), bg.green(), bg.blue()))
                for x, y, w, h in _frame_rects(left, top, new_iw, new_ih, gap):
                    box = (max(0, x), max(0, y), min(W, x + w), min(H, y + h))
                    if box[0] < box[2] and box[1] < box[3]:
                        out.paste(colour, box)

            visible = resize_visible(img, (new_iw, new_ih), (left, top), (W, H))
            if visible is None:
                continue
            crop, dest = visible
            if transparent:
                out.alpha_composite(crop, dest)
            else:
                out.paste(crop, dest, mask=crop.getchannel("A"))

        return out

    def _open_for_export(self, path: str, rotation: int):
        """Open an image as RGBA, or record the error and return None."""
        from PIL import Image, ImageOps
        try:
            img = ImageOps.exif_transpose(Image.open(path))
            if rotation:
                img = img.rotate(-rotation, expand=True)
            return img.convert("RGBA")
        except Exception as exc:
            print(f"[export] cannot open {path}: {exc}")
            self.export_errors.append(path)
            return None


# ===================================================================
# Module-level helpers (avoid import issues)
# ===================================================================

def _clamp_pan(pan_x: float, pan_y: float,
               img_state: "ImageState",
               cell_w: int, cell_h: int) -> tuple[float, float]:
    """Return (pan_x, pan_y) clamped so the image always covers the cell.

    The display size is:
        disp_w = img_w * max(cell_w/img_w, cell_h/img_h) * zoom
    The furthest the image centre can shift without revealing the background
    on one side is half the overhang / cell_dim.
    """
    px = thumbnail_cache.get(img_state.path, THUMB_MAX)
    if px is None:
        px = thumbnail_cache.load(img_state.path, THUMB_MAX)
    if px is None or px.isNull():
        return 0.0, 0.0

    img_w = px.width()
    img_h = px.height()

    # Account for 90/270° rotation swapping dimensions
    if img_state.rotation in (90, 270):
        img_w, img_h = img_h, img_w

    if img_w <= 0 or img_h <= 0:
        return 0.0, 0.0

    zoom = img_state.zoom
    base_scale = max(cell_w / img_w, cell_h / img_h)
    scale = base_scale * zoom
    disp_w = img_w * scale
    disp_h = img_h * scale

    # Half-overhang as a fraction of cell size → max allowed pan
    max_pan_x = max(0.0, (disp_w - cell_w) / 2.0) / cell_w
    max_pan_y = max(0.0, (disp_h - cell_h) / 2.0) / cell_h

    pan_x = max(-max_pan_x, min(max_pan_x, pan_x))
    pan_y = max(-max_pan_y, min(max_pan_y, pan_y))
    return pan_x, pan_y


def _frame_rects(x: float, y: float, w: float, h: float,
                 width: int) -> list[tuple[float, float, float, float]]:
    """The four sides (x, y, w, h) of a frame around the given rect."""
    return [
        (x - width, y - width, w + 2 * width, width),
        (x - width, y + h, w + 2 * width, width),
        (x - width, y, width, h),
        (x + w, y, width, h),
    ]


def _set_ratio(root: Node, node_id: str, ratio: float) -> Node:
    import copy
    if isinstance(root, LeafNode):
        return root
    if root.id == node_id:
        root = copy.copy(root)
        root.ratio = ratio
        return root
    root = copy.copy(root)
    root.first = _set_ratio(root.first, node_id, ratio)
    root.second = _set_ratio(root.second, node_id, ratio)
    return root


def _count_leaves(root: Node) -> int:
    if isinstance(root, LeafNode):
        return 1
    return _count_leaves(root.first) + _count_leaves(root.second)


def _traverse_export(node: Node, rect: QRect,
                     cells: list[CellInfo],
                     borders: list[BorderInfo]) -> None:
    if isinstance(node, LeafNode):
        cells.append(CellInfo(node.id, QRect(rect)))
        return
    if node.direction == SplitDirection.HORIZONTAL:
        split_x = rect.left() + node.ratio * rect.width()
        left_rect = QRect(rect.left(), rect.top(),
                          int(split_x - rect.left()), rect.height())
        right_rect = QRect(int(split_x), rect.top(),
                           rect.right() - int(split_x) + 1, rect.height())
        _traverse_export(node.first, left_rect, cells, borders)
        _traverse_export(node.second, right_rect, cells, borders)
    else:
        split_y = rect.top() + node.ratio * rect.height()
        top_rect = QRect(rect.left(), rect.top(),
                         rect.width(), int(split_y - rect.top()))
        bottom_rect = QRect(rect.left(), int(split_y),
                            rect.width(), rect.bottom() - int(split_y) + 1)
        _traverse_export(node.first, top_rect, cells, borders)
        _traverse_export(node.second, bottom_rect, cells, borders)


def _find_node_rect(node: Node, target_id: str,
                    rect: tuple[float, float, float, float]
                    ) -> Optional[tuple[float, float, float, float]]:
    """Recursively find the pixel rect allocated to the node with *target_id*."""
    if node.id == target_id:
        return rect
    if isinstance(node, LeafNode):
        return None
    left, top, w, h = rect
    if node.direction == SplitDirection.HORIZONTAL:
        w1 = w * node.ratio
        r1 = (left, top, w1, h)
        r2 = (left + w1, top, w - w1, h)
    else:
        h1 = h * node.ratio
        r1 = (left, top, w, h1)
        r2 = (left, top + h1, w, h - h1)
    result = _find_node_rect(node.first, target_id, r1)
    if result is not None:
        return result
    return _find_node_rect(node.second, target_id, r2)
