"""
Floating images: independent objects on top of the grid.

They are kept in a list, ordered from back to front, and do not occupy a cell.
"""
from __future__ import annotations

import uuid
from dataclasses import asdict, dataclass, field
from typing import Optional

from models.bsp_tree import SplitDirection


@dataclass
class FloatingImage:
    path: str
    # Centre of the image as fractions of the canvas size
    x: float = 0.5
    y: float = 0.5
    # Multiplier on top of the default size
    zoom: float = 1.0
    # Rotation in degrees (0, 90, 180, 270)
    rotation: int = 0
    # Draw a frame as wide as the gap (only visible if there is a gap)
    frame: bool = True
    # Cell the image was taken from; it can return there while it is empty
    home: Optional[str] = None
    id: str = field(default_factory=lambda: str(uuid.uuid4()))


def float_to_dict(image: FloatingImage) -> dict:
    return asdict(image)


def float_from_dict(d: dict) -> FloatingImage:
    return FloatingImage(
        path=d["path"],
        x=float(d.get("x", 0.5)),
        y=float(d.get("y", 0.5)),
        zoom=float(d.get("zoom", 1.0)),
        rotation=int(d.get("rotation", 0)),
        frame=bool(d.get("frame", True)),
        home=d.get("home"),
        id=d.get("id") or str(uuid.uuid4()),
    )


def migrate_cell_floats(tree: dict, float_all: bool) -> tuple[dict, list[FloatingImage]]:
    """Convert floating images that older project files stored inside cells.

    Returns the tree without them and the floating images, back to front.
    """
    found: list[tuple[int, FloatingImage]] = []

    def visit(node: dict, left: float, top: float, w: float, h: float) -> dict:
        if node["type"] == "leaf":
            image = node.get("image")
            if not image or not (float_all or image.get("free_float")):
                return node
            x, y = image.get("float_x"), image.get("float_y")
            if x is None or y is None:
                x, y = left + w / 2, top + h / 2
            found.append((image.get("layer", 0), FloatingImage(
                path=image["path"], x=x, y=y,
                zoom=image.get("zoom", 1.0),
                rotation=image.get("rotation", 0),
                home=node["id"],
            )))
            return {**node, "image": None}
        ratio = node["ratio"]
        if SplitDirection(node["direction"]) == SplitDirection.HORIZONTAL:
            first = (left, top, w * ratio, h)
            second = (left + w * ratio, top, w * (1 - ratio), h)
        else:
            first = (left, top, w, h * ratio)
            second = (left, top + h * ratio, w, h * (1 - ratio))
        return {**node, "first": visit(node["first"], *first),
                "second": visit(node["second"], *second)}

    tree = visit(tree, 0.0, 0.0, 1.0, 1.0)
    found.sort(key=lambda entry: entry[0])
    return tree, [image for _, image in found]
