#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
 gif2pnm — Enterprise‑grade GIF → PBM/PGM/PPM Converter (PyQt6 + ImageMagick)
 ----------------------------------------------------------------------------
 Purpose
   • Convert animated/static GIFs into:
       – PBM  (1‑bit black/white, binary bitmap)
       – PGM  (8‑bit grayscale)
       – PPM  (24‑bit RGB)
   • Professional architecture with clear layering, robust error handling, and
     predictable outputs. Compatible with PyQt6 / Qt 6.

 Highlights
   ✓ Clean 3‑layer design: UI / Orchestrator (QThread) / Adapter (ImageMagick)
   ✓ Background worker, progress feedback, structured logging
   ✓ Supports first frame or all frames; Fit/FIll resize modes
   ✓ PBM dithering: none / ordered 8×8 / Floyd–Steinberg + threshold control
   ✓ Portable‑friendly: can auto‑locate a bundled ImageMagick in vendor/

 Requirements
   • Python 3.10+
   • PyQt6 →  pip install PyQt6
   • ImageMagick 7.x with `magick` CLI (either in PATH or bundled portable)

 Optional build to .exe (Windows): PyInstaller
   • pip install pyinstaller
   • pyinstaller --noconfirm --onedir --windowed \
       --name gif2pnm \
       --add-data "vendor/imagemagick;vendor/imagemagick" \
       --runtime-hook hook_add_magick_path.py \
       gif2pnm.py

 Author: ChatGPT (for Lynx) — 2025‑08
 License: MIT
