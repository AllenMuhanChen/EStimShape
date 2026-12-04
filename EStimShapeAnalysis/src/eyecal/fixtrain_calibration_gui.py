"""
FixTrain manual eye calibration.

While the monkey isn't fixation trained, FixTrain runs with a huge eye window so every trial
passes, and the monkey naturally looks at the images. This GUI shows the raw eye voltages
recorded while each image was up, coloured by where the image was. You click the centre of
each cloud (one centroid per target position), the calibration is fitted from those centroids,
and you can save it to the monkey's FixTrain DB. Next session, with the better calibration,
tighten the eye window in cFixTrain and repeat.

How to use:
  1. Set `monkey` at the top of main() and run this script.
  2. Pick one or more sessions (ctrl/shift-click), the eye, and press "Load eye data".
  3. Select a target in the Targets list, then click its cloud's centre in the left plot
     (the next target without a centroid is selected automatically). Click again to move it.
     Zoom/pan with the toolbar; clicks don't place centroids while zoom/pan is on.
  4. With 3+ targets placed (not all on one line) the new calibration is fitted. The right plot
     shows the same eye samples in degrees with that calibration: clouds should sit on their
     target squares.
  5. "Save calibration to DB" writes it to SystemVar (new rows; older calibrations are kept
     as history).

Calibration model (xper LinearMappingAlgorithm):
  H = H0 + Sxh*X + Syh*Y,  V = V0 + Sxv*X + Syv*Y   (X, Y deg; H, V volts)
fitted by least squares on the centroids (exact with 3 centroids).
"""
import sys
from typing import Dict, List, Optional, Tuple

import numpy as np
from PyQt5.QtCore import Qt
from PyQt5.QtGui import QColor, QFont
from PyQt5.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QComboBox, QHBoxLayout, QLabel,
                             QListWidget, QListWidgetItem, QMainWindow, QMessageBox, QPushButton, QSplitter,
                             QVBoxLayout, QWidget)
from matplotlib.backends.backend_qt5agg import FigureCanvasQTAgg, NavigationToolbar2QT
from matplotlib.figure import Figure
from matplotlib import colormaps

from src.eyecal.fixtrain_eye_data import (EYE_IDS, Calibration, EyeData, FixTrainDb, fit_calibration,
                                          load_eye_data, load_sessions)

Target = Tuple[float, float]


def main():
    # ---------------- PARAMETERS ----------------
    monkey = ""  # same name as in setup_fixtrain_db.py -> allen_fixtrain_<monkey>
    default_eye = "leftIscan"  # "leftIscan" or "rightIscan"
    max_points_per_target = 4000  # random subsample per target, for plotting only
    # --------------------------------------------
    if not monkey:
        raise ValueError("Set `monkey` at the top of main() in fixtrain_calibration_gui.py")

    from src.startup.setup_fixtrain_db import fixtrain_database_name
    from src.startup.startup_system import HOST, PASS, USER
    db = FixTrainDb(fixtrain_database_name(monkey), HOST, USER, PASS)
    run_gui(db, default_eye, max_points_per_target)


def run_gui(db, default_eye="leftIscan", max_points_per_target=4000):
    app = QApplication.instance() or QApplication(sys.argv)
    window = FixTrainCalibrationWindow(db, default_eye, max_points_per_target)
    window.show()
    app.exec_()


