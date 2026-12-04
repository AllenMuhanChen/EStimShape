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
  2. Pick one or more sessions (ctrl/shift-click) and press "Load eye data" (loads both eyes;
     the Eye box switches between them, each eye keeps its own centroids).
     "Delete selected sessions" permanently removes bad sessions from the DB (after a confirmation).
     "Skip first / last ms" drops samples from the start / end of every image-up period
     (e.g. while the eye is still moving to the image); it updates the plots without reloading.
  3. Select a target in the Targets list, then click its cloud's centre in the left plot
     (the next target without a centroid is selected automatically). Click again to move it.
     Zoom/pan with the toolbar; clicks don't place centroids while zoom/pan is on.
  4. With 3+ targets placed (not all on one line) the new calibration is fitted. The right plot
     shows the same eye samples in degrees with that calibration: clouds should sit on their
     target squares.
  5. "Save calibration to DB" writes it to SystemVar for each eye that has a fit (new rows;
     older calibrations are kept as history).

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
                             QListWidget, QListWidgetItem, QMainWindow, QMessageBox, QPushButton, QSpinBox,
                             QSplitter, QVBoxLayout, QWidget)
from matplotlib.backends.backend_qt5agg import FigureCanvasQTAgg, NavigationToolbar2QT
from matplotlib.figure import Figure
from matplotlib import colormaps
from matplotlib.colors import to_rgba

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


class _EyeState:
    """Everything that is per eye (both eyes are loaded together; the Eye box switches between them)."""

    def __init__(self):
        self.loaded_data: Optional[EyeData] = None  # everything loaded
        self.eye_data: Optional[EyeData] = None  # after completed-only / time trimming
        self.target_trial_counts: Dict[Target, int] = {}
        self.plot_idx: Dict[Target, np.ndarray] = {}
        self.centroids: Dict[Target, Tuple[float, float]] = {}
        self.current_cal: Optional[Calibration] = None
        self.new_cal: Optional[Calibration] = None
        self.fit_problem: str = ""


def _eye_property(name):
    return property(lambda self: getattr(self.state, name), lambda self, v: setattr(self.state, name, v))


