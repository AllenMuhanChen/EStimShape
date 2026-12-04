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
  2. Pick one or more sessions (ctrl/shift-click) and press "Load eye data (both eyes)".
     The plots are a 2x2 grid: left eye on top, right eye below; voltage on the left, degrees on the right.
     "Delete selected sessions" permanently removes bad sessions from the DB (after a confirmation).
     "Skip first / last ms" drops samples from the start / end of every image-up period
     (e.g. while the eye is still moving to the image); it updates the plots without reloading.
  3. Select a target in the Targets list, then click its cloud's centre in an eye's voltage plot
     (each eye has its own centroids). Click again to move it, right-click to remove it. The selection
     stays on that target; pick the next one yourself. Untick a target to hide it and leave it out of
     the fit. Zoom/pan with the toolbar; clicks don't place centroids while zoom/pan is on.
  4. With 3+ ticked targets placed (not all on one line) that eye's new calibration is fitted. Its
     degree plot shows the same eye samples in degrees with that calibration: clouds should sit on
     their target squares.
  5. "Save calibration to DB" writes it to SystemVar for each eye that has a fit (new rows;
     older calibrations are kept as history).

Calibration model (xper LinearMappingAlgorithm):
  H = H0 + Sxh*X + Syh*Y,  V = V0 + Sxv*X + Syv*Y   (X, Y deg; H, V volts)
