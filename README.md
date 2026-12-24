# Fast Collage Creator

> [!WARNING]
> This has been coded mostly by AI and not yet thoroughly checked. Use at your own risk. Contributions to improve the code are very welcome.

Fast Collage Creator is a Python application for quickly generating image collages. It provides a graphical interface to select images, arrange them, and export collages efficiently. The project is designed for speed and ease of use, supporting various image formats and customizable layouts.

## Features
- Customizable collage layouts
- Easy-to-use graphical interface
- Free-float images globally or per image; drag to position and use the mouse wheel to resize
- Adjust floating image layers; the grid always remains behind them
- to split a border hold shift while dragging
- Shortcuts: Ctrl+S save, Ctrl+Shift+S save as, Ctrl+O load, Ctrl+Z / Ctrl+Y undo / redo

### Free-floating images

Floating images are independent of the grid. Their former cell becomes empty and
can take a new image.

- Right-click an image in a cell and enable **Free Float**, or right-click images
  in the collection and choose **Als frei schwebend einfügen**.
- Drag to move, scroll to resize. The context menu also offers the stacking order,
  rotation and removal.
- If a gap is set, floating images have a frame of the same width. Turn it off per
  image with **Show Frame**.
- Disable **Free Float** to put an image back into its cell, or into the cell below
  it. The target cell must be empty.
- **Free Float (all)** in the settings bar floats all images and drops new ones
  freely.

## Running Instructions

1. **Install dependencies:**
   - Make sure you have Python 3.9+ installed.
   - Install required packages:
     ```bash
     pip install -r requirements.txt
     ```

2. **Run the application:**
   - Start the main window:
     ```bash
     python main.py
     ```