class FixTrainCalibrationWindow(QMainWindow):
    # per-eye state of the eye selected in the Eye box
    loaded_data = _eye_property("loaded_data")
    eye_data = _eye_property("eye_data")
    target_trial_counts = _eye_property("target_trial_counts")
    plot_idx = _eye_property("plot_idx")
    centroids = _eye_property("centroids")
    current_cal = _eye_property("current_cal")
    new_cal = _eye_property("new_cal")
    fit_problem = _eye_property("fit_problem")

    def __init__(self, db, default_eye="leftIscan", max_points_per_target=4000):
        super().__init__()
        self.db = db
        self.max_points_per_target = max_points_per_target
        self.rng = np.random.default_rng(0)

        self.eye_states = {eye: _EyeState() for eye in EYE_IDS}
        self.loaded = False
        self.targets: List[Target] = []
        self.target_colors: Dict[Target, tuple] = {}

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

        self.delete_button = QPushButton("Delete selected sessions…")
        self.delete_button.clicked.connect(self._delete_sessions)
        c.addWidget(self.delete_button)

        row = QHBoxLayout()
        row.addWidget(QLabel("Eye (both are loaded):"))
        self.eye_combo = QComboBox()
        self.eye_combo.addItems(EYE_IDS)
        self.eye_combo.setCurrentText(default_eye)
        self.eye_combo.currentTextChanged.connect(self._on_eye_changed)
        row.addWidget(self.eye_combo)
        c.addLayout(row)

        self.completed_only = QCheckBox("Completed trials only")
        self.completed_only.stateChanged.connect(self._apply_filters)
        c.addWidget(self.completed_only)

        # cut time off the start / end of each image-up period
        row = QHBoxLayout()
        row.addWidget(QLabel("Skip first"))
        self.skip_first_ms = QSpinBox()
        row.addWidget(QLabel("ms"))
        row.insertWidget(1, self.skip_first_ms)
        row.addWidget(QLabel("   Skip last"))
        self.skip_last_ms = QSpinBox()
        row.addWidget(self.skip_last_ms)
        row.addWidget(QLabel("ms"))
        for box in (self.skip_first_ms, self.skip_last_ms):
            box.setRange(0, 60000)
            box.setSingleStep(50)
            box.setKeyboardTracking(False)
            box.valueChanged.connect(self._apply_filters)
        c.addLayout(row)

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

        self.shade_by_time = QCheckBox("Shade by time: light = start of window, full colour = end")
        self.shade_by_time.setChecked(True)
        self.shade_by_time.stateChanged.connect(self._redraw)
        c.addWidget(self.shade_by_time)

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

        self.save_button = QPushButton("Save calibration to DB (both eyes)")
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

    def _delete_sessions(self):
        rows = sorted(i.row() for i in self.session_list.selectedIndexes())
        if not rows:
            self._set_status("Select the sessions to delete.")
            return
        sessions = [self.sessions[r] for r in rows]
        listing = "\n".join(s.label() for s in sessions)
        answer = QMessageBox.warning(
            self, "Delete sessions",
            f"Permanently delete these sessions from {self.db.database}?\n\n{listing}\n\n"
            f"This removes their BehMsg and BehMsgEye rows and cannot be undone. "
            f"Saved calibrations (SystemVar) are kept.",
            QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel)
        if answer != QMessageBox.Yes:
            return
        n_beh = n_eye = 0
        for sess in sessions:
            b, e = self.db.delete_session(sess)
            n_beh += b
            n_eye += e
        self._load_sessions()
        self._set_status(f"Deleted {len(sessions)} session(s): {n_beh} BehMsg and {n_eye} BehMsgEye rows. "
                         f"Press Load eye data to refresh the plots.")

    @property
    def state(self) -> _EyeState:
        return self.eye_states[self.eye_combo.currentText()]

    @property
    def loaded_eye(self) -> str:
        return self.eye_combo.currentText()

    def _load_eye_data(self):
        rows = sorted(i.row() for i in self.session_list.selectedIndexes())
        if not rows:
            self._set_status("Select at least one session.")
            return
        self._set_status("Loading ...")
        QApplication.processEvents()
        data = load_eye_data(self.db, [self.sessions[r] for r in rows], EYE_IDS)

        targets = set()
        for d in data.values():
            targets.update(d.targets())
        self.targets = sorted(targets, key=lambda t: (np.hypot(*t), np.arctan2(t[1], t[0])))
        cmap = colormaps["tab10"] if len(self.targets) <= 10 else colormaps["tab20"]
        self.target_colors = {t: cmap(i % cmap.N) for i, t in enumerate(self.targets)}
        for eye, st in self.eye_states.items():
            st.loaded_data = data[eye]
            st.current_cal = self.db.read_calibration(eye)
            # keep centroids that still match a loaded target (e.g. after adding a session)
            st.centroids = {t: c for t, c in st.centroids.items() if t in self.target_colors}
        self.loaded = True
        self._apply_filters(select_next=True)

    def _on_eye_changed(self, _):
        if not self.loaded:
            return
        self._refresh_target_list(select_next=True)
        self._refit()
        self._update_status()

    def _apply_filters(self, *_, select_next=False):
        """Completed-only and skip first/last ms of each image-up period, for both eyes. No reloading."""
        if not self.loaded:
            return
        for st in self.eye_states.values():
            d = st.loaded_data
            keep = (d.ms_after_on >= self.skip_first_ms.value()) & (d.ms_before_off >= self.skip_last_ms.value())
            if self.completed_only.isChecked():
                keep &= d.completed
            st.eye_data = d.subset(keep)
            st.target_trial_counts = {t: len(np.unique(st.eye_data.trial_index[self._mask(t, st.eye_data)]))
                                      for t in self.targets}
            st.plot_idx = self._subsample(st.eye_data)
        self._refresh_target_list(select_next=select_next)
        self._refit()
        self._update_status()

    def _update_status(self):
        d = self.eye_data
        n_trials = len(np.unique(d.trial_index))
        self._set_status(f"{self.loaded_eye}: {len(d.hv)} samples from {n_trials} trials, "
                         f"{len(self.targets)} target positions.")

    def _mask(self, t: Target, data: Optional[EyeData] = None) -> np.ndarray:
        data = self.eye_data if data is None else data
        return np.all(np.isclose(data.target, t, atol=1e-3), axis=1)

    def _subsample(self, data: EyeData) -> Dict[Target, np.ndarray]:
        plot_idx = {}
        for t in self.targets:
            idx = np.flatnonzero(self._mask(t, data))
            if len(idx) > self.max_points_per_target:
                idx = self.rng.choice(idx, self.max_points_per_target, replace=False)
            plot_idx[t] = idx
        return plot_idx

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
        if t is None or not self.loaded:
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
        self.save_button.setEnabled(any(st.new_cal is not None for st in self.eye_states.values()))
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
        if self.loaded:
            other = [e for e in EYE_IDS if e != self.loaded_eye][0]
            text += f"\n{other}: " + ("new calibration fitted" if self.eye_states[other].new_cal
                                       else "no new calibration yet") + "\n"
        self.cal_label.setText(text)

    def _save(self):
        fitted = {eye: st.new_cal for eye, st in self.eye_states.items() if st.new_cal is not None}
        if not fitted:
            return
        missing = [eye for eye in EYE_IDS if eye not in fitted]
        text = f"Write the new calibration to {self.db.database}?\n\n"
        text += "\n\n".join(f"{eye}:\n{cal}" for eye, cal in fitted.items())
        if missing:
            text += f"\n\n{', '.join(missing)} has no new calibration and is left as it is."
        if QMessageBox.question(self, "Save calibration", text) != QMessageBox.Yes:
            return
        for eye, cal in fitted.items():
            self.db.write_calibration(eye, cal)
            self.eye_states[eye].current_cal = self.db.read_calibration(eye)
        self._update_cal_label()
        self._redraw()
        self._set_status(f"Saved calibration for {', '.join(fitted)} to {self.db.database}.")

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

        if not self.loaded or not self.targets:
            ad.set_title("Eye position (deg)", fontsize=14)
            self.canvas.draw_idle()
            return

        cal = self.new_cal or (self.current_cal if self.show_current.isChecked() else None)
        ad.set_title("New calibration (deg)" if self.new_cal else
                     ("Current calibration (deg)" if cal else "Eye position (deg)"), fontsize=14)

        selected = self._selected_target()
        grey_others = self.highlight_selected.isChecked() and selected is not None
        # selected target drawn last so it is on top
        shade = self.shade_by_time.isChecked()
        for t in sorted(self.targets, key=lambda t: t == selected):
            color = self.target_colors[t]
            idx = self.plot_idx[t]
            if shade:
                frac = self._time_fraction(idx)
                idx = idx[np.argsort(frac)]  # later samples drawn on top
                colors = self._shaded_colors(color, np.sort(frac))
            else:
                colors = np.tile(to_rgba(color, 0.35), (len(idx), 1))
            hv = self.eye_data.hv[idx]
            if grey_others and t != selected:
                av.scatter(hv[:, 0], hv[:, 1], s=3, color="0.75", alpha=0.25, linewidths=0, rasterized=True)
            else:
                av.scatter(hv[:, 0], hv[:, 1], s=4, c=colors, linewidths=0, rasterized=True)
            if cal is not None and len(hv):
                deg = cal.volt_to_deg(hv)
                ad.scatter(deg[:, 0], deg[:, 1], s=3, c=colors, linewidths=0, rasterized=True)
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

    def _time_fraction(self, idx: np.ndarray) -> np.ndarray:
        """0 = start, 1 = end of each sample's image-up window (after Skip first / Skip last)."""
        d = self.eye_data
        a = d.ms_after_on[idx] - self.skip_first_ms.value()
        b = d.ms_before_off[idx] - self.skip_last_ms.value()
        return np.clip(a / np.maximum(a + b, 1e-9), 0, 1)

    @staticmethod
    def _shaded_colors(color, frac: np.ndarray) -> np.ndarray:
        """Target colour mixed with white: light and faint early in the window, full colour late."""
        rgb = np.array(to_rgba(color)[:3])
        weight = 0.25 + 0.75 * frac[:, None]
        out = np.empty((len(frac), 4))
        out[:, :3] = weight * rgb + (1 - weight) * 1.0
        out[:, 3] = 0.3 + 0.45 * frac
        return out

    def _set_status(self, text):
        self.status.setText(text)


if __name__ == "__main__":
    main()