class FixTrainCalibrationWindow(QMainWindow):
    def __init__(self, db, default_eye="leftIscan", max_points_per_target=4000):
        super().__init__()
        self.db = db
        self.max_points_per_target = max_points_per_target
        self.rng = np.random.default_rng(0)

        self.eye_data: Optional[EyeData] = None
        self.loaded_eye: Optional[str] = None
        self.targets: List[Target] = []
        self.target_colors: Dict[Target, tuple] = {}
        self.target_trial_counts: Dict[Target, int] = {}
        self.centroids: Dict[Target, Tuple[float, float]] = {}
        self.current_cal: Optional[Calibration] = None
        self.new_cal: Optional[Calibration] = None
        self.fit_problem: str = ""

        self.setWindowTitle(f"FixTrain eye calibration: {db.database}")
        self.resize(1700, 900)
        font = QFont()
        font.setPointSize(11)
        self.setFont(font)
        self._build_ui(default_eye)
        self._load_sessions()

    # ------------------------------------------------------------------ UI
    def _build_ui(self, default_eye):
        controls = QWidget()
        c = QVBoxLayout(controls)

        c.addWidget(QLabel("<b>Sessions</b> (ctrl/shift-click for several)"))
        self.session_list = QListWidget()
        self.session_list.setSelectionMode(QAbstractItemView.ExtendedSelection)
        c.addWidget(self.session_list, stretch=2)

        row = QHBoxLayout()
        row.addWidget(QLabel("Eye:"))
        self.eye_combo = QComboBox()
        self.eye_combo.addItems(EYE_IDS)
        self.eye_combo.setCurrentText(default_eye)
        row.addWidget(self.eye_combo)
        c.addLayout(row)

        self.completed_only = QCheckBox("Completed trials only")
        c.addWidget(self.completed_only)

        self.load_button = QPushButton("Load eye data")
        self.load_button.clicked.connect(self._load_eye_data)
        c.addWidget(self.load_button)

        c.addWidget(QLabel("<b>Targets</b> (select, then click its cloud's centre)"))
        self.target_list = QListWidget()
        self.target_list.currentRowChanged.connect(lambda _: self._redraw())
        c.addWidget(self.target_list, stretch=2)

        self.highlight_selected = QCheckBox("Grey out the other targets' samples")
        self.highlight_selected.setChecked(True)
        self.highlight_selected.stateChanged.connect(self._redraw)
        c.addWidget(self.highlight_selected)

        row = QHBoxLayout()
        b = QPushButton("Clear selected centroid")
        b.clicked.connect(self._clear_selected_centroid)
        row.addWidget(b)
        b = QPushButton("Clear all")
        b.clicked.connect(self._clear_all_centroids)
        row.addWidget(b)
        c.addLayout(row)

        self.show_current = QCheckBox("Show where the current calibration puts each target")
        self.show_current.setChecked(True)
        self.show_current.stateChanged.connect(self._redraw)
        c.addWidget(self.show_current)

        self.cal_label = QLabel()
        self.cal_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        mono = QFont("Monospace")
        mono.setStyleHint(QFont.TypeWriter)
        mono.setPointSize(11)
        self.cal_label.setFont(mono)
        self.cal_label.setWordWrap(True)
        c.addWidget(self.cal_label)

        self.save_button = QPushButton("Save calibration to DB")
        self.save_button.clicked.connect(self._save)
        self.save_button.setEnabled(False)
        c.addWidget(self.save_button)

        self.status = QLabel()
        self.status.setWordWrap(True)
        c.addWidget(self.status)

        plots = QWidget()
        p = QVBoxLayout(plots)
        self.figure = Figure(figsize=(12, 6), constrained_layout=True)
        self.canvas = FigureCanvasQTAgg(self.figure)
        self.toolbar = NavigationToolbar2QT(self.canvas, self)
        p.addWidget(self.toolbar)
        p.addWidget(self.canvas)
        self.ax_volt, self.ax_deg = self.figure.subplots(1, 2)
        self.canvas.mpl_connect("button_press_event", self._on_click)

        splitter = QSplitter()
        splitter.addWidget(controls)
        splitter.addWidget(plots)
        splitter.setSizes([420, 1280])
        self.setCentralWidget(splitter)
        self._redraw()

    # ------------------------------------------------------------------ data
    def _load_sessions(self):
        self.sessions = sorted(load_sessions(self.db), key=lambda s: s.start, reverse=True)
        self.session_list.clear()
        for s in self.sessions:
            self.session_list.addItem(s.label())
        if self.sessions:
            self.session_list.item(0).setSelected(True)
            self._set_status(f"{len(self.sessions)} sessions in {self.db.database}.")
        else:
            self._set_status(f"No FixTrain sessions with trials in {self.db.database} yet.")

    def _load_eye_data(self):
        rows = sorted(i.row() for i in self.session_list.selectedIndexes())
        if not rows:
            self._set_status("Select at least one session.")
            return
        eye = self.eye_combo.currentText()
        self._set_status("Loading ...")
        QApplication.processEvents()
        data, trials = load_eye_data(self.db, [self.sessions[r] for r in rows], eye)
        if self.completed_only.isChecked():
            keep = data.completed
            data = EyeData(data.hv[keep], data.target[keep], data.completed[keep], data.trial_index[keep])
        self.eye_data = data
        self.loaded_eye = eye
        self.current_cal = self.db.read_calibration(eye)

        self.targets = data.targets()
        cmap = colormaps["tab10"] if len(self.targets) <= 10 else colormaps["tab20"]
        self.target_colors = {t: cmap(i % cmap.N) for i, t in enumerate(self.targets)}
        self.target_trial_counts = {}
        for t in self.targets:
            mask = self._mask(t)
            self.target_trial_counts[t] = len(np.unique(data.trial_index[mask]))
        # keep centroids that still match a loaded target (e.g. after adding a session)
        self.centroids = {t: c for t, c in self.centroids.items() if t in self.target_colors}
        self._subsample()
        self._refresh_target_list(select_next=True)
        self._refit()
        n_trials = len(np.unique(data.trial_index))
        self._set_status(f"{eye}: {len(data.hv)} samples from {n_trials} trials, {len(self.targets)} target positions.")

    def _mask(self, t: Target) -> np.ndarray:
        return np.all(np.isclose(self.eye_data.target, t, atol=1e-3), axis=1)

    def _subsample(self):
        self.plot_idx = {}
        for t in self.targets:
            idx = np.flatnonzero(self._mask(t))
            if len(idx) > self.max_points_per_target:
                idx = self.rng.choice(idx, self.max_points_per_target, replace=False)
            self.plot_idx[t] = idx

    # ------------------------------------------------------------------ targets / centroids
    def _refresh_target_list(self, select_next=False):
        selected = self._selected_target()
        self.target_list.blockSignals(True)
        self.target_list.clear()
        for t in self.targets:
            c = self.centroids.get(t)
            state = f"centroid ({c[0]:.3f}, {c[1]:.3f}) V" if c else "no centroid"
            item = QListWidgetItem(f"●  ({t[0]:g}, {t[1]:g}) deg   {self.target_trial_counts[t]} trials   {state}")
            r, g, b, _ = self.target_colors[t]
            item.setForeground(QColor(int(r * 255), int(g * 255), int(b * 255)))
            item.setData(Qt.UserRole, t)
            self.target_list.addItem(item)
        self.target_list.blockSignals(False)
        if select_next:
            nxt = next((i for i, t in enumerate(self.targets) if t not in self.centroids), None)
            if nxt is not None:
                self.target_list.setCurrentRow(nxt)
        elif selected in self.targets:
            self.target_list.setCurrentRow(self.targets.index(selected))

    def _selected_target(self) -> Optional[Target]:
        item = self.target_list.currentItem()
        return tuple(item.data(Qt.UserRole)) if item else None

    def _on_click(self, event):
        if event.inaxes is not self.ax_volt or event.button != 1 or self.toolbar.mode:
            return
        t = self._selected_target()
        if t is None or self.eye_data is None:
            self._set_status("Load eye data and select a target first.")
            return
        self.centroids[t] = (event.xdata, event.ydata)
        self._refresh_target_list(select_next=True)
        self._refit()

    def _clear_selected_centroid(self):
        t = self._selected_target()
        if t in self.centroids:
            del self.centroids[t]
            self._refresh_target_list()
            self._refit()

    def _clear_all_centroids(self):
        self.centroids = {}
        self._refresh_target_list(select_next=True)
        self._refit()

    # ------------------------------------------------------------------ fit / save
    def _refit(self):
        placed = [t for t in self.targets if t in self.centroids]
        self.new_cal, self.fit_problem = None, ""
        if len(placed) < 3:
            self.fit_problem = f"Place centroids on at least 3 targets ({len(placed)} so far)."
        else:
            try:
                self.new_cal = fit_calibration(placed, [self.centroids[t] for t in placed])
            except (ValueError, np.linalg.LinAlgError) as e:
                self.fit_problem = str(e)
        self.save_button.setEnabled(self.new_cal is not None)
        self._update_cal_label()
        self._redraw()

    def _update_cal_label(self):
        text = ""
        if self.current_cal is not None:
            text += f"Current calibration ({self.loaded_eye}):\n{self.current_cal}\n\n"
        if self.new_cal is not None:
            text += f"New calibration:\n{self.new_cal}\n"
            placed = [t for t in self.targets if t in self.centroids]
            if len(placed) > 3:
                resid = self.new_cal.volt_to_deg(np.array([self.centroids[t] for t in placed])) - np.array(placed)
                text += f"Centroid error with new fit: mean {np.mean(np.hypot(*resid.T)):.2f} deg\n"
        elif self.fit_problem:
            text += f"New calibration: {self.fit_problem}\n"
        self.cal_label.setText(text)

    def _save(self):
        if self.new_cal is None:
            return
        answer = QMessageBox.question(
            self, "Save calibration",
            f"Write the new calibration for {self.loaded_eye} to {self.db.database}?\n\n{self.new_cal}")
        if answer != QMessageBox.Yes:
            return
        tstamp = self.db.write_calibration(self.loaded_eye, self.new_cal)
        self.current_cal = self.db.read_calibration(self.loaded_eye)
        self._update_cal_label()
        self._redraw()
        self._set_status(f"Saved {self.loaded_eye} calibration to {self.db.database} (tstamp {tstamp}).")

    # ------------------------------------------------------------------ plotting
    def _redraw(self):
        av, ad = self.ax_volt, self.ax_deg
        av.clear()
        ad.clear()
        av.set_title("Eye voltage (image up)", fontsize=14)
        av.set_xlabel("H (V)", fontsize=13)
        av.set_ylabel("V (V)", fontsize=13)
        ad.set_xlabel("X (deg)", fontsize=13)
        ad.set_ylabel("Y (deg)", fontsize=13)
        for ax in (av, ad):
            ax.tick_params(labelsize=11)

        if self.eye_data is None or not self.targets:
            ad.set_title("Eye position (deg)", fontsize=14)
            self.canvas.draw_idle()
            return

        cal = self.new_cal or (self.current_cal if self.show_current.isChecked() else None)
        ad.set_title("Eye (deg), new calibration" if self.new_cal else
                     ("Eye (deg), current calibration" if cal else "Eye position (deg)"), fontsize=14)

        selected = self._selected_target()
        grey_others = self.highlight_selected.isChecked() and selected is not None
        # selected target drawn last so it is on top
        for t in sorted(self.targets, key=lambda t: t == selected):
            color = self.target_colors[t]
            hv = self.eye_data.hv[self.plot_idx[t]]
            if grey_others and t != selected:
                av.scatter(hv[:, 0], hv[:, 1], s=3, color="0.75", alpha=0.25, linewidths=0, rasterized=True)
            else:
                av.scatter(hv[:, 0], hv[:, 1], s=4, color=color, alpha=0.35, linewidths=0, rasterized=True)
            if cal is not None and len(hv):
                deg = cal.volt_to_deg(hv)
                ad.scatter(deg[:, 0], deg[:, 1], s=3, color=color, alpha=0.25, linewidths=0, rasterized=True)
            ad.scatter([t[0]], [t[1]], marker="s", s=160, color=color, edgecolors="black", linewidths=1.5,
                       zorder=5)

        # voltage axes follow the data (not the current-calibration squares, which can be far off)
        lo = np.percentile(self.eye_data.hv, 0.5, axis=0)
        hi = np.percentile(self.eye_data.hv, 99.5, axis=0)
        pad = 0.1 * np.maximum(hi - lo, 1e-3)
        av.set_xlim(lo[0] - pad[0], hi[0] + pad[0])
        av.set_ylim(lo[1] - pad[1], hi[1] + pad[1])

        if self.show_current.isChecked() and self.current_cal is not None:
            pred = self.current_cal.deg_to_volt(np.array(self.targets))
            for t, (h, v) in zip(self.targets, pred):
                av.scatter([h], [v], marker="s", s=140, facecolors="none", edgecolors=[self.target_colors[t]],
                           linewidths=2, zorder=4)
        for t, (h, v) in self.centroids.items():
            av.scatter([h], [v], marker="o", s=180, color=self.target_colors[t], edgecolors="black",
                       linewidths=2, zorder=6)

        ad.set_aspect("equal", adjustable="datalim")
        self.canvas.draw_idle()

    def _set_status(self, text):
        self.status.setText(text)


if __name__ == "__main__":
    main()