"""
from __future__ import annotations

import os
import sys
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Tuple
import datetime as dt

from PyQt6 import QtCore, QtGui, QtWidgets

# ---------------------------------------------------------------------------
# App metadata
# ---------------------------------------------------------------------------
APP_NAME: str = "gif2pnm"
APP_VERSION: str = "1.1.0"

# ---------------------------------------------------------------------------
# Domain model & enums (string constants for simplicity / PyInstaller safety)
# ---------------------------------------------------------------------------
class ResizeMode:
    FIT = "fit"      # keep AR, fit into WxH
    FILL = "fill"    # cover/crop to WxH (centered)

class FramesMode:
    FIRST = "first"
    ALL = "all"

class PBMDither:
    NONE = "none"            # threshold only
    ORDERED_8x8 = "ordered8" # ordered dither 8×8
    FLOYD = "floyd"          # Floyd–Steinberg

@dataclass
class ConvertJob:
    input_gif: Path
    output_dir: Path
    width: int
    height: int
    resize_mode: str           # ResizeMode.*
    frames_mode: str           # FramesMode.*
    make_pbm: bool
    make_pgm: bool
    make_ppm: bool
    pbm_threshold: int         # 0..100
    pbm_dither: str            # PBMDither.*

# ---------------------------------------------------------------------------
# Utilities
# ---------------------------------------------------------------------------

def _now_stamp() -> str:
    return dt.datetime.now().strftime("%Y%m%d_%H%M%S")

# ---------------------------------------------------------------------------
# ImageMagick adapter
# ---------------------------------------------------------------------------
class MagickError(RuntimeError):
    pass

class Magick:
    @staticmethod
    def _candidate_magick_paths() -> List[Path]:
        """Return likely locations for a bundled portable `magick.exe`/`magick`.
        Checked before falling back to PATH. Supports PyInstaller onefile/onedir.
        """
        candidates: List[Path] = []
        # 1) Near executable (PyInstaller onedir) or script
        exe_dir = Path(getattr(sys, "executable", sys.argv[0])).resolve().parent
        candidates.append(exe_dir / "vendor" / "imagemagick" / _exe_name("magick"))
        # 2) MEIPASS (PyInstaller onefile extraction dir)
        meipass = Path(getattr(sys, "_MEIPASS", exe_dir))
        candidates.append(meipass / "vendor" / "imagemagick" / _exe_name("magick"))
        # 3) Project relative (when running as .py during development)
        script_dir = Path(__file__).resolve().parent
        candidates.append(script_dir.parent / "vendor" / "imagemagick" / _exe_name("magick"))
        # 4) As a bare command in PATH (last resort)
        path_which = shutil.which("magick")
        if path_which:
            candidates.append(Path(path_which))
        # Remove duplicates preserving order
        seen = set()
        uniq: List[Path] = []
        for p in candidates:
            if p not in seen:
                uniq.append(p)
                seen.add(p)
        return uniq

    @staticmethod
    def ensure_available() -> Tuple[str, str]:
        for p in Magick._candidate_magick_paths():
            if p and p.exists():
                try:
                    out = subprocess.check_output([str(p), "-version"], stderr=subprocess.STDOUT, text=True)
                    first = out.splitlines()[0].strip() if out else "ImageMagick"
                    return str(p), first
                except Exception:
                    # Try next candidate
                    continue
        raise MagickError(
            "ImageMagick 'magick' not found. Install ImageMagick 7.x or bundle "
            "a portable copy under vendor/imagemagick."
        )

    @staticmethod
    def build_resize_args(width: int, height: int, mode: str) -> List[str]:
        geom = f"{width}x{height}"
        if mode == ResizeMode.FILL:
            return ["-resize", f"{geom}^", "-gravity", "center", "-extent", geom]
        # default FIT
        return ["-resize", geom]

    @staticmethod
    def _run(cmd: List[str]) -> None:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        out, _ = proc.communicate()
        if proc.returncode != 0:
            raise MagickError(f"ImageMagick error (exit {proc.returncode}):\n{out}")

    @staticmethod
    def convert(job: ConvertJob, emitter: "ProgressEmitter") -> None:
        magick, version = Magick.ensure_available()
        emitter.log(f"Using {version}")

        src_gif = str(job.input_gif)
        outdir = job.output_dir
        outdir.mkdir(parents=True, exist_ok=True)

        stamp = _now_stamp()
        base = job.input_gif.stem
        sequence_suffix = "" if job.frames_mode == FramesMode.FIRST else "_%03d"
        src_spec = f"{src_gif}[0]" if job.frames_mode == FramesMode.FIRST else src_gif

        resize_args = Magick.build_resize_args(job.width, job.height, job.resize_mode)
        coalesce = ["-coalesce"] if job.frames_mode == FramesMode.ALL else []

        total = int(job.make_pbm) + int(job.make_pgm) + int(job.make_ppm)
        done = 0
        if total == 0:
            raise MagickError("No output format selected (PBM / PGM / PPM).")

        def run_one(label: str, args: List[str], tag: str, ext: str) -> None:
            nonlocal done
            outfile = outdir / f"{base}_{stamp}{sequence_suffix}_{tag}.{ext}"
            cmd = [magick, src_spec] + coalesce + resize_args + args + [f"{ext}:{outfile}"]
            emitter.log("$ " + " ".join(cmd))
            Magick._run(cmd)
            done += 1
            emitter.progress(int(done / total * 100))
            emitter.log(f"✓ {label} → {outfile}")

        # PGM (grayscale)
        if job.make_pgm:
            run_one("PGM (grayscale)", ["-colorspace", "Gray", "-type", "Grayscale"], "gray", "pgm")

        # PPM (RGB)
        if job.make_ppm:
            run_one("PPM (RGB)", ["-colorspace", "sRGB"], "rgb", "ppm")

        # PBM (1-bit)
        if job.make_pbm:
            args: List[str] = ["-colorspace", "Gray"]
            if job.pbm_dither == PBMDither.NONE:
                args += ["-threshold", f"{job.pbm_threshold}%"]
            elif job.pbm_dither == PBMDither.ORDERED_8x8:
                args += ["-ordered-dither", "o8x8"]
            elif job.pbm_dither == PBMDither.FLOYD:
                args += ["-dither", "FloydSteinberg", "-colors", "2"]
            args += ["-type", "Bilevel"]
            run_one("PBM (1-bit)", args, "bw", "pbm")

# Helper to resolve exe name on platform

def _exe_name(base: str) -> str:
    return f"{base}.exe" if os.name == "nt" else base

# ---------------------------------------------------------------------------
# Progress emitter (Qt signal bridge)
# ---------------------------------------------------------------------------
class ProgressEmitter(QtCore.QObject):
    progressed = QtCore.pyqtSignal(int)
    logged = QtCore.pyqtSignal(str)
    finished = QtCore.pyqtSignal(bool, str)

    def progress(self, percent: int) -> None:
        self.progressed.emit(max(0, min(100, int(percent))))

    def log(self, msg: str) -> None:
        self.logged.emit(msg)

# ---------------------------------------------------------------------------
# Worker thread
# ---------------------------------------------------------------------------
class ConvertWorker(QtCore.QThread):
    def __init__(self, job: ConvertJob):
        super().__init__()
        self.job = job
        self.emitter = ProgressEmitter()

    def run(self) -> None:  # type: ignore[override]
        try:
            Magick.convert(self.job, self.emitter)
            self.emitter.progress(100)
            self.emitter.finished.emit(True, "All exports completed successfully.")
        except Exception as e:  # noqa: BLE001
            self.emitter.finished.emit(False, str(e))

# ---------------------------------------------------------------------------
# UI layer
# ---------------------------------------------------------------------------
class MainWindow(QtWidgets.QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle(f"{APP_NAME} {APP_VERSION} — GIF → PBM/PGM/PPM")
        self.setMinimumSize(900, 600)
        self._build()
        self._wire()
        self.worker: Optional[ConvertWorker] = None

    # UI construction
    def _build(self) -> None:
        cw = QtWidgets.QWidget()
        self.setCentralWidget(cw)
        root = QtWidgets.QVBoxLayout(cw)

        # Header
        title = QtWidgets.QLabel(f"<h2 style='margin:0'>{APP_NAME.upper()} — GIF to PBM/PGM/PPM</h2>")
        subtitle = QtWidgets.QLabel("<i>Backed by ImageMagick · Enterprise‑grade workflow</i>")
        root.addWidget(title)
        root.addWidget(subtitle)

        # File selectors
        grid = QtWidgets.QGridLayout()
        root.addLayout(grid)

        self.inp_edit = QtWidgets.QLineEdit()
        self.inp_btn = QtWidgets.QPushButton("Browse…")
        self.out_edit = QtWidgets.QLineEdit()
        self.out_btn = QtWidgets.QPushButton("Select Folder…")

        grid.addWidget(QtWidgets.QLabel("Input GIF"), 0, 0)
        grid.addWidget(self.inp_edit, 0, 1)
        grid.addWidget(self.inp_btn, 0, 2)
        grid.addWidget(QtWidgets.QLabel("Output Folder"), 1, 0)
        grid.addWidget(self.out_edit, 1, 1)
        grid.addWidget(self.out_btn, 1, 2)

        # Size / mode
        self.w_spin = QtWidgets.QSpinBox(); self.w_spin.setRange(1, 10000); self.w_spin.setValue(128)
        self.h_spin = QtWidgets.QSpinBox(); self.h_spin.setRange(1, 10000); self.h_spin.setValue(160)

        self.mode_combo = QtWidgets.QComboBox()
        self.mode_combo.addItem("Fit inside (keep AR)", ResizeMode.FIT)
        self.mode_combo.addItem("Fill & crop (cover)", ResizeMode.FILL)

        self.frames_combo = QtWidgets.QComboBox()
        self.frames_combo.addItem("First frame only", FramesMode.FIRST)
        self.frames_combo.addItem("All frames", FramesMode.ALL)

        grid.addWidget(QtWidgets.QLabel("Target Width"), 2, 0)
        grid.addWidget(self.w_spin, 2, 1)
        grid.addWidget(QtWidgets.QLabel("Resize Mode"), 2, 2)
        grid.addWidget(self.mode_combo, 2, 3)

        grid.addWidget(QtWidgets.QLabel("Target Height"), 3, 0)
        grid.addWidget(self.h_spin, 3, 1)
        grid.addWidget(QtWidgets.QLabel("Frames"), 3, 2)
        grid.addWidget(self.frames_combo, 3, 3)

        # Formats
        form_box = QtWidgets.QGroupBox("Output Formats")
        root.addWidget(form_box)
        fgrid = QtWidgets.QGridLayout(form_box)
        self.chk_pbm = QtWidgets.QCheckBox("PBM — 1‑bit Black/White")
        self.chk_pgm = QtWidgets.QCheckBox("PGM — Grayscale")
        self.chk_ppm = QtWidgets.QCheckBox("PPM — RGB")
        self.chk_pgm.setChecked(True)
        self.chk_ppm.setChecked(True)
        fgrid.addWidget(self.chk_pbm, 0, 0)
        fgrid.addWidget(self.chk_pgm, 0, 1)
        fgrid.addWidget(self.chk_ppm, 0, 2)

        # PBM options
        pbm_box = QtWidgets.QGroupBox("PBM Options")
        root.addWidget(pbm_box)
        pgrid = QtWidgets.QGridLayout(pbm_box)
        self.pbm_thresh = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal); self.pbm_thresh.setRange(0, 100); self.pbm_thresh.setValue(50)
        self.pbm_thresh_lbl = QtWidgets.QLabel("50%")
        self.pbm_dither = QtWidgets.QComboBox()
        self.pbm_dither.addItem("None (simple threshold)", PBMDither.NONE)
        self.pbm_dither.addItem("Ordered 8×8", PBMDither.ORDERED_8x8)
        self.pbm_dither.addItem("Floyd–Steinberg", PBMDither.FLOYD)
        pgrid.addWidget(QtWidgets.QLabel("Threshold"), 0, 0)
        pgrid.addWidget(self.pbm_thresh, 0, 1)
        pgrid.addWidget(self.pbm_thresh_lbl, 0, 2)
        pgrid.addWidget(QtWidgets.QLabel("Dither"), 1, 0)
        pgrid.addWidget(self.pbm_dither, 1, 1)

        # Action bar
        bar = QtWidgets.QHBoxLayout(); root.addLayout(bar)
        self.progress = QtWidgets.QProgressBar(); self.progress.setRange(0, 100)
        self.run_btn = QtWidgets.QPushButton("Export"); self.run_btn.setDefault(True)
        bar.addStretch(1); bar.addWidget(self.progress, 2); bar.addWidget(self.run_btn)

        # Log
        self.log = QtWidgets.QPlainTextEdit(); self.log.setReadOnly(True); self.log.setMaximumBlockCount(3000)
        root.addWidget(self.log, 1)

        # Status bar
        sb = QtWidgets.QStatusBar(); self.setStatusBar(sb)
        sb.showMessage("Ready. Ensure a portable ImageMagick exists under vendor/ or magick is in PATH.")

        # Menu
        help_menu = self.menuBar().addMenu("Help")
        about_act = QtGui.QAction("About", self); help_menu.addAction(about_act)
        about_act.triggered.connect(self._show_about)

    def _wire(self) -> None:
        self.inp_btn.clicked.connect(self._choose_input)
        self.out_btn.clicked.connect(self._choose_output)
        self.pbm_thresh.valueChanged.connect(lambda v: self.pbm_thresh_lbl.setText(f"{v}%"))
        self.run_btn.clicked.connect(self._on_export)

    # Slots & helpers
    def _choose_input(self) -> None:
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, "Choose GIF", "", "GIF Images (*.gif)")
        if path:
            self.inp_edit.setText(path)

    def _choose_output(self) -> None:
        path = QtWidgets.QFileDialog.getExistingDirectory(self, "Choose Output Folder")
        if path:
            self.out_edit.setText(path)

    def _append_log(self, text: str) -> None:
        ts = dt.datetime.now().strftime("%H:%M:%S")
        self.log.appendPlainText(f"[{ts}] {text}")

    def _on_export(self) -> None:
        try:
            job = self._read_form()
        except ValueError as e:
            QtWidgets.QMessageBox.warning(self, "Invalid Input", str(e))
            return

        self.progress.setValue(0)
        self.run_btn.setEnabled(False)
        self._append_log("Starting export…")

        worker = ConvertWorker(job)
        self.worker = worker
        worker.emitter.progressed.connect(self.progress.setValue)
        worker.emitter.logged.connect(self._append_log)
        worker.emitter.finished.connect(self._on_finished)
        worker.start()

    def _on_finished(self, ok: bool, msg: str) -> None:
        self._append_log(msg)
        self.statusBar().showMessage(msg, 8000)
        self.run_btn.setEnabled(True)

    def _read_form(self) -> ConvertJob:
        inp = Path(self.inp_edit.text().strip())
        if not inp.exists() or inp.suffix.lower() != ".gif":
            raise ValueError("Please choose a valid *.gif file.")
        outdir = Path(self.out_edit.text().strip())
        if not outdir:
            raise ValueError("Please choose an output folder.")
        w = int(self.w_spin.value()); h = int(self.h_spin.value())
        if w <= 0 or h <= 0:
            raise ValueError("Width/Height must be positive.")
        make_pbm = self.chk_pbm.isChecked(); make_pgm = self.chk_pgm.isChecked(); make_ppm = self.chk_ppm.isChecked()
        if not (make_pbm or make_pgm or make_ppm):
            raise ValueError("Select at least one output format: PBM/PGM/PPM.")
        job = ConvertJob(
            input_gif=inp,
            output_dir=outdir,
            width=w,
            height=h,
            resize_mode=self.mode_combo.currentData(),
            frames_mode=self.frames_combo.currentData(),
            make_pbm=make_pbm,
            make_pgm=make_pgm,
            make_ppm=make_ppm,
            pbm_threshold=int(self.pbm_thresh.value()),
            pbm_dither=self.pbm_dither.currentData(),
        )
        return job

    def _show_about(self) -> None:
        QtWidgets.QMessageBox.information(
            self,
            "About",
            (
                f"{APP_NAME} {APP_VERSION}\n\n"
                "Convert GIF to PBM/PGM/PPM using ImageMagick.\n"
                "Qt6‑compatible HiDPI handling.\n"
                "Portable‑friendly (auto‑locate vendor/imagemagick).\n\n"
                "Author: ChatGPT (for Lynx)\nLicense: MIT"
            ),
        )

# ---------------------------------------------------------------------------
# Application entrypoint
# ---------------------------------------------------------------------------

def _install_exception_hook() -> None:
    def handler(exc_type, exc, tb):
        # Show a friendly dialog instead of silent crash when running as GUI
        import traceback
        text = "".join(traceback.format_exception(exc_type, exc, tb))
        QtWidgets.QMessageBox.critical(None, f"{APP_NAME} — Unhandled Error", text)
    sys.excepthook = handler

def _enable_hidpi_if_available() -> None:
    # Qt6: HiDPI is on by default; on Qt5 these attributes may exist.
    try:
        AppAttr = getattr(QtCore.Qt, "ApplicationAttribute", None)
        if AppAttr is not None and hasattr(AppAttr, "AA_EnableHighDpiScaling"):
            QtWidgets.QApplication.setAttribute(AppAttr.AA_EnableHighDpiScaling)
        if AppAttr is not None and hasattr(AppAttr, "AA_UseHighDpiPixmaps"):
            QtWidgets.QApplication.setAttribute(AppAttr.AA_UseHighDpiPixmaps)
    except Exception:
        pass

def main() -> None:
    _enable_hidpi_if_available()
    app = QtWidgets.QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(APP_VERSION)

    _install_exception_hook()

    w = MainWindow()
    w.show()
    sys.exit(app.exec())

if __name__ == "__main__":
    main()