fitted by least squares on the centroids (exact with 3 centroids).
"""
import sys
from typing import Dict, List, Optional, Tuple

import numpy as np
from PyQt5.QtCore import QSize, Qt
from PyQt5.QtGui import QColor, QFont, QIcon, QPixmap
from PyQt5.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QHBoxLayout, QLabel,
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
    max_points_per_target = 4000  # random subsample per target, for plotting only
    # --------------------------------------------
    if not monkey:
        raise ValueError("Set `monkey` at the top of main() in fixtrain_calibration_gui.py")

    from src.startup.setup_fixtrain_db import fixtrain_database_name
    from src.startup.startup_system import HOST, PASS, USER
    db = FixTrainDb(fixtrain_database_name(monkey), HOST, USER, PASS)
    run_gui(db, max_points_per_target)


def run_gui(db, max_points_per_target=4000):
    app = QApplication.instance() or QApplication(sys.argv)
    window = FixTrainCalibrationWindow(db, max_points_per_target)
    window.show()
    app.exec_()


class _EyeState:
    """Everything that is per eye. Both eyes are loaded and shown together."""

    def __init__(self):
        self.loaded_data: Optional[EyeData] = None  # everything loaded
        self.eye_data: Optional[EyeData] = None  # after completed-only / time trimming
        self.plot_idx: Dict[Target, np.ndarray] = {}
        self.centroids: Dict[Target, Tuple[float, float]] = {}
        self.current_cal: Optional[Calibration] = None
        self.new_cal: Optional[Calibration] = None
        self.fit_problem: str = ""


EYE_LABEL = {"leftIscan": "Left eye", "rightIscan": "Right eye"}


class FixTrainCalibrationWindow(QMainWindow):
    def __init__(self, db, max_points_per_target=4000):
        super().__init__()
        self.db = db
        self.max_points_per_target = max_points_per_target
        self.rng = np.random.default_rng(0)

        self.eyes: Dict[str, _EyeState] = {eye: _EyeState() for eye in EYE_IDS}
        self.loaded = False
        self.targets: List[Target] = []
        self.target_colors: Dict[Target, tuple] = {}
        self.target_trial_counts: Dict[Target, int] = {}
        self.disabled_targets = set()  # unticked in the Targets list: hidden and left out of the fit

        self.setWindowTitle(f"FixTrain eye calibration: {db.database}")
        self.resize(1800, 1000)
        font = QFont()
        font.setPointSize(11)
        self.setFont(font)
        self._build_ui()
        self._load_sessions()

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        controls = QWidget()
        c = QVBoxLayout(controls)

        c.addWidget(QLabel("<b>Sessions</b> (ctrl/shift-click for several)"))
        self.session_list = QListWidget()
        self.session_list.setSelectionMode(QAbstractItemView.ExtendedSelection)
        c.addWidget(self.session_list, stretch=2)

        self.delete_button = QPushButton("Delete selected sessions…")
        self.delete_button.clicked.connect(self._delete_sessions)
        c.addWidget(self.delete_button)

        self.completed_only = QCheckBox("Completed trials only")
        self.completed_only.stateChanged.connect(self._apply_filters)
        c.addWidget(self.completed_only)

        # cut time off the start / end of each image-up period
        row = QHBoxLayout()
        row.addWidget(QLabel("Skip first"))
        self.skip_first_ms = QSpinBox()
        row.addWidget(self.skip_first_ms)
        row.addWidget(QLabel("ms   Skip last"))
        self.skip_last_ms = QSpinBox()
        row.addWidget(self.skip_last_ms)
        row.addWidget(QLabel("ms"))
        for box in (self.skip_first_ms, self.skip_last_ms):
            box.setRange(0, 60000)
            box.setSingleStep(50)
            box.setKeyboardTracking(False)
            box.valueChanged.connect(self._apply_filters)
        c.addLayout(row)

        self.load_button = QPushButton("Load eye data (both eyes)")
        self.load_button.clicked.connect(self._load_eye_data)
        c.addWidget(self.load_button)

        label = QLabel("<b>Targets</b>: select, then click its cloud's centre in each eye's voltage plot "
                       "(right-click removes it). Untick a target to hide it and leave it out of the fit.")
        label.setWordWrap(True)
        c.addWidget(label)
        self.target_list = QListWidget()
        self.target_list.setIconSize(QSize(18, 18))
        self.target_list.setMinimumHeight(230)
        # selected row: light grey with a dark outline, so the target's colour stays visible
        self.target_list.setStyleSheet(
            "QListWidget::item:selected { background: #d8d8d8; color: black; border: 2px solid #333; }")
        self.target_list.currentRowChanged.connect(lambda _: self._redraw())
        self.target_list.itemChanged.connect(self._on_target_toggled)
        c.addWidget(self.target_list, stretch=2)

        self.highlight_selected = QCheckBox("Grey out the other targets' samples")
        self.highlight_selected.setChecked(True)
        self.highlight_selected.stateChanged.connect(self._redraw)
        c.addWidget(self.highlight_selected)

        row = QHBoxLayout()
        b = QPushButton("Clear selected target")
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
        mono.setPointSize(10)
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
        self.figure = Figure(figsize=(12, 10), constrained_layout=True)
        self.canvas = FigureCanvasQTAgg(self.figure)
        self.toolbar = NavigationToolbar2QT(self.canvas, self)
        p.addWidget(self.toolbar)
        p.addWidget(self.canvas)
        axes = self.figure.subplots(len(EYE_IDS), 2)
        # rows = eyes; columns = voltage (click here), degrees
        self.ax = {eye: (axes[i][0], axes[i][1]) for i, eye in enumerate(EYE_IDS)}
        self.canvas.mpl_connect("button_press_event", self._on_click)

        splitter = QSplitter()
        splitter.addWidget(controls)
        splitter.addWidget(plots)
        splitter.setSizes([430, 1370])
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
        for eye, st in self.eyes.items():
            st.loaded_data = data[eye]
            st.current_cal = self.db.read_calibration(eye)
            # keep centroids that still match a loaded target (e.g. after adding a session)
            st.centroids = {t: c for t, c in st.centroids.items() if t in self.target_colors}
        self.disabled_targets &= set(self.targets)
        self.loaded = True
        self._apply_filters(select_first=True)

    def _apply_filters(self, *_, select_first=False):
        """Completed-only and skip first/last ms of each image-up period, for both eyes. No reloading."""
        if not self.loaded:
            return
        for st in self.eyes.values():
            d = st.loaded_data
            keep = (d.ms_after_on >= self.skip_first_ms.value()) & (d.ms_before_off >= self.skip_last_ms.value())
            if self.completed_only.isChecked():
                keep &= d.completed
            st.eye_data = d.subset(keep)
            st.plot_idx = self._subsample(st.eye_data)
        trial_eye = max(self.eyes.values(), key=lambda st: len(st.eye_data.hv)).eye_data
        self.target_trial_counts = {t: len(np.unique(trial_eye.trial_index[self._mask(t, trial_eye)]))
                                    for t in self.targets}
        self._refresh_target_list(select_first=select_first)
        self._refit()
        parts = []
        for eye, st in self.eyes.items():
            parts.append(f"{EYE_LABEL[eye]}: {len(st.eye_data.hv)} samples")
        n_trials = len(np.unique(trial_eye.trial_index))
        self._set_status(f"{n_trials} trials, {len(self.targets)} target positions. " + ", ".join(parts) + ".")

    @staticmethod
    def _mask(t: Target, data: EyeData) -> np.ndarray:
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
    def _enabled_targets(self) -> List[Target]:
        return [t for t in self.targets if t not in self.disabled_targets]

    def _swatch(self, t: Target) -> QIcon:
        """Colour square for the list; same pixmap when selected so selection never hides the colour."""
        r, g, b, _ = self.target_colors[t]
        pix = QPixmap(18, 18)
        pix.fill(QColor(int(r * 255), int(g * 255), int(b * 255)))
        icon = QIcon()
        for mode in (QIcon.Normal, QIcon.Selected, QIcon.Active):
            icon.addPixmap(pix, mode)
        return icon

    def _refresh_target_list(self, select_first=False):
        selected = self._selected_target()
        self.target_list.blockSignals(True)
        self.target_list.clear()
        for t in self.targets:
            marks = "   ".join(f"{EYE_LABEL[eye].split()[0]} {'✓' if t in st.centroids else '–'}"
                               for eye, st in self.eyes.items())
            item = QListWidgetItem(self._swatch(t),
                                   f"({t[0]:g}, {t[1]:g}) deg   {self.target_trial_counts.get(t, 0)} trials   {marks}")
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Unchecked if t in self.disabled_targets else Qt.Checked)
            if t in self.disabled_targets:
                item.setForeground(QColor(150, 150, 150))
            item.setData(Qt.UserRole, t)
            self.target_list.addItem(item)
        if selected in self.targets:
            self.target_list.setCurrentRow(self.targets.index(selected))
        elif select_first and self.targets:
            self.target_list.setCurrentRow(0)
        self.target_list.blockSignals(False)
        self._redraw()

    def _on_target_toggled(self, item: QListWidgetItem):
        t = tuple(item.data(Qt.UserRole))
        if item.checkState() == Qt.Checked:
            self.disabled_targets.discard(t)
        else:
            self.disabled_targets.add(t)
        self._refresh_target_list()
        self._refit()

    def _selected_target(self) -> Optional[Target]:
        item = self.target_list.currentItem()
        return tuple(item.data(Qt.UserRole)) if item else None

    def _on_click(self, event):
        if self.toolbar.mode or event.button not in (1, 3):
            return
        eye = next((e for e, (av, _) in self.ax.items() if event.inaxes is av), None)
        if eye is None:
            return
        t = self._selected_target()
        if t is None or not self.loaded:
            self._set_status("Load eye data and select a target first.")
            return
        st = self.eyes[eye]
        if t in self.disabled_targets:
            self._set_status("That target is unticked (disabled). Tick it in the Targets list to place its centroid.")
            return
        if event.button == 1:
            st.centroids[t] = (event.xdata, event.ydata)
            self._refresh_target_list()
        else:
            st.centroids.pop(t, None)
            self._refresh_target_list()
        self._refit()

    def _clear_selected_centroid(self):
        t = self._selected_target()
        for st in self.eyes.values():
            st.centroids.pop(t, None)
        self._refresh_target_list()
        self._refit()

    def _clear_all_centroids(self):
        for st in self.eyes.values():
            st.centroids = {}
        self._refresh_target_list()
        self._refit()

    # ------------------------------------------------------------------ fit / save
    def _refit(self):
        for st in self.eyes.values():
            placed = [t for t in self._enabled_targets() if t in st.centroids]
            st.new_cal, st.fit_problem = None, ""
            if len(placed) < 3:
                st.fit_problem = f"needs centroids on 3+ targets ({len(placed)} so far)"
            else:
                try:
                    st.new_cal = fit_calibration(placed, [st.centroids[t] for t in placed])
                except (ValueError, np.linalg.LinAlgError) as e:
                    st.fit_problem = str(e)
        self.save_button.setEnabled(any(st.new_cal is not None for st in self.eyes.values()))
        self._update_cal_label()
        self._redraw()

    def _update_cal_label(self):
        blocks = []
        for eye, st in self.eyes.items():
            text = f"{EYE_LABEL[eye]} ({eye})\n"
            if st.current_cal is not None:
                text += f" current:\n{_indent(st.current_cal)}\n"
            if st.new_cal is not None:
                text += f" new:\n{_indent(st.new_cal)}\n"
                placed = [t for t in self._enabled_targets() if t in st.centroids]
                if len(placed) > 3:
                    resid = st.new_cal.volt_to_deg(np.array([st.centroids[t] for t in placed])) - np.array(placed)
                    text += f" centroid error: mean {np.mean(np.hypot(*resid.T)):.2f} deg\n"
            elif self.loaded:
                text += f" new: {st.fit_problem}\n"
            blocks.append(text)
        self.cal_label.setText("\n".join(blocks))

    def _save(self):
        fitted = {eye: st.new_cal for eye, st in self.eyes.items() if st.new_cal is not None}
        if not fitted:
            return
        missing = [eye for eye in EYE_IDS if eye not in fitted]
        text = f"Write the new calibration to {self.db.database}?\n\n"
        text += "\n\n".join(f"{EYE_LABEL[eye]} ({eye}):\n{cal}" for eye, cal in fitted.items())
        if missing:
            text += "\n\n" + ", ".join(EYE_LABEL[e] for e in missing) + " has no new calibration and is left as it is."
        if QMessageBox.question(self, "Save calibration", text) != QMessageBox.Yes:
            return
        for eye, cal in fitted.items():
            self.db.write_calibration(eye, cal)
            self.eyes[eye].current_cal = self.db.read_calibration(eye)
        self._update_cal_label()
        self._redraw()
        self._set_status(f"Saved calibration for {', '.join(EYE_LABEL[e] for e in fitted)} to {self.db.database}.")

    # ------------------------------------------------------------------ plotting
    def _redraw(self):
        for eye, (av, ad) in self.ax.items():
            self._draw_eye(eye, av, ad)
        self.canvas.draw_idle()

    def _draw_eye(self, eye, av, ad):
        st = self.eyes[eye]
        name = EYE_LABEL[eye]
        av.clear()
        ad.clear()
        av.set_title(f"{name} (volts)", fontsize=13)
        av.set_xlabel("H (V)", fontsize=12)
        av.set_ylabel("V (V)", fontsize=12)
        ad.set_xlabel("X (deg)", fontsize=12)
        ad.set_ylabel("Y (deg)", fontsize=12)
        for ax in (av, ad):
            ax.tick_params(labelsize=10)

        if not self.loaded or not self.targets:
            ad.set_title(f"{name} (deg)", fontsize=13)
            return

        cal = st.new_cal or (st.current_cal if self.show_current.isChecked() else None)
        ad.set_title(f"{name} (deg, new cal)" if st.new_cal else
                     (f"{name} (deg, current cal)" if cal else f"{name} (deg)"), fontsize=13)

        selected = self._selected_target()
        grey_others = self.highlight_selected.isChecked() and selected is not None
        shade = self.shade_by_time.isChecked()
        enabled = self._enabled_targets()
        # selected target drawn last so it is on top
        for t in sorted(enabled, key=lambda t: t == selected):
            color = self.target_colors[t]
            idx = st.plot_idx[t]
            if shade:
                frac = self._time_fraction(st.eye_data, idx)
                order = np.argsort(frac)  # later samples drawn on top
                idx = idx[order]
                colors = self._shaded_colors(color, frac[order])
            else:
                colors = np.tile(to_rgba(color, 0.35), (len(idx), 1))
            hv = st.eye_data.hv[idx]
            if grey_others and t != selected:
                av.scatter(hv[:, 0], hv[:, 1], s=3, color="0.75", alpha=0.25, linewidths=0, rasterized=True)
            else:
                av.scatter(hv[:, 0], hv[:, 1], s=4, c=colors, linewidths=0, rasterized=True)
            if cal is not None and len(hv):
                deg = cal.volt_to_deg(hv)
                ad.scatter(deg[:, 0], deg[:, 1], s=3, c=colors, linewidths=0, rasterized=True)
            ad.scatter([t[0]], [t[1]], marker="s", s=140, color=color, edgecolors="black", linewidths=1.5,
                       zorder=5)

        # voltage axes follow the data (not the current-calibration squares, which can be far off)
        shown = np.concatenate([np.flatnonzero(self._mask(t, st.eye_data)) for t in enabled]) if enabled else []
        if len(shown):
            hv_shown = st.eye_data.hv[shown]
            lo = np.percentile(hv_shown, 0.5, axis=0)
            hi = np.percentile(hv_shown, 99.5, axis=0)
            pad = 0.1 * np.maximum(hi - lo, 1e-3)
            av.set_xlim(lo[0] - pad[0], hi[0] + pad[0])
            av.set_ylim(lo[1] - pad[1], hi[1] + pad[1])

        if self.show_current.isChecked() and st.current_cal is not None:
            pred = st.current_cal.deg_to_volt(np.array(enabled).reshape(-1, 2))
            for t, (h, v) in zip(enabled, pred):
                av.scatter([h], [v], marker="s", s=120, facecolors="none", edgecolors=[self.target_colors[t]],
                           linewidths=2, zorder=4)
        for t, (h, v) in st.centroids.items():
            if t in self.disabled_targets:
                continue
            av.scatter([h], [v], marker="o", s=160, color=self.target_colors[t], edgecolors="black",
                       linewidths=2, zorder=6)
        ad.set_aspect("equal", adjustable="datalim")

    def _time_fraction(self, data: EyeData, idx: np.ndarray) -> np.ndarray:
        """0 = start, 1 = end of each sample's image-up window (after Skip first / Skip last)."""
        a = data.ms_after_on[idx] - self.skip_first_ms.value()
        b = data.ms_before_off[idx] - self.skip_last_ms.value()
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


def _indent(cal: Calibration) -> str:
    return "\n".join("  " + line for line in str(cal).splitlines())


if __name__ == "__main__":
    main()
