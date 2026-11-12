"""
Interactive viewer for the estim-effect-vs-current-spread figures.

Pick the X-axis (current_per_second / corr half-distance / their ratio), the Y-axis
(signed effect / P(effect>0) / effect z-score / |effect|), the method (Gaussian-
kernel smoothing or single-predictor regression) and, for smoothed curves, the
permutation test (two-sided / one-sided "above" / off) and kernel bandwidth. Also:
  - Min trials: keep only specs with at least this many estim-ON AND estim-OFF
    trials (one threshold for both).
  - X range: fixed axis limits (or auto); specs outside are drawn at the edge.
    "Fit only inside x-range" drops them from the fit / curve as well.
  - log x: analyse X on a log10 scale (fit, smoothing and tests all in log
    units; ticks labelled in the original units; specs with X <= 0 dropped).
The figure redraws in place; the toolbar zooms, pans and saves. RIGHT-CLICK a
panel to copy just that panel (or the whole figure) to the clipboard as an image.

The data table is built ONCE at start-up (same COMPARISON_* config and cache as
plot_current_spread_vs_tuning.main_effect_vs_spread); every drawn figure is cached
too, so flipping back to a view is instant. Smoothed curves with the permutation
test are the slow ones (bootstrap + thousands of shuffles) — lower "Permutations"
while exploring.

Run this file, or call main_viewer().
"""

import io
import re
import sys
import time
import traceback
from pathlib import Path

import matplotlib.pyplot as plt
from matplotlib.backends.backend_qt5agg import FigureCanvasQTAgg as FigureCanvas
from matplotlib.backends.backend_qt5agg import NavigationToolbar2QT as NavigationToolbar
import pandas as pd
from PyQt5.QtCore import Qt
from PyQt5.QtGui import QCursor, QImage
from PyQt5.QtWidgets import (QApplication, QCheckBox, QComboBox, QDoubleSpinBox,
                             QFormLayout, QHBoxLayout, QLabel, QMainWindow, QMenu,
                             QSpinBox, QVBoxLayout, QWidget)

sys.path.insert(0, str(Path(__file__).parents[3]))

from src.analysis.nafc.group_analysis import plot_current_spread_vs_tuning as cs

# Resolution of images copied to the clipboard.
CLIPBOARD_DPI = 200

# Combo-box entries: (label shown, key). Y keys map to an EFFECT_PLOTS key per
# method; a missing method means that Y isn't available for it.
X_CHOICES = (('current_per_second', 'current'),
             ('corr half-distance', 'half_distance'),
             ('current ÷ half-distance ratio', 'ratio'))
Y_CHOICES = (('signed effect (ON − OFF %)',
              {'smooth': 'smooth_effect', 'regress': 'reg_effect',
               'quad': 'reg_effect_quad', 'gauss': 'reg_effect_gauss'}),
             ('P(effect > 0)',
              {'smooth': 'smooth_rate', 'regress': 'reg_rate', 'quad': 'reg_rate_quad'}),
             ('effect z-score',
              {'smooth': 'smooth_z', 'regress': 'reg_z', 'quad': 'reg_z_quad',
               'gauss': 'reg_z_gauss'}),
             ('|effect| (magnitude)', {'smooth': 'smooth_mag'}))
METHOD_CHOICES = (('smoothed (Gaussian kernel)', 'smooth'),
                  ('regression: linear / logistic', 'regress'),
                  ('regression: quadratic (peak / trough)', 'quad'),
                  ('regression: Gaussian peak', 'gauss'))
# (label, perm_test, alternative)
TEST_CHOICES = (('two-sided', True, 'two-sided'),
                ('one-sided: above null', True, 'greater'),
                ('off', False, None))


def _wrap_title(title, width=62):
    """Re-flow each long panel-title line at its double-space field breaks so the
    stats text of neighbouring panels doesn't collide in the window."""
    out = []
    for line in title.split("\n"):
        if len(line) <= width:
            out.append(line)
            continue
        fields = [f.strip() for f in re.split(r"\s{2,}", line) if f.strip()]
        cur = ""
        for f in fields:
            if cur and len(cur) + 3 + len(f) > width:
                out.append(cur)
                cur = f
            else:
                cur = f"{cur}   {f}" if cur else f
        if cur:
            out.append(cur)
    return "\n".join(out)


