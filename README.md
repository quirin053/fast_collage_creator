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

Enable **Free Float (all)** in the settings bar to float every image. To mix
grid images with foreground subjects, right-click an image and enable **Free
Float** for that image. Drag floating images to reposition them, scroll to
resize, and use **Bring to Front** / **Send to Back** in the context menu to
change their stacking order.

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