class EffectVsSpreadViewer(QMainWindow):
    def __init__(self, points, trial_types, null_config,
                 min_trials=cs.COMPARISON_MIN_ON_TRIALS, cluster_size_metric=None):
        """points / trial_types from cs.prepare_effect_points (build it with a low
        min_on_trials so the Min-trials control can go below the default);
        null_config = the table kwargs build_onoff_null_draws needs (start/exclude
        sessions, effect metric, required conditions); min_trials = the starting
        ON-and-OFF trial threshold; cluster_size_metric = the cluster_size_metrics name
        the points were built with (None = the shared config's), for axis labels."""
        super().__init__()
        self.cluster_size_metric = cluster_size_metric
        self.points = points
        self.trial_types = trial_types
        self.null_config = null_config
        self._fig_cache = {}
        self._z_null_cache = {}
        self.setWindowTitle("Estim effect vs current spread")

        size_short = cs._size_metric(cluster_size_metric).short
        self.x_box = self._combo([c[0].replace('corr half-distance', size_short)
                                  .replace('half-distance', size_short)
                                  for c in X_CHOICES])
        self.y_box = self._combo([c[0] for c in Y_CHOICES])
        self.method_box = self._combo([c[0] for c in METHOD_CHOICES])
        self.test_box = self._combo([c[0] for c in TEST_CHOICES])
        self.bw_box = QDoubleSpinBox()
        self.bw_box.setRange(0.02, 1.0)
        self.bw_box.setSingleStep(0.02)
        self.bw_box.setValue(cs.DEFAULT_RATIO_BW_FRAC)
        self.bw_box.setToolTip("Kernel bandwidth as a fraction of the X spread "
                               "(bigger = smoother)")
        self.perm_box = QSpinBox()
        self.perm_box.setRange(100, 50000)
        self.perm_box.setSingleStep(1000)
        self.perm_box.setValue(cs.RATIO_RATE_N_PERM)
        self.perm_box.setToolTip("Shuffles for the permutation test (fewer = faster)")
        self.polarity_box = QCheckBox("rows = polarity")
        self.polarity_box.setChecked(True)

        self.trials_box = QSpinBox()
        self.trials_box.setRange(0, 100000)
        self.trials_box.setValue(int(min_trials or 0))
        self.trials_box.setToolTip("Keep specs with at least this many estim-ON AND "
                                   "estim-OFF trials")
        self.xauto_box = QCheckBox("auto")
        self.xmin_box, self.xmax_box = QDoubleSpinBox(), QDoubleSpinBox()
        for w in (self.xmin_box, self.xmax_box):
            w.setRange(-1e7, 1e7)
            w.setDecimals(2)
        self.xlog_box = QCheckBox("log x")
        self.xlog_box.setToolTip("Analyse X on a log10 scale: the fit, smoothing "
                                 "bandwidth and tests all work in log units. X range "
                                 "stays in the original units; specs with X <= 0 "
                                 "are dropped.")
        self.xrestrict_box = QCheckBox("fit only inside x-range")
        self.xrestrict_box.setToolTip("Drop specs outside the x-range from the fit / "
                                      "smoothed curve too (otherwise they are fitted "
                                      "and drawn as arrows at the edge)")
        for w in (self.bw_box, self.perm_box, self.trials_box, self.xmin_box,
                  self.xmax_box):
            w.setKeyboardTracking(False)  # redraw on Enter/arrows, not every keystroke

        controls = QFormLayout()
        controls.addRow("X-axis", self.x_box)
        controls.addRow("Y-axis", self.y_box)
        controls.addRow("Method", self.method_box)
        controls.addRow("Test", self.test_box)
        controls.addRow("Bandwidth", self.bw_box)
        controls.addRow("Permutations", self.perm_box)
        controls.addRow("", self.polarity_box)
        controls.addRow("Min trials (ON && OFF)", self.trials_box)  # && = literal &
        xrange_row = QHBoxLayout()
        xrange_row.addWidget(self.xmin_box)
        xrange_row.addWidget(QLabel("to"))
        xrange_row.addWidget(self.xmax_box)
        xrange_row.addWidget(self.xauto_box)
        controls.addRow("X range", xrange_row)
        xopts_row = QHBoxLayout()
        xopts_row.addWidget(self.xlog_box)
        xopts_row.addWidget(self.xrestrict_box)
        controls.addRow("", xopts_row)
        self.status = QLabel()
        self.status.setWordWrap(True)
        # the figure's long legend-style title lives here instead of above the plot
        self.legend = QLabel()
        self.legend.setWordWrap(True)
        self.legend.setStyleSheet("color: #444;")
        side = QVBoxLayout()
        side.addLayout(controls)
        side.addWidget(self.status)
        side.addSpacing(12)
        side.addWidget(self.legend)
        side.addStretch(1)
        side_widget = QWidget()
        side_widget.setLayout(side)
        side_widget.setFixedWidth(460)

        self.plot_area = QVBoxLayout()
        self.canvas = None
        self.toolbar = None
        plot_widget = QWidget()
        plot_widget.setLayout(self.plot_area)

        root = QHBoxLayout()
        root.addWidget(side_widget)
        root.addWidget(plot_widget, 1)
        central = QWidget()
        central.setLayout(root)
        self.setCentralWidget(central)

        self.x_box.currentIndexChanged.connect(self._reset_xrange)
        self.xlog_box.stateChanged.connect(self._reset_xrange)
        for box in (self.x_box, self.y_box, self.method_box, self.test_box):
            box.currentIndexChanged.connect(self.redraw)
        for box in (self.bw_box, self.perm_box, self.trials_box, self.xmin_box,
                    self.xmax_box):
            box.valueChanged.connect(self.redraw)
        for box in (self.polarity_box, self.xauto_box, self.xrestrict_box,
                    self.xlog_box):
            box.stateChanged.connect(self.redraw)
        self.xauto_box.stateChanged.connect(self._sync_xrange_enabled)
        self._reset_xrange()
        self.redraw()

    @staticmethod
    def _combo(labels):
        box = QComboBox()
        box.addItems(labels)
        box.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        return box

    # -- selection ----------------------------------------------------------
    def _selection(self):
        x_key = X_CHOICES[self.x_box.currentIndex()][1]
        method = METHOD_CHOICES[self.method_box.currentIndex()][1]
        plot_key = Y_CHOICES[self.y_box.currentIndex()][1].get(method)
        _, perm_test, alternative = TEST_CHOICES[self.test_box.currentIndex()]
        return x_key, method, plot_key, perm_test, alternative

    def _sync_enabled(self, method):
        """Grey out Y options the method can't draw, and the smoothing-only
        controls under regression."""
        model = self.y_box.model()
        for i, (_, per_method) in enumerate(Y_CHOICES):
            item = model.item(i)
            flags = item.flags()
            item.setFlags(flags | Qt.ItemIsEnabled if method in per_method
                          else flags & ~Qt.ItemIsEnabled)
        smooth = method == 'smooth'
        for w in (self.test_box, self.bw_box, self.perm_box):
            w.setEnabled(smooth)

    # -- x-range / trial filter -------------------------------------------------
    def _x_col(self):
        return cs.effect_x_axis(X_CHOICES[self.x_box.currentIndex()][1],
                                self.cluster_size_metric)['col']

    def _reset_xrange(self, *_):
        """On an X-axis (or log) switch, load that axis's default limits: its
        fixed xlim (e.g. RATIO_XLIM) if it has one — unless log x is on and it
        starts at <= 0 — else 'auto' with the boxes pre-filled from the data's
        range as a starting point for editing."""
        x_key = X_CHOICES[self.x_box.currentIndex()][1]
        default = cs.effect_x_axis(x_key, self.cluster_size_metric)['xlim']
        x = pd.to_numeric(self.points[self._x_col()], errors='coerce')
        if self.xlog_box.isChecked():
            x = x[x > 0]
            if default and default[0] <= 0:
                default = None
            data_lims = ((float(x.quantile(0.01)), float(x.quantile(0.99)))
                         if len(x) else None)
        else:
            data_lims = cs._robust_limits(x)
        lims = default or data_lims or (0.0, 1.0)
        for w in (self.xmin_box, self.xmax_box, self.xauto_box):
            w.blockSignals(True)  # one redraw for the whole reset, not three
        self.xmin_box.setValue(lims[0])
        self.xmax_box.setValue(lims[1])
        self.xauto_box.setChecked(default is None)
        for w in (self.xmin_box, self.xmax_box, self.xauto_box):
            w.blockSignals(False)
        self._sync_xrange_enabled()

    def _sync_xrange_enabled(self, *_):
        manual = not self.xauto_box.isChecked()
        for w in (self.xmin_box, self.xmax_box, self.xrestrict_box):
            w.setEnabled(manual)

    def _xlim(self):
        """(lo, hi) from the boxes, None for auto, or 'bad' if lo >= hi."""
        if self.xauto_box.isChecked():
            return None
        lo, hi = round(self.xmin_box.value(), 6), round(self.xmax_box.value(), 6)
        return (lo, hi) if lo < hi else 'bad'

    def _filtered_points(self, min_trials, xlim, restrict):
        """Specs with >= min_trials estim-ON AND estim-OFF trials, and (when
        restrict) an x inside xlim."""
        pts = self.points
        n_on = pd.to_numeric(pts['n_on'], errors='coerce')
        n_off = pd.to_numeric(pts['n_off'], errors='coerce')
        keep = (n_on >= min_trials) & (n_off >= min_trials)
        if restrict and xlim:
            x = pd.to_numeric(pts[self._x_col()], errors='coerce')
            keep &= (x >= xlim[0]) & (x <= xlim[1])
        return pts[keep.to_numpy(dtype=bool)]

    # -- nulls ---------------------------------------------------------------
    def _nulls(self, plot_key, perm_test, n_perm):
        """(raw-effect null, z null) this smoothed plot's ON/OFF test needs."""
        family, mode, _ = cs.EFFECT_PLOTS[plot_key]
        if (family != 'smooth' or not perm_test
                or cs.RATIO_RATE_NULL_MODE != 'onoff'):
            return None, None
        if mode == 'z':
            if n_perm not in self._z_null_cache:
                self._z_null_cache[n_perm] = cs.build_onoff_null_z_draws(
                    self.points, n_draws=n_perm)
            return None, self._z_null_cache[n_perm]
        if mode in ('signed_split', 'abs'):  # these modes run no test
            return None, None
        # cached across calls by _cached_table
        return cs.build_onoff_null_draws(self.trial_types, n_draws=n_perm,
                                         **self.null_config), None

    # -- drawing -------------------------------------------------------------
    def redraw(self, *_):
        x_key, method, plot_key, perm_test, alternative = self._selection()
        self._sync_enabled(method)
        if plot_key is None:
            self._clear_figure()
            self.legend.setText("")
            self.status.setText("That Y-axis isn't available for this method — "
                                "pick another.")
            return
        smooth = method == 'smooth'
        bw = round(self.bw_box.value(), 4)
        n_perm = self.perm_box.value()
        by_polarity = self.polarity_box.isChecked()
        min_trials = self.trials_box.value()
        xlim = self._xlim()
        if xlim == 'bad':
            self.status.setText("X range: the minimum must be below the maximum.")
            return
        log_x = self.xlog_box.isChecked()
        if log_x and xlim is not None and xlim[0] <= 0:
            self.status.setText("log x: the X-range minimum must be above 0 "
                                "(or tick 'auto').")
            return
        restrict = self.xrestrict_box.isChecked() and xlim is not None
        shared = (x_key, plot_key, by_polarity, min_trials, xlim, restrict, log_x)
        # regression figures don't depend on the smoothing-only settings
        key = (shared + (perm_test, alternative, bw, n_perm)) if smooth else shared

        fig = self._fig_cache.get(key)
        if fig is None:
            self.status.setText("Computing…" + (" (smoothed curves with the "
                                "permutation test can take a while)"
                                if smooth and perm_test else ""))
            QApplication.setOverrideCursor(Qt.WaitCursor)
            QApplication.processEvents()
            t0 = time.time()
            try:
                pts = self._filtered_points(min_trials, xlim, restrict)
                if len(pts) == 0:
                    QApplication.restoreOverrideCursor()
                    self._clear_figure()
                    self.legend.setText("")
                    self.status.setText("No specs pass the trial threshold / x-range.")
                    return
                # nulls are keyed per spec, so the full-table draws serve any subset
                onoff_null, onoff_null_z = self._nulls(plot_key, perm_test, n_perm)
                fig = cs.draw_effect_vs_spread(
                    pts, x_key, plot_key, trial_types=self.trial_types,
                    onoff_null=onoff_null, onoff_null_z=onoff_null_z,
                    by_polarity=by_polarity, bw_frac=bw, perm_test=perm_test,
                    n_perm=n_perm, alternative=alternative, xlim=xlim, log_x=log_x,
                    cluster_size_metric=self.cluster_size_metric)
            except Exception as exc:  # keep the viewer alive; show what failed
                QApplication.restoreOverrideCursor()
                traceback.print_exc()
                self.status.setText(f"Failed: {type(exc).__name__}: {exc}")
                return
            QApplication.restoreOverrideCursor()
            if fig is None:
                self.status.setText("Nothing to plot for this selection.")
                return
            plt.close(fig)  # the viewer owns it now, not pyplot
            self._fit_to_window(fig)
            fig._viewer_n = len(pts)
            x_all = pd.to_numeric(pts[self._x_col()], errors='coerce')
            fig._viewer_dropped = int((x_all <= 0).sum()) if log_x else 0
            self._fig_cache[key] = fig
            self.status.setText(f"Drew {self._describe(plot_key, x_key, smooth, perm_test, alternative)}"
                                f" in {time.time() - t0:.1f}s.")
        else:
            self.status.setText(f"{self._describe(plot_key, x_key, smooth, perm_test, alternative)}"
                                " (cached).")
        dropped = (f" ({fig._viewer_dropped} with X <= 0 left out of the log plot)"
                   if fig._viewer_dropped else "")
        self.status.setText(self.status.text() + f"\n{fig._viewer_n} of "
                            f"{len(self.points)} specs pass the filters{dropped}.")
        self.legend.setText(fig._viewer_legend)
        self._show_figure(fig)

    def _describe(self, plot_key, x_key, smooth, perm_test, alternative):
        test = ((f", {alternative} test" if perm_test else ", no test") if smooth else "")
        log = "log " if self.xlog_box.isChecked() else ""
        return f"{plot_key} vs {log}{x_key}{test}"

    @staticmethod
    def _fit_to_window(fig):
        """The batch figures are sized for a large PNG; in the window, move the
        long legend-style suptitle to the side panel (stored on the figure) and
        shrink the per-panel titles so neighbouring stats lines don't collide."""
        sup = fig._suptitle
        fig._viewer_legend = sup.get_text() if sup is not None else ""
        if sup is not None:
            sup.set_text("")
        for ax in fig.axes:
            ax.set_title(_wrap_title(ax.get_title()))
            ax.title.set_fontsize(7.5)
            ax.xaxis.label.set_fontsize(8)
            ax.yaxis.label.set_fontsize(8)
            ax.tick_params(labelsize=7.5)

    def _clear_figure(self):
        for w in (self.toolbar, self.canvas):
            if w is not None:
                self.plot_area.removeWidget(w)
                w.setParent(None)
        self.canvas = self.toolbar = None

    def _show_figure(self, fig):
        self._clear_figure()
        self.canvas = FigureCanvas(fig)
        self.toolbar = NavigationToolbar(self.canvas, self)
        self.plot_area.addWidget(self.toolbar)
        self.plot_area.addWidget(self.canvas, 1)
        self.canvas.mpl_connect('button_press_event', self._on_click)
        self.canvas.draw_idle()

    # -- copy to clipboard -----------------------------------------------------
    def _on_click(self, event):
        """Right-click (outside the toolbar's pan/zoom modes) -> copy menu."""
        if event.button != 3 or getattr(self.toolbar.mode, 'value', self.toolbar.mode):
            return
        ax = event.inaxes
        panel = ax if ax is not None and ax.get_label() != '<colorbar>' else None
        menu = QMenu(self)
        copy_panel = menu.addAction("Copy this panel")
        copy_panel.setEnabled(panel is not None)
        copy_all = menu.addAction("Copy whole figure")
        chosen = menu.exec_(QCursor.pos())
        if chosen is copy_panel and panel is not None:
            self.copy_panel(panel)
        elif chosen is copy_all:
            self.copy_figure()

    @staticmethod
    def _to_clipboard(png_bytes):
        QApplication.clipboard().setImage(QImage.fromData(png_bytes, 'PNG'))

    def copy_figure(self):
        fig = self.canvas.figure
        buf = io.BytesIO()
        fig.savefig(buf, format='png', dpi=CLIPBOARD_DPI, bbox_inches='tight')
        self._to_clipboard(buf.getvalue())
        self.status.setText(self.status.text().split("\nCopied")[0]
                            + "\nCopied the whole figure to the clipboard.")

    def copy_panel(self, ax):
        """Copy one panel — its titles, ticks, axis labels and any edge arrows —
        as a PNG. In the grid only the top row names the trial type and only the
        left column / bottom row carry axis labels, so the copy borrows those
        temporarily for any other panel, making it self-explanatory on its own."""
        fig = ax.figure
        panels = [a for a in fig.axes if a.get_label() != '<colorbar>']
        xlab = next((a.get_xlabel() for a in panels if a.get_xlabel()), '')
        ylab = next((a.get_ylabel() for a in panels if a.get_ylabel()), '')
        # the top panel of this column carries the column (trial type) label
        x0 = ax.get_position().x0
        column = [a for a in panels if abs(a.get_position().x0 - x0) < 1e-3]
        top = max(column, key=lambda a: a.get_position().y0)
        old = (ax.get_xlabel(), ax.get_ylabel(), ax.get_title())
        if top is not ax:
            ax.set_title(top.get_title().split("\n")[0] + "\n" + old[2],
                         fontsize=ax.title.get_fontsize())
        ax.set_xlabel(old[0] or xlab, fontsize=8)
        ax.set_ylabel(old[1] or ylab, fontsize=8)
        # freeze the layout: constrained_layout would otherwise re-run while saving,
        # see only this panel, and move it out from under the crop box
        self.canvas.draw()
        engine = fig.get_layout_engine()
        fig.set_layout_engine('none')
        # hide every other panel (and the colourbar / suptitle) so neighbours that
        # overlap the crop box don't bleed into the copy
        others = [a for a in fig.axes if a is not ax and a.get_visible()]
        sup = fig._suptitle if fig._suptitle is not None and fig._suptitle.get_visible() else None
        for a in others:
            a.set_visible(False)
        if sup is not None:
            sup.set_visible(False)
        try:
            # with everything else hidden, a 'tight' save crops to exactly this
            # panel, measured at the copy's own dpi (text widths differ by dpi)
            buf = io.BytesIO()
            fig.savefig(buf, format='png', dpi=CLIPBOARD_DPI, bbox_inches='tight',
                        pad_inches=0.08)
            title = " / ".join(t for t in ax.get_title().split("\n")[:2] if t)
        finally:
            fig.set_layout_engine(engine)
            for a in others:
                a.set_visible(True)
            if sup is not None:
                sup.set_visible(True)
            ax.set_xlabel(old[0])
            ax.set_ylabel(old[1])
            ax.set_title(old[2], fontsize=ax.title.get_fontsize())
            self.canvas.draw_idle()
        self._to_clipboard(buf.getvalue())
        self.status.setText(self.status.text().split("\nCopied")[0]
                            + f"\nCopied panel '{title}' to the clipboard.")
        return buf.getvalue()


def main_viewer():
    """Build the effect points once with the shared COMPARISON_* config, then open
    the viewer."""
    # How cluster size is measured (cluster_size_metrics.CLUSTER_SIZE_METRICS):
    # 'half_distance' (corr half-distance) or 'rho_extent' (fixed-ρ contiguous extent).
    # None = the shared COMPARISON_CLUSTER_SIZE_METRIC.
    cluster_size_metric = None

    config = cs._comparison_config_kwargs()
    config.pop('save_dir')
    config.pop('by_polarity')  # a viewer control
    # load every spec; the viewer's Min-trials control applies the threshold
    # (to ON and OFF trials alike), starting at the configured value
    min_trials = config.pop('min_on_trials')
    config['min_on_trials'] = 0
    print("Loading data (first run reads the DB and computes cluster sizes)…")
    trial_types, _, points = cs.prepare_effect_points(
        **config, cluster_size_metric=cluster_size_metric)
    if len(points) == 0:
        print("Nothing to plot.")
        return
    null_config = {k: config[k] for k in ('start_session_id', 'exclude_session_ids',
                                          'effect_metric', 'base_required_conditions')}
    app = QApplication.instance() or QApplication(sys.argv)
    viewer = EffectVsSpreadViewer(points, trial_types, null_config,
                                  min_trials=min_trials,
                                  cluster_size_metric=cluster_size_metric)
    viewer.resize(1700, 1000)
    viewer.show()
    app.exec_()


if __name__ == '__main__':
    main_viewer()
