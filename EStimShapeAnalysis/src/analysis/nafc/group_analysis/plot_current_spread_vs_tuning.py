"""
Tuning-curve-style plot: current spread vs the geometry of tuning.

The isolation leaderboard/heatmaps in ``analyze_estim_isolation_effect`` answer
"which tuning-geometry metric best predicts the estim effect?" — but they bury
the more basic question the whole project rests on: **as you drive more current,
does the stimulated tissue's tuning stay locally similar, or does the tuning
neighbourhood you're perturbing get larger?**

This module makes that relationship explicit, one point per estim spec
(condition) — each spec delivers its OWN current, so we do NOT average specs
within an experiment (that would collapse the very current variation the X-axis
shows). Set aggregate_by='experiment' if you deliberately want per-experiment
means instead.

    X = a current metric per spec, set by X_METRIC (default 'total_current_uA' =
        a1 × num_channels; or 'current_per_second' = a1 × num_channels ×
        pulse_rate_hz; or 'n_active_channels')
    Y = tuning similarity of each estim channel to its physical neighbours on the
        probe (Spearman rho of ga_mean_response, the ``channel_corr`` metric),
        averaged over the spec's estim channels.

Three tuning families x three probe scales, laid out as a grid so you can read
how the picture changes from a local patch to the whole probe:

    rows  (tuning family):
      - mean corr        mean rho to the N nearest neighbours (how similar, on
                         average, is the surrounding tissue)
      - max corr         the single most-similar of the N nearest (is there ANY
                         highly-similar neighbour nearby)
      - area high corr   fraction of the N nearest with rho > threshold (how much
                         of the neighbourhood is highly similar — the "area of
                         probe with high correlation")
    cols  (probe scale, = n_neighbors):
      - local       n=4    a tight patch around the estim site
      - half-probe  n=16
      - whole-probe n=32   effectively the whole probe (<=32 channels)

Each panel is one point per spec (filtered to a trial type), coloured by the
estim effect on behaviour (ON − OFF %): red = positive, blue = negative, on a
symmetric scale shared across panels. So a panel reads as "where in
current-spread × tuning space do the effects land, and which way do they point"
— no line is fit.

The tuning metric is trial-type-independent (it comes from GA responses, not
behaviour); filtering by trial type only selects WHICH specs (those actually
delivered in that trial type) enter the plot, so you compare like with like
against the effect analyses.

All plots also split by polarity (anodic = PositiveFirst / cathodic =
NegativeFirst) by default (by_polarity=True): the tuning grid emits a separate
figure per (trial_type, polarity), and the half-distance plot puts polarity on
its rows and trial types on its columns. Set by_polarity=False to pool.

Run this file (uses the shared COMPARISON_* config in
analyze_estim_isolation_effect). Needs the GA response vectors that
compute_estim_neighbor_scores reads — but computes the correlations directly, so
it does NOT depend on EStimNeighborScores having been populated.
"""

import functools
import inspect
import math
import os
import sys
from pathlib import Path

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).parents[3]))

from src.analysis.nafc.group_analysis import analyze_estim_isolation_effect as iso
from src.analysis.nafc.group_analysis.analyze_estim_isolation_effect import (
    _discover_trial_types,
    _effect_and_current_table,
    _fetch_estim_power_and_polarity,
    _rc_for_trial_type,
    _slug,
    COMPARISON_METRIC,
    COMPARISON_REQUIRED_CONDITIONS,
    COMPARISON_START_SESSION_ID,
    COMPARISON_EXCLUDE_SESSION_IDS,
    COMPARISON_MIN_ON_TRIALS,
    COMPARISON_TRIAL_TYPES,
    COMPARISON_SAVE_DIR,
)
from src.analysis.nafc.group_analysis.compute_estim_neighbor_scores import (
    channel_to_str,
    precompute_neighbor_order,
    prepare_session_metrics,
    _physical_neighbors,
)
from src.analysis.nafc.group_analysis import cluster_size_metrics as csm
from src.cluster.cluster_isolation_score import fetch_active_estim_channels_by_spec
from clat.util.connection import Connection

# The stored channel-correlation metric (Spearman rho of ga_mean_response vectors)
# whose per-pair values we re-aggregate three ways.
CORR_METRIC_NAME = 'channel_corr'

# Row-split categories. Polarity (anodic = PositiveFirst leading anodic phase /
# cathodic = NegativeFirst) and waveform 'shape' (Biphasic vs
# BiphasicWithInterphaseDelay). Orders fix the panel order; SHORT maps give the
# panel labels.
POLARITY_ORDER = ('PositiveFirst', 'NegativeFirst')
POLARITY_SHORT = {'PositiveFirst': 'anodic', 'NegativeFirst': 'cathodic'}
WAVEFORM_ORDER = ('Biphasic', 'BiphasicWithInterphaseDelay')
WAVEFORM_SHORT = {'Biphasic': 'biphasic',
                  'BiphasicWithInterphaseDelay': 'biphasic+delay',
                  'Triphasic': 'triphasic'}
# Categorical row-split columns: column -> (value order, short-label map).
ROW_SPLIT_ORDERS = {'polarity': POLARITY_ORDER, 'waveform': WAVEFORM_ORDER}
ROW_SPLIT_SHORT = {'polarity': POLARITY_SHORT, 'waveform': WAVEFORM_SHORT}


def _pol_short(polarity):
    return POLARITY_SHORT.get(polarity, str(polarity))


def _value_short(col, value):
    return ROW_SPLIT_SHORT.get(col, {}).get(value, str(value))


def _present_polarities(df):
    """Polarity values present in df, anodic then cathodic, then any others; None
    excluded."""
    return _present_values(df, 'polarity')


def _present_values(df, col):
    """Distinct values of `col` present in df, in the column's defined order first,
    then any others; None excluded."""
    order = ROW_SPLIT_ORDERS.get(col, ())
    present = [v for v in order if (df[col] == v).any()]
    others = [v for v in df[col].dropna().unique().tolist() if v not in order]
    return present + others


def _row_groups(points, row_cols):
    """Ordered list of {col: value} dicts, one per present combination of the
    row-split columns (e.g. polarity × waveform). Empty [] of cols -> [{}]."""
    row_cols = [c for c in row_cols if c in points.columns and points[c].notna().any()]
    if not row_cols:
        return [{}], row_cols
    groups = [{}]
    for col in row_cols:
        vals = _present_values(points, col)
        groups = [dict(g, **{col: v}) for g in groups for v in vals]
    # keep only combinations that actually have rows
    groups = [g for g in groups
              if len(_filter_rows(points, g)) > 0]
    return (groups or [{}]), row_cols


def _filter_rows(points, group):
    sub = points
    for col, val in group.items():
        sub = sub[sub[col] == val]
    return sub


def _row_label(group, row_cols):
    """' · '-joined short labels for a row combination, e.g. 'ANODIC · BIPHASIC'."""
    return " · ".join(_value_short(c, group[c]).upper() for c in row_cols if c in group)


def _fetch_estim_shape(session_ids):
    """{(session_id, estim_spec_id): shape} from EStimParameters (active channels).
    shape is the waveform ENUM: Biphasic / BiphasicWithInterphaseDelay / Triphasic."""
    conn = Connection("allen_data_repository")
    base = ("SELECT session_id, estim_spec_id, MIN(shape) AS shape "
            "FROM EStimParameters WHERE a1 > 0")
    if session_ids:
        placeholders = ', '.join(['%s'] * len(session_ids))
        conn.execute(f"{base} AND session_id IN ({placeholders}) "
                     "GROUP BY session_id, estim_spec_id", tuple(session_ids))
    else:
        conn.execute(f"{base} GROUP BY session_id, estim_spec_id")
    return {(s, int(spec)): shape for s, spec, shape in conn.fetch_all()}


def _attach_estim_metrics(df):
    """Add per-spec 'polarity', 'total_current_uA' (= Σ a1 over active channels =
    a1 × num_channels), and 'waveform' (shape) columns from EStimParameters, in
    place; returns df."""
    session_ids = sorted(df['session_id'].unique().tolist())
    power = _fetch_estim_power_and_polarity(session_ids)
    df['polarity'] = [
        (power.get((s, int(spec)), {}) or {}).get('polarity')
        for s, spec in zip(df['session_id'], df['estim_spec_id'])]
    df['total_current_uA'] = [
        (power.get((s, int(spec)), {}) or {}).get('total_current_uA')
        for s, spec in zip(df['session_id'], df['estim_spec_id'])]
    shapes = _fetch_estim_shape(session_ids)
    df['waveform'] = [
        shapes.get((s, int(spec))) for s, spec in zip(df['session_id'], df['estim_spec_id'])]
    # Frequency: current_per_second = total_current × pulse_rate, so
    # pulse_rate_hz = current_per_second / total_current_uA (NaN when total is 0/missing).
    cps = pd.to_numeric(df.get('current_per_second'), errors='coerce').to_numpy(dtype=float)
    tot = pd.to_numeric(df.get('total_current_uA'), errors='coerce').to_numpy(dtype=float)
    with np.errstate(divide='ignore', invalid='ignore'):
        df['pulse_rate_hz'] = np.where(tot > 0, cps / tot, np.nan)
    return df

# Tuning families (rows). Each is a different aggregation of the same per-neighbour
# correlations. Order here is the row order in the figure.
FAMILY_MEAN = 'mean_corr'
FAMILY_MAX = 'max_corr'
FAMILY_AREA = 'area_high_corr'
FAMILIES = (FAMILY_MEAN, FAMILY_MAX, FAMILY_AREA)

FAMILY_LABELS = {
    FAMILY_MEAN: 'mean neighbour corr',
    FAMILY_MAX: 'max neighbour corr',
    FAMILY_AREA: 'area of high corr',  # threshold appended at plot time
}

# Probe scales (columns): display label -> n_neighbors. Sorted by n at plot time.
DEFAULT_SCALES = {
    'local (n=4)': 4,
    'half-probe (n=16)': 16,
    'whole-probe (n=32)': 32,
}

# rho above this counts as "highly correlated" for the area family.
DEFAULT_HIGH_CORR_THRESHOLD = 0.5

# ---------------------------------------------------------------------------
# X-axis current metric. Change X_METRIC to switch what "current spread" means on
# the X axis of EVERY plot in this module (scatter, half-distance, heatmaps).
#   'current_per_second' = a1 × num_channels × pulse_rate_hz (µA·Hz) — dose rate
#   'total_current_uA'   = a1 × num_channels (µA) — "current × num_channels"
#   'n_active_channels'  = number of active stim channels
# All three columns are attached to the tables, so switching needs only this edit.
# ---------------------------------------------------------------------------
X_METRIC = 'current_per_second'
X_LABELS = {
    'current_per_second': 'current_per_second (µA·Hz)',
    'total_current_uA': 'total current  (a1 × num_channels, µA)',
    'pulse_rate_hz': 'pulse rate / frequency (Hz)',
    'n_active_channels': 'num active channels',
}
# Current columns retained on every points table (so any can be selected as X).
# pulse_rate_hz = current_per_second / total_current_uA (their product is the dose
# rate), so total current and frequency are self-consistent decompositions of it.
CURRENT_COLUMNS = ('current_per_second', 'total_current_uA', 'pulse_rate_hz',
                   'n_active_channels')

X_COLUMN = X_METRIC
X_LABEL = X_LABELS.get(X_METRIC, X_METRIC)


def _metric_col(family, n_neighbors):
    return f"{family}__n{int(n_neighbors)}"


# ---------------------------------------------------------------------------
# Shared axis limits — computed once from the whole points table so every panel
# (and every separate polarity / trial-type figure) uses identical x/y limits and
# is directly comparable.
# ---------------------------------------------------------------------------

def _axis_limits(series, pad=0.05):
    """(lo, hi) padded limits over the finite values of `series`, or None."""
    v = pd.to_numeric(series, errors='coerce')
    v = v[np.isfinite(v)]
    if len(v) == 0:
        return None
    lo, hi = float(v.min()), float(v.max())
    if lo == hi:
        d = abs(lo) or 1.0
        return (lo - 0.5 * d, hi + 0.5 * d)
    m = (hi - lo) * pad
    return (lo - m, hi + m)


def _family_ylims(points, scales):
    """{family: (lo, hi)} y-limits per tuning family, pooled across its scale
    columns, so every panel in a family row shares one Y scale."""
    out = {}
    for fam in FAMILIES:
        cols = [_metric_col(fam, n) for n in scales.values()
                if _metric_col(fam, n) in points.columns]
        if not cols:
            continue
        vals = pd.concat([pd.to_numeric(points[c], errors='coerce') for c in cols],
                         ignore_index=True)
        lim = _axis_limits(vals)
        if lim:
            out[fam] = lim
    return out


# ---------------------------------------------------------------------------
# Per-session tuning computation
# ---------------------------------------------------------------------------

def _spec_tuning_at_scales(corr_metric, estim_channels, channels_with_data, coords,
                           neighbor_order, scales, threshold, *,
                           exclude_other_estim=True):
    """For one estim spec, aggregate the estim channels' neighbour correlations into
    {mean_corr__nN, max_corr__nN, area_high_corr__nN} for each scale N.

    For each actively-stimulating channel we take its N physically-nearest
    neighbours (excluding the spec's other estim channels, matching
    ``exclude_other_estim=True`` elsewhere) and their Spearman rho, then:
      mean_corr = mean rho,  max_corr = max rho,
      area_high_corr = fraction of neighbours with rho > threshold.
    The spec's value is the mean across its estim channels."""
    n_source = scales.values() if isinstance(scales, dict) else scales
    n_values = sorted(set(int(n) for n in n_source))
    max_n = n_values[-1]
    estim_set = set(estim_channels)
    exclude = estim_set if exclude_other_estim else set()

    per_channel = {_metric_col(fam, n): [] for fam in FAMILIES for n in n_values}
    for e in estim_channels:
        if e not in channels_with_data:
            continue  # estim channel has no response data
        e_str = channel_to_str(e)
        # Nearest -> farthest, up to the largest scale; slice for smaller scales.
        neighbors = _physical_neighbors(e, channels_with_data, coords, max_n,
                                        exclude, neighbor_order=neighbor_order)
        rhos_ordered = [corr_metric.pair_similarity(e_str, channel_to_str(nb))
                        for nb in neighbors]
        for n in n_values:
            rhos = np.asarray([r for r in rhos_ordered[:n]
                               if r is not None and np.isfinite(r)], dtype=float)
            if rhos.size == 0:
                continue
            per_channel[_metric_col(FAMILY_MEAN, n)].append(float(rhos.mean()))
            per_channel[_metric_col(FAMILY_MAX, n)].append(float(rhos.max()))
            per_channel[_metric_col(FAMILY_AREA, n)].append(
                float(np.mean(rhos > threshold)))

    return {col: (float(np.mean(vals)) if vals else None)
            for col, vals in per_channel.items()}


def compute_session_tuning_metrics(session_id, scales, threshold, *,
                                   exclude_other_estim=True):
    """{estim_spec_id: {metric_col: value}} for one session, or {} if the session
    can't be prepared or has no channel-correlation metric. Trial-type independent."""
    metrics, channels_with_data, coords = prepare_session_metrics(session_id)
    if metrics is None:
        return {}
    corr_metric = next((m for m in metrics if m.name == CORR_METRIC_NAME), None)
    if corr_metric is None:
        print(f"  {session_id}: no '{CORR_METRIC_NAME}' metric available; skipping")
        return {}
    neighbor_order = precompute_neighbor_order(channels_with_data, coords)
    estim_by_spec = fetch_active_estim_channels_by_spec(session_id)
    out = {}
    for spec_id, estim_channels in estim_by_spec.items():
        out[int(spec_id)] = _spec_tuning_at_scales(
            corr_metric, estim_channels, channels_with_data, coords,
            neighbor_order, scales, threshold,
            exclude_other_estim=exclude_other_estim)
    return out


# ---------------------------------------------------------------------------
# Table building + per-experiment aggregation
# ---------------------------------------------------------------------------

def build_current_spread_tuning_table(trial_types, *, start_session_id=None,
                                      exclude_session_ids=None,
                                      effect_metric=COMPARISON_METRIC,
                                      base_required_conditions=None,
                                      scales=DEFAULT_SCALES,
                                      threshold=DEFAULT_HIGH_CORR_THRESHOLD,
                                      exclude_other_estim=True,
                                      min_on_trials=COMPARISON_MIN_ON_TRIALS):
    """Per-(session, estim_spec, trial_type) table with current_per_second and the
    tuning-metric columns. Specs enter a trial type only if they were delivered in
    it with >= min_on_trials estim-ON trials.

    Returns (df, metric_cols). Tuning metrics are computed once per session and
    reused across trial types (they don't depend on trial type)."""
    metric_cols = [_metric_col(fam, n) for fam in FAMILIES
                   for n in sorted(set(int(v) for v in scales.values()))]

    frames = []
    for tt in trial_types:
        rc = _rc_for_trial_type(base_required_conditions, tt)
        print(f"\n--- current/spec membership for trial_type={tt!r} ---")
        df_tt = _effect_and_current_table(
            start_session_id=start_session_id, exclude_session_ids=exclude_session_ids,
            metric=effect_metric, required_conditions=rc)
        if len(df_tt) == 0:
            print(f"  (no specs for trial_type={tt!r})")
            continue
        df_tt = df_tt[df_tt['n_on'] >= min_on_trials].copy()
        df_tt['trial_type'] = tt
        frames.append(df_tt)

    if not frames:
        return pd.DataFrame(), metric_cols
    df = pd.concat(frames, ignore_index=True)
    _attach_estim_metrics(df)

    tuning_by_session = {}
    for sid in sorted(df['session_id'].unique().tolist()):
        print(f"\n=== tuning metrics for session {sid} ===")
        tuning_by_session[sid] = compute_session_tuning_metrics(
            sid, scales, threshold, exclude_other_estim=exclude_other_estim)

    for col in metric_cols:
        df[col] = [
            (tuning_by_session.get(s, {}).get(int(spec), {}) or {}).get(col)
            for s, spec in zip(df['session_id'], df['estim_spec_id'])]

    n_scored = df[metric_cols].notna().any(axis=1).sum()
    print(f"\nBuilt current-spread/tuning table: {len(df)} specs across "
          f"{df['session_id'].nunique()} sessions and {len(frames)} trial types; "
          f"{n_scored} specs have tuning scores")
    return df, metric_cols


def aggregate_per_experiment(df, metric_cols):
    """Collapse the per-spec table to one row per (trial_type, session): mean
    current_per_second, mean estim effect, and mean of each tuning metric across
    the experiment's specs.

    NOTE: this averages away the per-condition current variation within an
    experiment (different specs deliver different currents), so it is NOT the
    default point unit — use it only when you deliberately want one point per
    experiment. See build_points."""
    if len(df) == 0:
        return df
    agg_map = {'effect_size': ('effect_size', 'mean')}
    # Average every available current metric (so X can be any of them).
    agg_map.update({c: (c, 'mean') for c in CURRENT_COLUMNS if c in df.columns})
    agg_map.update({c: (c, 'mean') for c in metric_cols})
    agg_map['n_specs'] = ('estim_spec_id', 'size')
    # Keep the categorical splits as grouping keys so a per-experiment point never
    # mixes anodic/cathodic or biphasic/delay specs.
    group_keys = [k for k in ('trial_type', 'polarity', 'waveform', 'session_id')
                  if k in df.columns]
    return df.groupby(group_keys, as_index=False).agg(**agg_map)


def build_points(df, metric_cols, aggregate_by='spec'):
    """The plotting unit. 'spec' (default) = one point per estim spec/condition,
    keeping each spec's own current, tuning, and effect (this is almost always what
    you want — different specs in an experiment deliver different currents).
    'experiment' collapses to one point per (trial_type, session), averaging those
    away."""
    if aggregate_by == 'experiment':
        return aggregate_per_experiment(df, metric_cols)
    if aggregate_by != 'spec':
        raise ValueError(f"aggregate_by must be 'spec' or 'experiment'; got {aggregate_by!r}")
    keep = (['trial_type', 'polarity', 'waveform', 'session_id', 'estim_spec_id',
             'effect_size', 'n_on', 'n_off', 'on_pct', 'off_pct']
            + list(CURRENT_COLUMNS) + list(metric_cols))
    keep = [c for c in dict.fromkeys(keep) if c in df.columns]  # de-dup, keep order
    return df[keep].copy()


# ---------------------------------------------------------------------------
# Plotting
# ---------------------------------------------------------------------------

def plot_current_spread_vs_tuning_for_trial_type(agg_tt, *, scales=DEFAULT_SCALES,
                                                 threshold=DEFAULT_HIGH_CORR_THRESHOLD,
                                                 trial_type='', point_noun='spec',
                                                 xlim=None, ylim_by_family=None,
                                                 vmax=None, output_path=None):
    """Grid of tuning-family (rows) x probe-scale (cols) panels for one trial type.
    One point per `point_noun` (spec/condition by default); X = current_per_second,
    Y = the tuning metric, colour = estim effect. xlim / ylim_by_family (a
    {family: (lo, hi)} dict) / vmax fix the axes and colour scale so separate
    figures are comparable; if None they are computed from this figure's own data."""
    scale_items = sorted(scales.items(), key=lambda kv: kv[1])  # (label, n) low->high
    if xlim is None:
        xlim = _axis_limits(agg_tt[X_COLUMN]) if X_COLUMN in agg_tt.columns else None
    if ylim_by_family is None:
        ylim_by_family = _family_ylims(agg_tt, scales)
    nrows, ncols = len(FAMILIES), len(scale_items)
    fig, axes = plt.subplots(nrows, ncols, figsize=(4.6 * ncols, 4.0 * nrows),
                             squeeze=False, constrained_layout=True)

    # Symmetric diverging colour scale for the estim effect (red = positive,
    # blue = negative), shared across every panel.
    if vmax is None:
        vmax = _effect_vmax(agg_tt)

    scatter_ref = None
    for r, family in enumerate(FAMILIES):
        for c, (scale_label, n) in enumerate(scale_items):
            ax = axes[r][c]
            col = _metric_col(family, n)
            sub = agg_tt[[X_COLUMN, col, 'effect_size']].dropna(subset=[X_COLUMN, col])
            x = sub[X_COLUMN].to_numpy(dtype=float)
            y = sub[col].to_numpy(dtype=float)
            eff = pd.to_numeric(sub['effect_size'], errors='coerce').to_numpy(dtype=float)
            has_eff = np.isfinite(eff)

            # Points with no computable effect can't be coloured — show gray.
            if (~has_eff).any():
                ax.scatter(x[~has_eff], y[~has_eff], s=55, alpha=0.6,
                           color='lightgray', edgecolors='gray', linewidths=0.4)
            if has_eff.any():
                sc = ax.scatter(x[has_eff], y[has_eff], c=eff[has_eff], cmap='RdBu_r',
                                vmin=-vmax, vmax=vmax, s=60, alpha=0.9,
                                edgecolors='black', linewidths=0.5)
                scatter_ref = sc

            title_bits = []
            if r == 0:
                title_bits.append(scale_label)
            title_bits.append(f"n={len(x)} {point_noun}s")
            ax.set_title("\n".join(title_bits), fontsize=10)

            if xlim:
                ax.set_xlim(xlim)
            if ylim_by_family and family in ylim_by_family:
                ax.set_ylim(ylim_by_family[family])
            if r == nrows - 1:
                ax.set_xlabel(X_LABEL, fontsize=9)
            if c == 0:
                ylab = FAMILY_LABELS[family]
                if family == FAMILY_AREA:
                    ylab += f" (ρ>{threshold:g})"
                ax.set_ylabel(ylab, fontsize=10)
            ax.grid(True, alpha=0.3)

    if scatter_ref is not None:
        cbar = fig.colorbar(scatter_ref, ax=axes.ravel().tolist(), shrink=0.6,
                            pad=0.02)
        cbar.set_label('estim effect (ON − OFF %)  — red = positive, blue = negative',
                       fontsize=10)

    fig.suptitle(f"Current spread vs tuning geometry — one point per {point_noun} "
                 f"(colour = estim effect)"
                 f"{('  [' + str(trial_type) + ']') if trial_type else ''}",
                 fontsize=14, fontweight='bold')
    if output_path:
        os.makedirs(os.path.dirname(output_path), exist_ok=True)
        fig.savefig(output_path, dpi=150, bbox_inches='tight')
        fig.savefig(output_path.rsplit('.', 1)[0] + '.svg', bbox_inches='tight')
        print(f"Saved current-spread/tuning plot to {output_path}")
    plt.show()
    return fig


# ---------------------------------------------------------------------------
# End-to-end runner
# ---------------------------------------------------------------------------

def run_current_spread_vs_tuning(trial_types=None, *, start_session_id=None,
                                 exclude_session_ids=None,
                                 effect_metric=COMPARISON_METRIC,
                                 base_required_conditions=None,
                                 scales=DEFAULT_SCALES,
                                 threshold=DEFAULT_HIGH_CORR_THRESHOLD,
                                 exclude_other_estim=True,
                                 min_on_trials=COMPARISON_MIN_ON_TRIALS,
                                 aggregate_by='spec', by_polarity=True, save_dir=None):
    """Build the table and draw one figure per trial type. trial_types=None
    auto-discovers them. aggregate_by='spec' (default) plots one point per estim
    spec/condition (keeps each condition's own current); 'experiment' averages per
    session. by_polarity=True draws a separate figure per (trial_type, polarity)
    — anodic vs cathodic. Returns (per_spec_df, points_df)."""
    if trial_types is None:
        trial_types = _discover_trial_types(start_session_id, exclude_session_ids)
    print(f"[config] CURRENT-SPREAD vs TUNING  trial_types={trial_types}  "
          f"effect_metric={effect_metric}  scales={scales}  threshold={threshold}  "
          f"min_on={min_on_trials}  point={aggregate_by}  by_polarity={by_polarity}")

    df, metric_cols = build_current_spread_tuning_table(
        trial_types, start_session_id=start_session_id,
        exclude_session_ids=exclude_session_ids, effect_metric=effect_metric,
        base_required_conditions=base_required_conditions, scales=scales,
        threshold=threshold, exclude_other_estim=exclude_other_estim,
        min_on_trials=min_on_trials)
    if len(df) == 0:
        print("Nothing to plot.")
        return df, pd.DataFrame()

    points = build_points(df, metric_cols, aggregate_by)
    # Shared limits + colour scale from ALL points so every (trial_type, polarity)
    # figure matches.
    xlim = _axis_limits(points[X_COLUMN])
    ylim_by_family = _family_ylims(points, scales)
    vmax = _effect_vmax(points)
    polarities = (_present_polarities(points)
                  if (by_polarity and points['polarity'].notna().any()) else [None])
    for tt in trial_types:
        for pol in polarities:
            pts_tt = points[points['trial_type'] == tt]
            if pol is not None:
                pts_tt = pts_tt[pts_tt['polarity'] == pol]
            if len(pts_tt) == 0:
                continue
            tag = tt + (f"  [{_pol_short(pol)}]" if pol is not None else "")
            print(f"\n=== {tag}: {len(pts_tt)} {aggregate_by}s ===")
            fname = f"tuning_vs_{_slug(X_COLUMN)}_{_slug(tt)}" + \
                    (f"_{_pol_short(pol)}" if pol is not None else "") + ".png"
            out_path = os.path.join(save_dir, fname) if save_dir else None
            plot_current_spread_vs_tuning_for_trial_type(
                pts_tt, scales=scales, threshold=threshold, trial_type=tag,
                point_noun=aggregate_by, xlim=xlim, ylim_by_family=ylim_by_family,
                vmax=vmax, output_path=out_path)
    return df, points


# ---------------------------------------------------------------------------
# "How far does high correlation spread": correlation half-distance
#
# For each spec we pool the (physical distance, rho) pairs from all its estim
# channels to their probe neighbours, bin rho by distance, and read off the
# distance at which rho decays to halfway between its near-field level and its
# far-field baseline. Because it is measured RELATIVE to each spec's own near/far
# levels, it captures how far similarity REACHES, not how strong it is locally
# (which is always higher near the site) — the metric the argmax idea couldn't.
# ---------------------------------------------------------------------------

HALFDIST_COL = 'corr_half_distance_um'
# Far-field baseline = mean rho over this fraction of the farthest distance bins.
DEFAULT_FAR_FRACTION = 0.25
# Near-field level = mean rho over this many nearest distance bins.
DEFAULT_NEAR_BINS = 1
# Per-distance-bin summary: 'median' is robust to one anomalously low/high channel
# in a bin; 'mean' is the plain average.
DEFAULT_BIN_AGG = 'median'
# How the half-crossing is read off the ρ-vs-distance profile — the noise-robustness
# method:
#   'sustained' (default) — the profile must stay below half_level for
#       DEFAULT_PERSIST_BINS consecutive bins to count as the crossing, so a single
#       nearby channel that dips and recovers (tuning actually wide) is ignored.
#   'isotonic'  — fit a monotone non-increasing curve first, then first crossing.
#       Clean, but a low NEAR channel forces later bins down and can under-estimate.
#   'none'      — raw bins, first crossing (original, most noise-sensitive).
DEFAULT_SMOOTHING = 'sustained'
# Consecutive below-half bins required for a 'sustained' crossing.
DEFAULT_PERSIST_BINS = 2


def _isotonic_nonincreasing(values, weights):
    """Weighted isotonic regression enforcing a NON-INCREASING fit via
    pool-adjacent-violators. Correlation is expected to fall with distance, so this
    encodes that prior and pools any local increase (e.g. one low nearby channel
    surrounded by high ones) into its neighbours — smoothing out noise without a
    window size. Returns a non-increasing array the same length as `values`."""
    sums, wts, lens = [], [], []   # per block: sum(w*y), sum(w), #bins
    for y, w in zip(values, weights):
        w = float(w) if (w and w > 0) else 1e-9
        sums.append(float(y) * w)
        wts.append(w)
        lens.append(1)
        while len(sums) >= 2 and (sums[-2] / wts[-2]) < (sums[-1] / wts[-1]):
            s, w2, length = sums.pop(), wts.pop(), lens.pop()
            sums[-1] += s
            wts[-1] += w2
            lens[-1] += length
    out = []
    for s, w, length in zip(sums, wts, lens):
        out.extend([s / w] * length)
    return np.asarray(out, dtype=float)


def _probe_pitch(coords):
    """Smallest nonzero inter-channel distance (probe electrode spacing, µm), used
    as the distance-bin width. Falls back to 1.0 if undefined."""
    chans = list(coords)
    xy = np.asarray([coords[c] for c in chans], dtype=float)
    best = np.inf
    for i in range(len(chans)):
        d = np.linalg.norm(xy - xy[i], axis=1)
        d = d[d > 0]
        if len(d):
            best = min(best, float(d.min()))
    return best if np.isfinite(best) else 1.0


def _half_distance_for_spec(corr_metric, estim_channels, channels_with_data, coords,
                            *, exclude_other_estim=True, pitch=1.0,
                            far_fraction=DEFAULT_FAR_FRACTION, near_bins=DEFAULT_NEAR_BINS,
                            bin_agg=DEFAULT_BIN_AGG, smoothing=DEFAULT_SMOOTHING):
    """Correlation half-distance (µm) for one spec, or None if undefined.

    Pool (distance, rho) over the spec's estim channels -> other probe channels and
    bin rho by distance (width = pitch). Each bin is summarised by `bin_agg`
    ('median' = robust to one bad channel, 'mean' = plain). Then:
      near_level = mean over the nearest `near_bins` (profile) bins
      baseline   = mean over the farthest `far_fraction` of bins
      half_level = baseline + 0.5 * (near_level - baseline)
    d_half = the (interpolated) distance where the profile falls to half_level. The
    crossing rule is set by `smoothing`:
      'sustained' (default) — must stay below half for DEFAULT_PERSIST_BINS
          consecutive bins, so a single dip that recovers (noisy channel, wide
          tuning) is ignored;
      'isotonic' — fit a monotone non-increasing profile first, then first crossing;
      'none' — raw first crossing.
    If it never crosses within the probe, the probe's max distance is returned
    (spread >= probe). None if near_level <= baseline (no decay) or too few points."""
    dists, rhos = pooled_distance_rho_pairs(corr_metric, estim_channels,
                                            channels_with_data, coords,
                                            exclude_other_estim=exclude_other_estim)
    prof = half_distance_profile(dists, rhos, pitch=pitch, far_fraction=far_fraction,
                                 near_bins=near_bins, bin_agg=bin_agg,
                                 smoothing=smoothing)
    return prof['d_half'] if prof is not None else None


def pooled_distance_rho_pairs(corr_metric, estim_channels, channels_with_data, coords,
                              *, exclude_other_estim=True):
    """(distances µm, rhos) pooled over every estim channel -> other probe channel
    pair with a finite ρ. With exclude_other_estim, the spec's other estim channels
    are skipped as targets."""
    estim_set = set(estim_channels)
    exclude = estim_set if exclude_other_estim else set()

    dists, rhos = [], []
    for e in estim_channels:
        if e not in channels_with_data:
            continue
        e_str = channel_to_str(e)
        e_xy = coords[e]
        for c in channels_with_data:
            if c == e or c in exclude:
                continue
            rho = corr_metric.pair_similarity(e_str, channel_to_str(c))
            if rho is None or not np.isfinite(rho):
                continue
            dists.append(float(np.linalg.norm(coords[c] - e_xy)))
            rhos.append(float(rho))
    return dists, rhos


def half_distance_profile(dists, rhos, *, pitch=1.0,
                          far_fraction=DEFAULT_FAR_FRACTION, near_bins=DEFAULT_NEAR_BINS,
                          bin_agg=DEFAULT_BIN_AGG, smoothing=DEFAULT_SMOOTHING):
    """The ρ-vs-distance profile behind the half-distance, from pooled (distance µm,
    ρ) pairs. Returns None if there are too few points / bins or no decay
    (near_level <= baseline); otherwise a dict with 'centers' and 'profile' (the
    valid bins, after any isotonic fit), 'near_level', 'baseline', 'half_level' and
    'd_half' (µm). See _half_distance_for_spec for the rules."""
    if len(dists) < 3:
        return None
    dists = np.asarray(dists, dtype=float)
    rhos = np.asarray(rhos, dtype=float)

    if not pitch or pitch <= 0:
        pitch = 1.0
    edges = np.arange(0.0, dists.max() + pitch, pitch)
    if len(edges) < 3:
        return None
    centers = 0.5 * (edges[:-1] + edges[1:])
    idx = np.clip(np.digitize(dists, edges) - 1, 0, len(centers) - 1)
    summarise = np.median if bin_agg == 'median' else np.mean
    prof = np.array([summarise(rhos[idx == k]) if np.any(idx == k) else np.nan
                     for k in range(len(centers))])
    counts = np.array([int(np.sum(idx == k)) for k in range(len(centers))])
    valid = np.isfinite(prof)
    centers_v, prof_v, counts_v = centers[valid], prof[valid], counts[valid]
    if len(prof_v) < 3:
        return None

    # Optional monotone fit (weighted by bin counts, so sparse far bins count less).
    if smoothing == 'isotonic':
        prof_v = _isotonic_nonincreasing(prof_v, counts_v)

    near_level = float(prof_v[:max(1, near_bins)].mean())
    n_far = max(1, int(round(far_fraction * len(prof_v))))
    baseline = float(prof_v[-n_far:].mean())
    if not (np.isfinite(near_level) and np.isfinite(baseline)) or near_level <= baseline:
        return None

    half_level = baseline + 0.5 * (near_level - baseline)
    out = {'centers': centers_v, 'profile': prof_v, 'near_level': near_level,
           'baseline': baseline, 'half_level': half_level}
    below = prof_v <= half_level
    n = len(prof_v)

    if smoothing == 'sustained':
        # The crossing must persist for several bins, so one bin that dips below
        # half and recovers (a lone noisy channel, tuning actually wide) is ignored.
        persist = min(max(1, DEFAULT_PERSIST_BINS), n)
        cross = next((i for i in range(n) if below[i:i + persist].all()), None)
    else:  # 'isotonic' (monotone -> unique) or 'none': first bin below half
        nz = np.where(below)[0]
        cross = int(nz[0]) if nz.size else None

    if cross is None:
        out['d_half'] = float(centers_v[-1])  # never sustained-crosses within the probe
        return out
    # Interpolate between the last bin above half and the crossing bin.
    above = np.where(prof_v[:cross] > half_level)[0]
    if above.size == 0:
        out['d_half'] = float(centers_v[cross])
        return out
    a = int(above[-1])
    x0, x1 = centers_v[a], centers_v[cross]
    y0, y1 = prof_v[a], prof_v[cross]
    out['d_half'] = (float(x1) if y0 == y1
                     else float(x0 + (half_level - y0) * (x1 - x0) / (y1 - y0)))
    return out


def compute_session_half_distance(session_id, *, exclude_other_estim=True,
                                  far_fraction=DEFAULT_FAR_FRACTION,
                                  near_bins=DEFAULT_NEAR_BINS,
                                  bin_agg=DEFAULT_BIN_AGG, smoothing=DEFAULT_SMOOTHING,
                                  corr_method='spearman'):
    """{estim_spec_id: correlation half-distance (µm) or None} for one session.
    corr_method: 'spearman' | 'pearson' for the channel correlations."""
    metrics, channels_with_data, coords = prepare_session_metrics(
        session_id, corr_method=corr_method)
    if metrics is None:
        return {}
    corr_metric = next((m for m in metrics if m.name == CORR_METRIC_NAME), None)
    if corr_metric is None:
        print(f"  {session_id}: no '{CORR_METRIC_NAME}' metric available; skipping")
        return {}
    pitch = _probe_pitch(coords)
    estim_by_spec = fetch_active_estim_channels_by_spec(session_id)
    out = {}
    for spec_id, estim_channels in estim_by_spec.items():
        out[int(spec_id)] = _half_distance_for_spec(
            corr_metric, estim_channels, channels_with_data, coords,
            exclude_other_estim=exclude_other_estim, pitch=pitch,
            far_fraction=far_fraction, near_bins=near_bins,
            bin_agg=bin_agg, smoothing=smoothing)
    return out


def _size_metric(cluster_size_metric=None, *, far_fraction=DEFAULT_FAR_FRACTION,
                 near_bins=DEFAULT_NEAR_BINS, bin_agg=DEFAULT_BIN_AGG,
                 smoothing=DEFAULT_SMOOTHING):
    """The cluster-size metric object to use. cluster_size_metric: a name from
    cluster_size_metrics.CLUSTER_SIZE_METRICS, a metric object, or None = the shared
    config's iso.COMPARISON_CLUSTER_SIZE_METRIC (read at call time). 'half_distance'
    takes the far_fraction / near_bins / bin_agg / smoothing given here."""
    if cluster_size_metric is None:
        cluster_size_metric = iso.COMPARISON_CLUSTER_SIZE_METRIC
    if cluster_size_metric == 'half_distance':
        return csm.HalfDistance(far_fraction=far_fraction, near_bins=near_bins,
                                bin_agg=bin_agg, smoothing=smoothing)
    return csm.resolve_metric(cluster_size_metric)


def _size_label(cluster_size_metric=None):
    """Axis label of the cluster size (HALFDIST_COL holds whichever metric is used)."""
    return _size_metric(cluster_size_metric).label


def _size_file_tag(cluster_size_metric=None):
    """'' for the default half-distance, else '__<metric key>' for output filenames."""
    return csm.metric_suffix(_size_metric(cluster_size_metric))


# In-process cache for the expensive table builders below, so running several
# mains in one script (ratio, rate/effect regressions, smoothed curves, ...) builds
# each table ONCE. Keyed on the fully-bound call arguments (defaults applied), so
# callers that spell the same config differently still hit. Lasts only for this
# Python process — a fresh run always re-reads the DB. Clear with
# _TABLE_CACHE.clear() if the DB changes mid-session.
_TABLE_CACHE = {}


def _cached_table(fn):
    sig = inspect.signature(fn)

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        bound = sig.bind(*args, **kwargs)
        bound.apply_defaults()
        if bound.arguments.get('cluster_size_metric', 0) is None:
            # None = the config's metric: key on what it is right now
            bound.arguments['cluster_size_metric'] = iso.COMPARISON_CLUSTER_SIZE_METRIC
        key = (fn.__name__, repr(sorted(bound.arguments.items())))
        if key in _TABLE_CACHE:
            print(f"[cache] reusing {fn.__name__} result")
        else:
            _TABLE_CACHE[key] = fn(*args, **kwargs)
        hit = _TABLE_CACHE[key]
        # hand out a copy of DataFrames so callers adding columns can't taint it
        return hit.copy() if isinstance(hit, pd.DataFrame) else hit

    return wrapper


@_cached_table
def build_current_spread_halfdist_table(trial_types, *, start_session_id=None,
                                        exclude_session_ids=None,
                                        effect_metric=COMPARISON_METRIC,
                                        base_required_conditions=None,
                                        exclude_other_estim=True,
                                        min_on_trials=COMPARISON_MIN_ON_TRIALS,
                                        far_fraction=DEFAULT_FAR_FRACTION,
                                        near_bins=DEFAULT_NEAR_BINS,
                                        bin_agg=DEFAULT_BIN_AGG,
                                        smoothing=DEFAULT_SMOOTHING,
                                        corr_method='spearman',
                                        cluster_size_metric=None):
    """Per-(session, estim_spec, trial_type) table with current_per_second, estim
    effect, and the cluster size in HALFDIST_COL (the correlation half-distance by
    default; cluster_size_metric picks another, None = the shared config's
    COMPARISON_CLUSTER_SIZE_METRIC). Returns the DataFrame (empty if nothing matched)."""
    frames = []
    for tt in trial_types:
        rc = _rc_for_trial_type(base_required_conditions, tt)
        print(f"\n--- current/spec membership for trial_type={tt!r} ---")
        df_tt = _effect_and_current_table(
            start_session_id=start_session_id, exclude_session_ids=exclude_session_ids,
            metric=effect_metric, required_conditions=rc)
        if len(df_tt) == 0:
            print(f"  (no specs for trial_type={tt!r})")
            continue
        df_tt = df_tt[df_tt['n_on'] >= min_on_trials].copy()
        df_tt['trial_type'] = tt
        frames.append(df_tt)
    if not frames:
        return pd.DataFrame()
    df = pd.concat(frames, ignore_index=True)
    _attach_estim_metrics(df)

    size_metric = _size_metric(cluster_size_metric, far_fraction=far_fraction,
                               near_bins=near_bins, bin_agg=bin_agg, smoothing=smoothing)
    hd_by_session = {}
    for sid in sorted(df['session_id'].unique().tolist()):
        print(f"\n=== cluster size ({size_metric.key}) for session {sid} ===")
        hd_by_session[sid] = csm.get_spec_cluster_sizes(
            sid, size_metric, corr_method, exclude_other_estim)

    df[HALFDIST_COL] = [
        hd_by_session.get(s, {}).get(int(spec))
        for s, spec in zip(df['session_id'], df['estim_spec_id'])]
    n_scored = df[HALFDIST_COL].notna().sum()
    print(f"\nBuilt cluster-size table ({size_metric.key}): {len(df)} specs across "
          f"{df['session_id'].nunique()} sessions; {n_scored} have a cluster size")
    return df


def _resolve_row_cols(points, by_polarity, by_waveform):
    """Row-split columns from the by_* flags, keeping only those present with data."""
    wanted = []
    if by_polarity:
        wanted.append('polarity')
    if by_waveform:
        wanted.append('waveform')
    return [c for c in wanted
            if c in points.columns and points[c].notna().any()]


def plot_metric_vs_current_by_trialtype(points, y_col, *, y_label, title,
                                        trial_types, by_polarity=True,
                                        by_waveform=False, point_noun='spec',
                                        x_col=X_COLUMN, x_label=X_LABEL,
                                        output_path=None):
    """Grid of X = x_col vs Y = y_col, colour = estim effect (RdBu_r, symmetric).
    Columns = trial types; rows = every present combination of the categorical
    splits — polarity (by_polarity) × waveform (by_waveform). Generic scatter used
    by the half-distance (and any other single-Y) current-spread plot."""
    tts = [tt for tt in trial_types if (points['trial_type'] == tt).any()]
    if not tts:
        print("No trial types with points to plot.")
        return None
    row_cols = _resolve_row_cols(points, by_polarity, by_waveform)
    groups, row_cols = _row_groups(points, row_cols)

    ncols, nrows = len(tts), len(groups)
    fig, axes = plt.subplots(nrows, ncols, figsize=(5.2 * ncols, 4.4 * nrows),
                             squeeze=False, constrained_layout=True)

    vmax = _effect_vmax(points)
    # Shared limits across every panel (all trial types / row splits).
    xlim = _axis_limits(points[x_col])
    ylim = _axis_limits(points[y_col])

    scatter_ref = None
    for r, group in enumerate(groups):
        for c, tt in enumerate(tts):
            ax = axes[r][c]
            sub = _filter_rows(points[points['trial_type'] == tt], group)
            sub = sub[[x_col, y_col, 'effect_size']].dropna(subset=[x_col, y_col])
            x = sub[x_col].to_numpy(dtype=float)
            y = sub[y_col].to_numpy(dtype=float)
            eff = pd.to_numeric(sub['effect_size'], errors='coerce').to_numpy(dtype=float)
            has_eff = np.isfinite(eff)

            if (~has_eff).any():
                ax.scatter(x[~has_eff], y[~has_eff], s=45, alpha=0.6, color='lightgray',
                           edgecolors='gray', linewidths=0.4)
            if has_eff.any():
                sc = ax.scatter(x[has_eff], y[has_eff], c=eff[has_eff], cmap='RdBu_r',
                                vmin=-vmax, vmax=vmax, s=58, alpha=0.9,
                                edgecolors='black', linewidths=0.5)
                scatter_ref = sc

            # Row combination (e.g. ANODIC · BIPHASIC) goes in the title so every
            # panel is self-labelled; the y-axis label stays short.
            lines = []
            if r == 0:
                lines.append(tt)
            if row_cols:
                lines.append(_row_label(group, row_cols))
            lines.append(f"n={len(x)} {point_noun}s")
            ax.set_title("\n".join(lines), fontsize=10)
            if xlim:
                ax.set_xlim(xlim)
            if ylim:
                ax.set_ylim(ylim)
            if r == nrows - 1:
                ax.set_xlabel(x_label, fontsize=9)
            if c == 0:
                ax.set_ylabel(y_label, fontsize=10)
            ax.grid(True, alpha=0.3)

    if scatter_ref is not None:
        cbar = fig.colorbar(scatter_ref, ax=axes.ravel().tolist(), shrink=0.6, pad=0.02)
        cbar.set_label('estim effect (ON − OFF %)  — red = positive, blue = negative',
                       fontsize=10)

    fig.suptitle(f"{title} — one point per {point_noun} (colour = estim effect"
                 f"{'; rows = ' + ' × '.join(row_cols) if row_cols else ''})",
                 fontsize=14, fontweight='bold')
    if output_path:
        os.makedirs(os.path.dirname(output_path), exist_ok=True)
        fig.savefig(output_path, dpi=150, bbox_inches='tight')
        fig.savefig(output_path.rsplit('.', 1)[0] + '.svg', bbox_inches='tight')
        print(f"Saved plot to {output_path}")
    plt.show()
    return fig


def run_half_distance_vs_current(trial_types=None, *, start_session_id=None,
                                 exclude_session_ids=None,
                                 effect_metric=COMPARISON_METRIC,
                                 base_required_conditions=None,
                                 exclude_other_estim=True,
                                 min_on_trials=COMPARISON_MIN_ON_TRIALS,
                                 far_fraction=DEFAULT_FAR_FRACTION,
                                 near_bins=DEFAULT_NEAR_BINS,
                                 bin_agg=DEFAULT_BIN_AGG, smoothing=DEFAULT_SMOOTHING,
                                 aggregate_by='spec', by_polarity=True, save_dir=None,
                                 cluster_size_metric=None):
    """Build the half-distance table and draw the grid (cols = trial types; rows =
    anodic/cathodic when by_polarity). bin_agg ('median'/'mean') and smoothing
    ('isotonic'/'none') control the noise-robustness of the half-distance estimate.
    Returns (df, points_df)."""
    if trial_types is None:
        trial_types = _discover_trial_types(start_session_id, exclude_session_ids)
    print(f"[config] CORR HALF-DISTANCE vs CURRENT  trial_types={trial_types}  "
          f"effect_metric={effect_metric}  far_fraction={far_fraction}  "
          f"near_bins={near_bins}  bin_agg={bin_agg}  smoothing={smoothing}  "
          f"min_on={min_on_trials}  point={aggregate_by}  by_polarity={by_polarity}")

    df = build_current_spread_halfdist_table(
        trial_types, start_session_id=start_session_id,
        exclude_session_ids=exclude_session_ids, effect_metric=effect_metric,
        base_required_conditions=base_required_conditions,
        exclude_other_estim=exclude_other_estim, min_on_trials=min_on_trials,
        far_fraction=far_fraction, near_bins=near_bins,
        bin_agg=bin_agg, smoothing=smoothing, cluster_size_metric=cluster_size_metric)
    if len(df) == 0:
        print("Nothing to plot.")
        return df, pd.DataFrame()

    points = build_points(df, [HALFDIST_COL], aggregate_by)
    out_path = (os.path.join(save_dir, f"corr_half_distance_vs_{_slug(X_COLUMN)}"
                                       f"{_size_file_tag(cluster_size_metric)}.png")
                if save_dir else None)
    plot_metric_vs_current_by_trialtype(
        points, HALFDIST_COL,
        y_label=_size_label(cluster_size_metric),
        title='How far high correlation spreads vs current spread',
        trial_types=trial_types, by_polarity=by_polarity,
        point_noun=aggregate_by, output_path=out_path)
    return df, points


def main_half_distance():
    """Y = correlation half-distance (how far high correlation reaches, µm),
    X = current spread, colour = effect; all trial types as subplots. Uses the
    shared COMPARISON_* config."""
    run_half_distance_vs_current(
        trial_types=(COMPARISON_TRIAL_TYPES or None),  # None/[] -> auto-discover
        start_session_id=COMPARISON_START_SESSION_ID,
        exclude_session_ids=COMPARISON_EXCLUDE_SESSION_IDS,
        effect_metric=COMPARISON_METRIC,
        base_required_conditions=COMPARISON_REQUIRED_CONDITIONS or None,
        exclude_other_estim=True,
        min_on_trials=COMPARISON_MIN_ON_TRIALS,
        aggregate_by='spec',   # one point per estim spec/condition
        save_dir=COMPARISON_SAVE_DIR,
    )


# ---------------------------------------------------------------------------
# Gaussian-smoothed effect heatmaps
#
# The scatter plots colour each point by its effect; here we convolve a Gaussian
# with those points to get a smooth field of the LOCAL MEAN effect over the plane,
# so the overall structure — where positive vs negative vs weak effects sit —
# reads at a glance. At each grid cell the field is the effect-weighted average of
# nearby points (Nadaraya–Watson kernel regression); cells with little data nearby
# are masked (shown gray) so empty regions don't get coloured. The heatmaps mirror
# the scatter facets (trial type × polarity), so each smoothed panel is the
# companion of the corresponding scatter panel.
# ---------------------------------------------------------------------------

DEFAULT_HEATMAP_GRID = 90            # grid cells per axis
DEFAULT_HEATMAP_BW = 0.3             # Gaussian bandwidth in per-axis-std units
DEFAULT_HEATMAP_DENSITY_FLOOR = 0.03  # mask cells below this fraction of peak density
DEFAULT_HEATMAP_MODE = 'mean'        # 'mean' = local weighted mean effect;
                                     # 'sum'  = raw summed effect splat (density-like)


def _gaussian_effect_field(x, y, eff, *, gridsize=DEFAULT_HEATMAP_GRID,
                           bandwidth=DEFAULT_HEATMAP_BW, mode=DEFAULT_HEATMAP_MODE,
                           density_floor=DEFAULT_HEATMAP_DENSITY_FLOOR, pad_frac=0.05,
                           xrange=None, yrange=None):
    """Convolve a Gaussian with each (x, y) point carrying value `eff` and evaluate
    on a grid. Axes are standardised (per-axis std) before weighting so the kernel
    isn't dominated by whichever axis has the larger raw units.

    xrange / yrange (lo, hi), when given, fix the evaluated grid extent so every
    panel shares one coordinate frame (else the data range ± pad is used).

    mode='mean' -> field[cell] = sum_i w_i eff_i / sum_i w_i (local mean effect,
    same units as effect); 'sum' -> field[cell] = sum_i w_i eff_i (unnormalised
    splat). Cells whose summed weight is < density_floor of the peak are set NaN
    (masked). Returns (gx, gy, field, density) or None if < 3 finite points."""
    x = np.asarray(x, dtype=float)
    y = np.asarray(y, dtype=float)
    eff = np.asarray(eff, dtype=float)
    m = np.isfinite(x) & np.isfinite(y) & np.isfinite(eff)
    x, y, eff = x[m], y[m], eff[m]
    if len(x) < 3:
        return None
    sx = float(np.std(x)) or 1.0
    sy = float(np.std(y)) or 1.0
    xmin, xmax = float(x.min()), float(x.max())
    ymin, ymax = float(y.min()), float(y.max())
    px = pad_frac * ((xmax - xmin) or 1.0)
    py = pad_frac * ((ymax - ymin) or 1.0)
    if xrange is not None:
        gx = np.linspace(xrange[0], xrange[1], gridsize)
    else:
        gx = np.linspace(xmin - px, xmax + px, gridsize)
    if yrange is not None:
        gy = np.linspace(yrange[0], yrange[1], gridsize)
    else:
        gy = np.linspace(ymin - py, ymax + py, gridsize)
    GX, GY = np.meshgrid(gx, gy)
    dx = (GX[..., None] - x[None, None, :]) / sx
    dy = (GY[..., None] - y[None, None, :]) / sy
    W = np.exp(-0.5 * (dx * dx + dy * dy) / (bandwidth ** 2))
    density = W.sum(axis=-1)
    num = (W * eff[None, None, :]).sum(axis=-1)
    if mode == 'sum':
        field = num
    else:
        field = np.divide(num, density, out=np.full_like(num, np.nan),
                          where=density > 0)
    dmax = float(density.max()) or 1.0
    field = np.where(density / dmax >= density_floor, field, np.nan)
    return gx, gy, field, density


def _draw_effect_heatmap(ax, sub, y_col, *, vmax, bandwidth=DEFAULT_HEATMAP_BW,
                         gridsize=DEFAULT_HEATMAP_GRID, mode=DEFAULT_HEATMAP_MODE,
                         density_floor=DEFAULT_HEATMAP_DENSITY_FLOOR,
                         show_points=True, xrange=None, yrange=None, x_col=X_COLUMN):
    """Draw one smoothed effect heatmap panel. Returns the pcolormesh (for the
    shared colorbar) or None if too few points. xrange/yrange fix the grid extent
    and axis limits so panels are comparable."""
    d = sub[[x_col, y_col, 'effect_size']].dropna()
    ax.set_facecolor('#ededed')  # masked/no-data cells show through as gray

    def _apply_lims():
        if xrange is not None:
            ax.set_xlim(xrange)
        if yrange is not None:
            ax.set_ylim(yrange)

    if len(d) < 3:
        ax.text(0.5, 0.5, f"n={len(d)} (too few)", ha='center', va='center',
                transform=ax.transAxes, fontsize=9, color='gray')
        _apply_lims()
        return None
    res = _gaussian_effect_field(
        d[x_col].to_numpy(), d[y_col].to_numpy(), d['effect_size'].to_numpy(),
        gridsize=gridsize, bandwidth=bandwidth, mode=mode, density_floor=density_floor,
        xrange=xrange, yrange=yrange)
    if res is None:
        _apply_lims()
        return None
    gx, gy, field, _ = res
    mesh = ax.pcolormesh(gx, gy, np.ma.masked_invalid(field), cmap='RdBu_r',
                         vmin=-vmax, vmax=vmax, shading='auto')
    if show_points:
        ax.scatter(d[x_col], d[y_col], s=9, c='black', alpha=0.35, linewidths=0)
    _apply_lims()
    return mesh


def _effect_vmax(points, *, floor=1e-6):
    """Symmetric colour limit for the effect: max |effect_size| over the points."""
    eff = pd.to_numeric(points.get('effect_size'), errors='coerce')
    eff = eff[np.isfinite(eff)] if eff is not None else pd.Series([], dtype=float)
    return max(float(np.abs(eff).max()), floor) if len(eff) else 1.0


def plot_effect_heatmap_by_trialtype(points, y_col, *, y_label, title, trial_types,
                                     by_polarity=True, by_waveform=False,
                                     mode=DEFAULT_HEATMAP_MODE,
                                     bandwidth=DEFAULT_HEATMAP_BW,
                                     gridsize=DEFAULT_HEATMAP_GRID,
                                     density_floor=DEFAULT_HEATMAP_DENSITY_FLOOR,
                                     show_points=True, point_noun='spec',
                                     x_col=X_COLUMN, x_label=X_LABEL, output_path=None):
    """Smoothed-effect heatmap version of plot_metric_vs_current_by_trialtype:
    columns = trial types, rows = every present combination of polarity (by_polarity)
    × waveform (by_waveform). Each panel is the Gaussian-smoothed local-mean effect
    over (x_col, y_col)."""
    tts = [tt for tt in trial_types if (points['trial_type'] == tt).any()]
    if not tts:
        print("No trial types with points to plot.")
        return None
    row_cols = _resolve_row_cols(points, by_polarity, by_waveform)
    groups, row_cols = _row_groups(points, row_cols)
    ncols, nrows = len(tts), len(groups)
    fig, axes = plt.subplots(nrows, ncols, figsize=(5.2 * ncols, 4.4 * nrows),
                             squeeze=False, constrained_layout=True)
    vmax = _effect_vmax(points)
    # Shared grid extent + axis limits across every panel.
    xrange = _axis_limits(points[x_col])
    yrange = _axis_limits(points[y_col])

    mesh_ref = None
    for r, group in enumerate(groups):
        for c, tt in enumerate(tts):
            ax = axes[r][c]
            sub = _filter_rows(points[points['trial_type'] == tt], group)
            mesh = _draw_effect_heatmap(
                ax, sub, y_col, vmax=vmax, bandwidth=bandwidth, gridsize=gridsize,
                mode=mode, density_floor=density_floor, show_points=show_points,
                xrange=xrange, yrange=yrange, x_col=x_col)
            if mesh is not None:
                mesh_ref = mesh
            lines = []
            if r == 0:
                lines.append(tt)
            if row_cols:
                lines.append(_row_label(group, row_cols))
            n_here = int(sub[[x_col, y_col, 'effect_size']].dropna().shape[0])
            lines.append(f"n={n_here} {point_noun}s")
            ax.set_title("\n".join(lines), fontsize=10)
            if r == nrows - 1:
                ax.set_xlabel(x_label, fontsize=9)
            if c == 0:
                ax.set_ylabel(y_label, fontsize=10)

    if mesh_ref is not None:
        cbar = fig.colorbar(mesh_ref, ax=axes.ravel().tolist(), shrink=0.6, pad=0.02)
        lbl = ('local mean estim effect (ON − OFF %)' if mode == 'mean'
               else 'summed effect (splat)')
        cbar.set_label(f"{lbl}  — red = positive, blue = negative", fontsize=10)

    fig.suptitle(f"{title} — Gaussian-smoothed effect field"
                 f"{'; rows = ' + ' × '.join(row_cols) if row_cols else ''}",
                 fontsize=14, fontweight='bold')
    if output_path:
        os.makedirs(os.path.dirname(output_path), exist_ok=True)
        fig.savefig(output_path, dpi=150, bbox_inches='tight')
        fig.savefig(output_path.rsplit('.', 1)[0] + '.svg', bbox_inches='tight')
        print(f"Saved effect heatmap to {output_path}")
    plt.show()
    return fig


def plot_effect_heatmap_grid(pts, *, scales, threshold, trial_type='',
                             point_noun='spec', mode=DEFAULT_HEATMAP_MODE,
                             bandwidth=DEFAULT_HEATMAP_BW,
                             gridsize=DEFAULT_HEATMAP_GRID,
                             density_floor=DEFAULT_HEATMAP_DENSITY_FLOOR,
                             show_points=True, xrange=None, ylim_by_family=None,
                             vmax=None, output_path=None):
    """Smoothed-effect heatmap version of the tuning grid (rows = mean/max/area,
    cols = probe scale) for one already-filtered subset (e.g. one trial_type ×
    polarity). Each panel smooths the effect over (current_per_second, metric).
    xrange / ylim_by_family / vmax fix the shared frame across separate figures;
    if None they are computed from this subset."""
    scale_items = sorted(scales.items(), key=lambda kv: kv[1])
    nrows, ncols = len(FAMILIES), len(scale_items)
    fig, axes = plt.subplots(nrows, ncols, figsize=(4.6 * ncols, 4.0 * nrows),
                             squeeze=False, constrained_layout=True)
    if vmax is None:
        vmax = _effect_vmax(pts)
    if xrange is None:
        xrange = _axis_limits(pts[X_COLUMN]) if X_COLUMN in pts.columns else None
    if ylim_by_family is None:
        ylim_by_family = _family_ylims(pts, scales)

    mesh_ref = None
    for r, family in enumerate(FAMILIES):
        for c, (scale_label, n) in enumerate(scale_items):
            ax = axes[r][c]
            mesh = _draw_effect_heatmap(
                ax, pts, _metric_col(family, n), vmax=vmax, bandwidth=bandwidth,
                gridsize=gridsize, mode=mode, density_floor=density_floor,
                show_points=show_points, xrange=xrange,
                yrange=(ylim_by_family or {}).get(family))
            if mesh is not None:
                mesh_ref = mesh
            if r == 0:
                ax.set_title(scale_label, fontsize=10)
            if r == nrows - 1:
                ax.set_xlabel(X_LABEL, fontsize=9)
            if c == 0:
                ylab = FAMILY_LABELS[family]
                if family == FAMILY_AREA:
                    ylab += f" (ρ>{threshold:g})"
                ax.set_ylabel(ylab, fontsize=10)

    if mesh_ref is not None:
        cbar = fig.colorbar(mesh_ref, ax=axes.ravel().tolist(), shrink=0.6, pad=0.02)
        lbl = ('local mean estim effect (ON − OFF %)' if mode == 'mean'
               else 'summed effect (splat)')
        cbar.set_label(f"{lbl}  — red = positive, blue = negative", fontsize=10)

    fig.suptitle(f"Effect structure over current spread × tuning — smoothed field"
                 f"{('  [' + str(trial_type) + ']') if trial_type else ''}",
                 fontsize=13, fontweight='bold')
    if output_path:
        os.makedirs(os.path.dirname(output_path), exist_ok=True)
        fig.savefig(output_path, dpi=150, bbox_inches='tight')
        fig.savefig(output_path.rsplit('.', 1)[0] + '.svg', bbox_inches='tight')
        print(f"Saved effect heatmap grid to {output_path}")
    plt.show()
    return fig


def run_half_distance_effect_heatmap(trial_types=None, *, start_session_id=None,
                                     exclude_session_ids=None,
                                     effect_metric=COMPARISON_METRIC,
                                     base_required_conditions=None,
                                     exclude_other_estim=True,
                                     min_on_trials=COMPARISON_MIN_ON_TRIALS,
                                     far_fraction=DEFAULT_FAR_FRACTION,
                                     near_bins=DEFAULT_NEAR_BINS,
                                     bin_agg=DEFAULT_BIN_AGG, smoothing=DEFAULT_SMOOTHING,
                                     aggregate_by='spec', by_polarity=True,
                                     mode=DEFAULT_HEATMAP_MODE, bandwidth=DEFAULT_HEATMAP_BW,
                                     save_dir=None, cluster_size_metric=None):
    """Gaussian-smoothed effect heatmap over (current spread, cluster size — the
    correlation half-distance by default), faceted by trial type × polarity. Returns
    (df, points_df)."""
    if trial_types is None:
        trial_types = _discover_trial_types(start_session_id, exclude_session_ids)
    df = build_current_spread_halfdist_table(
        trial_types, start_session_id=start_session_id,
        exclude_session_ids=exclude_session_ids, effect_metric=effect_metric,
        base_required_conditions=base_required_conditions,
        exclude_other_estim=exclude_other_estim, min_on_trials=min_on_trials,
        far_fraction=far_fraction, near_bins=near_bins,
        bin_agg=bin_agg, smoothing=smoothing, cluster_size_metric=cluster_size_metric)
    if len(df) == 0:
        print("Nothing to plot.")
        return df, pd.DataFrame()
    points = build_points(df, [HALFDIST_COL], aggregate_by)
    out_path = (os.path.join(save_dir, f"corr_half_distance_heatmap_vs_{_slug(X_COLUMN)}"
                                       f"{_size_file_tag(cluster_size_metric)}.png")
                if save_dir else None)
    plot_effect_heatmap_by_trialtype(
        points, HALFDIST_COL, y_label=_size_label(cluster_size_metric),
        title='Effect structure: current spread × correlation spread',
        trial_types=trial_types, by_polarity=by_polarity, mode=mode,
        bandwidth=bandwidth, point_noun=aggregate_by, output_path=out_path)
    return df, points


def run_tuning_effect_heatmap(trial_types=None, *, start_session_id=None,
                              exclude_session_ids=None,
                              effect_metric=COMPARISON_METRIC,
                              base_required_conditions=None,
                              scales=DEFAULT_SCALES, threshold=DEFAULT_HIGH_CORR_THRESHOLD,
                              exclude_other_estim=True,
                              min_on_trials=COMPARISON_MIN_ON_TRIALS,
                              aggregate_by='spec', by_polarity=True,
                              mode=DEFAULT_HEATMAP_MODE, bandwidth=DEFAULT_HEATMAP_BW,
                              save_dir=None):
    """Gaussian-smoothed effect heatmap version of the tuning grid, one figure per
    (trial_type, polarity). Returns (per_spec_df, points_df)."""
    if trial_types is None:
        trial_types = _discover_trial_types(start_session_id, exclude_session_ids)
    df, metric_cols = build_current_spread_tuning_table(
        trial_types, start_session_id=start_session_id,
        exclude_session_ids=exclude_session_ids, effect_metric=effect_metric,
        base_required_conditions=base_required_conditions, scales=scales,
        threshold=threshold, exclude_other_estim=exclude_other_estim,
        min_on_trials=min_on_trials)
    if len(df) == 0:
        print("Nothing to plot.")
        return df, pd.DataFrame()
    points = build_points(df, metric_cols, aggregate_by)
    # Shared frame across every (trial_type, polarity) figure.
    xrange = _axis_limits(points[X_COLUMN])
    ylim_by_family = _family_ylims(points, scales)
    vmax = _effect_vmax(points)
    polarities = (_present_polarities(points)
                  if (by_polarity and points['polarity'].notna().any()) else [None])
    for tt in trial_types:
        for pol in polarities:
            pts_tt = points[points['trial_type'] == tt]
            if pol is not None:
                pts_tt = pts_tt[pts_tt['polarity'] == pol]
            if len(pts_tt) == 0:
                continue
            tag = tt + (f"  [{_pol_short(pol)}]" if pol is not None else "")
            fname = f"tuning_heatmap_vs_{_slug(X_COLUMN)}_{_slug(tt)}" + \
                    (f"_{_pol_short(pol)}" if pol is not None else "") + ".png"
            out_path = os.path.join(save_dir, fname) if save_dir else None
            plot_effect_heatmap_grid(
                pts_tt, scales=scales, threshold=threshold, trial_type=tag,
                point_noun=aggregate_by, mode=mode, bandwidth=bandwidth,
                xrange=xrange, ylim_by_family=ylim_by_family, vmax=vmax,
                output_path=out_path)
    return df, points


def main_half_distance_heatmap():
    """Gaussian-smoothed effect heatmap over current spread × correlation
    half-distance (companion to main_half_distance). Uses the COMPARISON_* config."""
    run_half_distance_effect_heatmap(
        trial_types=(COMPARISON_TRIAL_TYPES or None),
        start_session_id=COMPARISON_START_SESSION_ID,
        exclude_session_ids=COMPARISON_EXCLUDE_SESSION_IDS,
        effect_metric=COMPARISON_METRIC,
        base_required_conditions=COMPARISON_REQUIRED_CONDITIONS or None,
        exclude_other_estim=True,
        min_on_trials=COMPARISON_MIN_ON_TRIALS,
        aggregate_by='spec',
        save_dir=COMPARISON_SAVE_DIR,
    )


def main_tuning_heatmap():
    """Gaussian-smoothed effect heatmap version of the tuning grid (companion to
    main). Uses the COMPARISON_* config."""
    run_tuning_effect_heatmap(
        trial_types=(COMPARISON_TRIAL_TYPES or None),
        start_session_id=COMPARISON_START_SESSION_ID,
        exclude_session_ids=COMPARISON_EXCLUDE_SESSION_IDS,
        effect_metric=COMPARISON_METRIC,
        base_required_conditions=COMPARISON_REQUIRED_CONDITIONS or None,
        scales=DEFAULT_SCALES,
        threshold=DEFAULT_HIGH_CORR_THRESHOLD,
        exclude_other_estim=True,
        min_on_trials=COMPARISON_MIN_ON_TRIALS,
        aggregate_by='spec',
        save_dir=COMPARISON_SAVE_DIR,
    )


# ---------------------------------------------------------------------------
# Tuning-region symmetry: is the estim locus CENTERED in a correlated region?
#
# On the linear probe each non-estim channel c sits at a signed distance d = y_c −
# y0 from the estim locus (y0 = mean probe position of the spec's active channels)
# and has a correlation rho to that locus. If the correlated tissue is centred on
# the locus, the correlation "mass" is balanced above/below (offset ≈ 0); if the
# locus sits at the edge of a patch, the mass is skewed to one side.
#
# Metric = correlation-weighted CENTROID OFFSET, soft-scaled by the spec's own
# correlation half-distance and corrected for probe geometry:
#     w_c = max(rho_c, 0) · exp(−½ (d / λ)²),   λ = corr half-distance
#     offset_obs  = Σ w_c d_c / Σ w_c
#     offset_geom = Σ g_c d_c / Σ g_c           (g_c = the Gaussian alone)
#     offset      = offset_obs − offset_geom    (µm; 0 = centred)
# Subtracting offset_geom removes the skew that comes purely from the probe edge
# truncating one side (a channel near the tip has no neighbours above it), so what
# remains is tuning-driven asymmetry. Positive = correlated mass skewed toward
# increasing probe-y. Undefined (None) when half-distance is undefined or one side
# has no correlated channels within the window.
# ---------------------------------------------------------------------------

SYM_COL = 'corr_sym_offset_um'
DEFAULT_SYM_GEOMETRY_CORRECT = True   # subtract the probe-geometry baseline skew
DEFAULT_SYM_MIN_SIDE = 1              # min contributing channels required per side


def _symmetry_offset_for_spec(corr_metric, estim_channels, channels_with_data, coords,
                              half_distance, *, exclude_other_estim=True,
                              geometry_correct=DEFAULT_SYM_GEOMETRY_CORRECT,
                              min_side_channels=DEFAULT_SYM_MIN_SIDE):
    """Geometry-corrected, Gaussian-weighted correlation-centroid offset (µm) of the
    correlated region about the estim locus, or None if undefined."""
    if half_distance is None or half_distance <= 0:
        return None
    est_present = [e for e in estim_channels if e in channels_with_data]
    if not est_present:
        return None
    y0 = float(np.mean([coords[e][1] for e in est_present]))
    exclude = set(estim_channels) if exclude_other_estim else set()
    est_set = set(est_present)
    lam = float(half_distance)

    ds, ws, gs = [], [], []
    up = down = 0
    for c in channels_with_data:
        if c in exclude or c in est_set:
            continue
        rhos = [corr_metric.pair_similarity(channel_to_str(e), channel_to_str(c))
                for e in est_present]
        rhos = [r for r in rhos if r is not None and np.isfinite(r)]
        if not rhos:
            continue
        rho = float(np.mean(rhos))
        d = float(coords[c][1]) - y0
        g = float(np.exp(-0.5 * (d / lam) ** 2))
        ds.append(d)
        gs.append(g)
        ws.append(max(rho, 0.0) * g)
        if d > 0:
            up += 1
        elif d < 0:
            down += 1
    if up < min_side_channels or down < min_side_channels:
        return None
    ds = np.asarray(ds)
    ws = np.asarray(ws)
    gs = np.asarray(gs)
    if ws.sum() <= 0:
        return None
    offset = float((ws * ds).sum() / ws.sum())
    if geometry_correct and gs.sum() > 0:
        offset -= float((gs * ds).sum() / gs.sum())
    return offset


def compute_session_symmetry(session_id, *, exclude_other_estim=True,
                             far_fraction=DEFAULT_FAR_FRACTION,
                             near_bins=DEFAULT_NEAR_BINS, bin_agg=DEFAULT_BIN_AGG,
                             smoothing=DEFAULT_SMOOTHING,
                             geometry_correct=DEFAULT_SYM_GEOMETRY_CORRECT,
                             min_side_channels=DEFAULT_SYM_MIN_SIDE,
                             cluster_size_metric=None):
    """{estim_spec_id: {HALFDIST_COL, SYM_COL}} for one session. HALFDIST_COL holds the
    cluster size (cluster_size_metric; None = the shared config's metric). The half-distance
    sets the Gaussian scale λ for the symmetry offset, so both are computed here."""
    metrics, channels_with_data, coords = prepare_session_metrics(session_id)
    if metrics is None:
        return {}
    corr_metric = next((m for m in metrics if m.name == CORR_METRIC_NAME), None)
    if corr_metric is None:
        print(f"  {session_id}: no '{CORR_METRIC_NAME}' metric available; skipping")
        return {}
    pitch = _probe_pitch(coords)
    size_metric = _size_metric(cluster_size_metric, far_fraction=far_fraction,
                               near_bins=near_bins, bin_agg=bin_agg, smoothing=smoothing)
    estim_by_spec = fetch_active_estim_channels_by_spec(session_id)
    out = {}
    for spec_id, estim_channels in estim_by_spec.items():
        hd = size_metric.compute_for_spec(
            corr_metric, estim_channels, channels_with_data, coords, pitch=pitch,
            exclude_other_estim=exclude_other_estim)
        sym = _symmetry_offset_for_spec(
            corr_metric, estim_channels, channels_with_data, coords, hd,
            exclude_other_estim=exclude_other_estim,
            geometry_correct=geometry_correct, min_side_channels=min_side_channels)
        out[int(spec_id)] = {HALFDIST_COL: hd, SYM_COL: sym}
    return out


def build_current_spread_symmetry_table(trial_types, *, start_session_id=None,
                                        exclude_session_ids=None,
                                        effect_metric=COMPARISON_METRIC,
                                        base_required_conditions=None,
                                        exclude_other_estim=True,
                                        min_on_trials=COMPARISON_MIN_ON_TRIALS,
                                        far_fraction=DEFAULT_FAR_FRACTION,
                                        near_bins=DEFAULT_NEAR_BINS,
                                        bin_agg=DEFAULT_BIN_AGG,
                                        smoothing=DEFAULT_SMOOTHING,
                                        geometry_correct=DEFAULT_SYM_GEOMETRY_CORRECT,
                                        min_side_channels=DEFAULT_SYM_MIN_SIDE,
                                        cluster_size_metric=None):
    """Per-(session, estim_spec, trial_type) table with current, effect, the cluster
    size (corr half-distance by default), and the symmetry offset. Returns the
    DataFrame."""
    frames = []
    for tt in trial_types:
        rc = _rc_for_trial_type(base_required_conditions, tt)
        print(f"\n--- current/spec membership for trial_type={tt!r} ---")
        df_tt = _effect_and_current_table(
            start_session_id=start_session_id, exclude_session_ids=exclude_session_ids,
            metric=effect_metric, required_conditions=rc)
        if len(df_tt) == 0:
            print(f"  (no specs for trial_type={tt!r})")
            continue
        df_tt = df_tt[df_tt['n_on'] >= min_on_trials].copy()
        df_tt['trial_type'] = tt
        frames.append(df_tt)
    if not frames:
        return pd.DataFrame()
    df = pd.concat(frames, ignore_index=True)
    _attach_estim_metrics(df)

    by_session = {}
    for sid in sorted(df['session_id'].unique().tolist()):
        print(f"\n=== tuning-region symmetry for session {sid} ===")
        by_session[sid] = compute_session_symmetry(
            sid, exclude_other_estim=exclude_other_estim, far_fraction=far_fraction,
            near_bins=near_bins, bin_agg=bin_agg, smoothing=smoothing,
            geometry_correct=geometry_correct, min_side_channels=min_side_channels,
            cluster_size_metric=cluster_size_metric)

    for col in (HALFDIST_COL, SYM_COL):
        df[col] = [
            (by_session.get(s, {}).get(int(spec), {}) or {}).get(col)
            for s, spec in zip(df['session_id'], df['estim_spec_id'])]
    n_scored = df[SYM_COL].notna().sum()
    print(f"\nBuilt symmetry table: {len(df)} specs across "
          f"{df['session_id'].nunique()} sessions; {n_scored} have a symmetry offset")
    return df


def run_symmetry_vs_current(trial_types=None, *, start_session_id=None,
                            exclude_session_ids=None, effect_metric=COMPARISON_METRIC,
                            base_required_conditions=None, exclude_other_estim=True,
                            min_on_trials=COMPARISON_MIN_ON_TRIALS,
                            aggregate_by='spec', by_polarity=True,
                            heatmap=False, mode=DEFAULT_HEATMAP_MODE,
                            bandwidth=DEFAULT_HEATMAP_BW, save_dir=None):
    """Tuning-region symmetry offset vs current, faceted by trial type × polarity.
    heatmap=False draws the effect-coloured scatter; True draws the Gaussian-smoothed
    effect field. Returns (df, points_df)."""
    if trial_types is None:
        trial_types = _discover_trial_types(start_session_id, exclude_session_ids)
    print(f"[config] TUNING SYMMETRY vs CURRENT  trial_types={trial_types}  "
          f"effect_metric={effect_metric}  min_on={min_on_trials}  point={aggregate_by}  "
          f"by_polarity={by_polarity}  heatmap={heatmap}")
    df = build_current_spread_symmetry_table(
        trial_types, start_session_id=start_session_id,
        exclude_session_ids=exclude_session_ids, effect_metric=effect_metric,
        base_required_conditions=base_required_conditions,
        exclude_other_estim=exclude_other_estim, min_on_trials=min_on_trials)
    if len(df) == 0:
        print("Nothing to plot.")
        return df, pd.DataFrame()
    points = build_points(df, [SYM_COL, HALFDIST_COL], aggregate_by)
    y_label = 'corr symmetry offset (µm)  — 0 = centred'
    title = 'Tuning-region symmetry (centroid offset) vs current'
    kind = 'heatmap' if heatmap else 'scatter'
    out_path = (os.path.join(save_dir, f"tuning_symmetry_{kind}_vs_{_slug(X_COLUMN)}"
                                       f"{_size_file_tag()}.png")
                if save_dir else None)
    if heatmap:
        plot_effect_heatmap_by_trialtype(
            points, SYM_COL, y_label=y_label, title=title, trial_types=trial_types,
            by_polarity=by_polarity, mode=mode, bandwidth=bandwidth,
            point_noun=aggregate_by, output_path=out_path)
    else:
        plot_metric_vs_current_by_trialtype(
            points, SYM_COL, y_label=y_label, title=title, trial_types=trial_types,
            by_polarity=by_polarity, point_noun=aggregate_by, output_path=out_path)
    return df, points


def main_symmetry():
    """Tuning-region symmetry offset vs current (effect-coloured scatter), faceted
    by trial type × polarity. Uses the shared COMPARISON_* config."""
    run_symmetry_vs_current(
        trial_types=(COMPARISON_TRIAL_TYPES or None),
        start_session_id=COMPARISON_START_SESSION_ID,
        exclude_session_ids=COMPARISON_EXCLUDE_SESSION_IDS,
        effect_metric=COMPARISON_METRIC,
        base_required_conditions=COMPARISON_REQUIRED_CONDITIONS or None,
        exclude_other_estim=True,
        min_on_trials=COMPARISON_MIN_ON_TRIALS,
        aggregate_by='spec',
        heatmap=False,
        save_dir=COMPARISON_SAVE_DIR,
    )


def main_symmetry_heatmap():
    """Gaussian-smoothed effect field over current × tuning-region symmetry offset.
    Uses the shared COMPARISON_* config."""
    run_symmetry_vs_current(
        trial_types=(COMPARISON_TRIAL_TYPES or None),
        start_session_id=COMPARISON_START_SESSION_ID,
        exclude_session_ids=COMPARISON_EXCLUDE_SESSION_IDS,
        effect_metric=COMPARISON_METRIC,
        base_required_conditions=COMPARISON_REQUIRED_CONDITIONS or None,
        exclude_other_estim=True,
        min_on_trials=COMPARISON_MIN_ON_TRIALS,
        aggregate_by='spec',
        heatmap=True,
        save_dir=COMPARISON_SAVE_DIR,
    )


# ---------------------------------------------------------------------------
# Correlation strength WITHIN the half-distance: how high is the correlation in
# the region we call "correlated"?
#
# Half-distance says how FAR correlation reaches; this says how STRONG it is
# inside that reach. For each spec we take the (median) rho over channels within
# its own corr half-distance radius of the estim site. A region can be
# wide-but-weak or narrow-but-strong, so this disentangles the two.
# ---------------------------------------------------------------------------

CORRINHALF_COL = 'corr_in_half_distance'


def _mean_corr_within_for_spec(corr_metric, estim_channels, channels_with_data,
                               coords, radius, *, exclude_other_estim=True,
                               agg=DEFAULT_BIN_AGG):
    """(median/mean) rho over channels within `radius` µm of the spec's estim
    channels, or None. `radius` is the spec's corr half-distance."""
    if radius is None or radius <= 0:
        return None
    est_present = [e for e in estim_channels if e in channels_with_data]
    if not est_present:
        return None
    exclude = set(estim_channels) if exclude_other_estim else set()
    est_set = set(est_present)
    vals = []
    for e in est_present:
        e_str = channel_to_str(e)
        e_xy = coords[e]
        for c in channels_with_data:
            if c in exclude or c in est_set:
                continue
            if float(np.linalg.norm(coords[c] - e_xy)) > radius:
                continue
            r = corr_metric.pair_similarity(e_str, channel_to_str(c))
            if r is not None and np.isfinite(r):
                vals.append(float(r))
    if not vals:
        return None
    return float(np.median(vals) if agg == 'median' else np.mean(vals))


def compute_session_corr_in_half_distance(session_id, *, exclude_other_estim=True,
                                          far_fraction=DEFAULT_FAR_FRACTION,
                                          near_bins=DEFAULT_NEAR_BINS,
                                          bin_agg=DEFAULT_BIN_AGG,
                                          smoothing=DEFAULT_SMOOTHING,
                                          cluster_size_metric=None):
    """{estim_spec_id: {HALFDIST_COL, CORRINHALF_COL}} for one session. HALFDIST_COL
    holds the cluster size (cluster_size_metric; None = the shared config's metric). The
    half-distance sets the radius, so both are computed in one pass."""
    metrics, channels_with_data, coords = prepare_session_metrics(session_id)
    if metrics is None:
        return {}
    corr_metric = next((m for m in metrics if m.name == CORR_METRIC_NAME), None)
    if corr_metric is None:
        print(f"  {session_id}: no '{CORR_METRIC_NAME}' metric available; skipping")
        return {}
    pitch = _probe_pitch(coords)
    size_metric = _size_metric(cluster_size_metric, far_fraction=far_fraction,
                               near_bins=near_bins, bin_agg=bin_agg, smoothing=smoothing)
    estim_by_spec = fetch_active_estim_channels_by_spec(session_id)
    out = {}
    for spec_id, estim_channels in estim_by_spec.items():
        hd = size_metric.compute_for_spec(
            corr_metric, estim_channels, channels_with_data, coords, pitch=pitch,
            exclude_other_estim=exclude_other_estim)
        ch = _mean_corr_within_for_spec(
            corr_metric, estim_channels, channels_with_data, coords, hd,
            exclude_other_estim=exclude_other_estim, agg=bin_agg)
        out[int(spec_id)] = {HALFDIST_COL: hd, CORRINHALF_COL: ch}
    return out


def build_current_spread_corrinhalf_table(trial_types, *, start_session_id=None,
                                          exclude_session_ids=None,
                                          effect_metric=COMPARISON_METRIC,
                                          base_required_conditions=None,
                                          exclude_other_estim=True,
                                          min_on_trials=COMPARISON_MIN_ON_TRIALS,
                                          far_fraction=DEFAULT_FAR_FRACTION,
                                          near_bins=DEFAULT_NEAR_BINS,
                                          bin_agg=DEFAULT_BIN_AGG,
                                          smoothing=DEFAULT_SMOOTHING,
                                          cluster_size_metric=None):
    """Per-(session, estim_spec, trial_type) table with current, effect, the corr
    half-distance, and the correlation strength within it. Returns the DataFrame."""
    frames = []
    for tt in trial_types:
        rc = _rc_for_trial_type(base_required_conditions, tt)
        print(f"\n--- current/spec membership for trial_type={tt!r} ---")
        df_tt = _effect_and_current_table(
            start_session_id=start_session_id, exclude_session_ids=exclude_session_ids,
            metric=effect_metric, required_conditions=rc)
        if len(df_tt) == 0:
            print(f"  (no specs for trial_type={tt!r})")
            continue
        df_tt = df_tt[df_tt['n_on'] >= min_on_trials].copy()
        df_tt['trial_type'] = tt
        frames.append(df_tt)
    if not frames:
        return pd.DataFrame()
    df = pd.concat(frames, ignore_index=True)
    _attach_estim_metrics(df)

    by_session = {}
    for sid in sorted(df['session_id'].unique().tolist()):
        print(f"\n=== corr-within-half-distance for session {sid} ===")
        by_session[sid] = compute_session_corr_in_half_distance(
            sid, exclude_other_estim=exclude_other_estim, far_fraction=far_fraction,
            near_bins=near_bins, bin_agg=bin_agg, smoothing=smoothing,
            cluster_size_metric=cluster_size_metric)

    for col in (HALFDIST_COL, CORRINHALF_COL):
        df[col] = [
            (by_session.get(s, {}).get(int(spec), {}) or {}).get(col)
            for s, spec in zip(df['session_id'], df['estim_spec_id'])]
    n_scored = df[CORRINHALF_COL].notna().sum()
    print(f"\nBuilt corr-in-half-distance table: {len(df)} specs across "
          f"{df['session_id'].nunique()} sessions; {n_scored} scored")
    return df


def run_corr_in_half_distance(trial_types=None, *, start_session_id=None,
                              exclude_session_ids=None, effect_metric=COMPARISON_METRIC,
                              base_required_conditions=None, exclude_other_estim=True,
                              min_on_trials=COMPARISON_MIN_ON_TRIALS,
                              aggregate_by='spec', by_polarity=True,
                              heatmap=False, mode=DEFAULT_HEATMAP_MODE,
                              bandwidth=DEFAULT_HEATMAP_BW, save_dir=None):
    """Correlation strength within the half-distance vs current, faceted by trial
    type × polarity. heatmap=False -> effect-coloured scatter; True -> smoothed
    effect field. Returns (df, points_df)."""
    if trial_types is None:
        trial_types = _discover_trial_types(start_session_id, exclude_session_ids)
    print(f"[config] CORR-IN-HALF-DISTANCE vs CURRENT  trial_types={trial_types}  "
          f"effect_metric={effect_metric}  min_on={min_on_trials}  point={aggregate_by}  "
          f"by_polarity={by_polarity}  heatmap={heatmap}")
    df = build_current_spread_corrinhalf_table(
        trial_types, start_session_id=start_session_id,
        exclude_session_ids=exclude_session_ids, effect_metric=effect_metric,
        base_required_conditions=base_required_conditions,
        exclude_other_estim=exclude_other_estim, min_on_trials=min_on_trials)
    if len(df) == 0:
        print("Nothing to plot.")
        return df, pd.DataFrame()
    points = build_points(df, [CORRINHALF_COL, HALFDIST_COL], aggregate_by)
    y_label = 'mean corr within half-distance'
    title = 'Correlation strength within its half-distance vs current'
    kind = 'heatmap' if heatmap else 'scatter'
    out_path = (os.path.join(save_dir, f"corr_in_halfdist_{kind}_vs_{_slug(X_COLUMN)}"
                                       f"{_size_file_tag()}.png")
                if save_dir else None)
    if heatmap:
        plot_effect_heatmap_by_trialtype(
            points, CORRINHALF_COL, y_label=y_label, title=title,
            trial_types=trial_types, by_polarity=by_polarity, mode=mode,
            bandwidth=bandwidth, point_noun=aggregate_by, output_path=out_path)
    else:
        plot_metric_vs_current_by_trialtype(
            points, CORRINHALF_COL, y_label=y_label, title=title,
            trial_types=trial_types, by_polarity=by_polarity,
            point_noun=aggregate_by, output_path=out_path)
    return df, points


def main_corr_in_half_distance():
    """Correlation strength within its half-distance vs current (effect-coloured
    scatter). Uses the shared COMPARISON_* config."""
    run_corr_in_half_distance(
        trial_types=(COMPARISON_TRIAL_TYPES or None),
        start_session_id=COMPARISON_START_SESSION_ID,
        exclude_session_ids=COMPARISON_EXCLUDE_SESSION_IDS,
        effect_metric=COMPARISON_METRIC,
        base_required_conditions=COMPARISON_REQUIRED_CONDITIONS or None,
        exclude_other_estim=True, min_on_trials=COMPARISON_MIN_ON_TRIALS,
        aggregate_by='spec', heatmap=False, save_dir=COMPARISON_SAVE_DIR,
    )


def main_corr_in_half_distance_heatmap():
    """Gaussian-smoothed effect field over current × correlation-within-half-distance.
    Uses the shared COMPARISON_* config."""
    run_corr_in_half_distance(
        trial_types=(COMPARISON_TRIAL_TYPES or None),
        start_session_id=COMPARISON_START_SESSION_ID,
        exclude_session_ids=COMPARISON_EXCLUDE_SESSION_IDS,
        effect_metric=COMPARISON_METRIC,
        base_required_conditions=COMPARISON_REQUIRED_CONDITIONS or None,
        exclude_other_estim=True, min_on_trials=COMPARISON_MIN_ON_TRIALS,
        aggregate_by='spec', heatmap=True, save_dir=COMPARISON_SAVE_DIR,
    )


# ===========================================================================
# Unified single-Y spec metrics — ONE place to choose the Y-axis metric(s).
#
# To plot a different Y metric: edit Y_METRIC_SELECTION below (or pass y_metrics=
# to run_spec_metrics). Every selected metric is built from one shared table and
# saved to its OWN file ("<key>_<scatter|heatmap>_vs_<xmetric>.png"), so listing
# several generates several figures in one run without overwriting.
# ===========================================================================

# key -> (dataframe column, y-axis label). Add a row to expose a new single-Y metric.
Y_METRICS = {
    'half_distance': (HALFDIST_COL, 'corr half-distance (µm)'),
    'corr_in_half': (CORRINHALF_COL, 'mean corr within half-distance'),
    'symmetry': (SYM_COL, 'corr symmetry offset (µm)  — 0 = centred'),
}
_Y_METRIC_TITLES = {
    'half_distance': 'How far high correlation spreads vs current',
    'corr_in_half': 'Correlation strength within its half-distance vs current',
    'symmetry': 'Tuning-region symmetry (centroid offset) vs current',
}
# Which Y metric(s) to plot. Each is saved to its own file.
Y_METRIC_SELECTION = ('half_distance', 'corr_in_half', 'symmetry')


def compute_session_spec_metrics(session_id, *, exclude_other_estim=True,
                                 far_fraction=DEFAULT_FAR_FRACTION,
                                 near_bins=DEFAULT_NEAR_BINS, bin_agg=DEFAULT_BIN_AGG,
                                 smoothing=DEFAULT_SMOOTHING,
                                 geometry_correct=DEFAULT_SYM_GEOMETRY_CORRECT,
                                 min_side_channels=DEFAULT_SYM_MIN_SIDE,
                                 cluster_size_metric=None):
    """{estim_spec_id: {HALFDIST_COL, SYM_COL, CORRINHALF_COL}} for one session —
    HALFDIST_COL holds the cluster size (cluster_size_metric; None = the shared
    config's metric), which also sets the symmetry scale and corr-in-half radius —
    every single-Y spec metric in one pass (they share the correlation matrix and
    the half-distance, so computing them together is far cheaper than separately)."""
    metrics, channels_with_data, coords = prepare_session_metrics(session_id)
    if metrics is None:
        return {}
    corr_metric = next((m for m in metrics if m.name == CORR_METRIC_NAME), None)
    if corr_metric is None:
        print(f"  {session_id}: no '{CORR_METRIC_NAME}' metric available; skipping")
        return {}
    pitch = _probe_pitch(coords)
    size_metric = _size_metric(cluster_size_metric, far_fraction=far_fraction,
                               near_bins=near_bins, bin_agg=bin_agg, smoothing=smoothing)
    estim_by_spec = fetch_active_estim_channels_by_spec(session_id)
    out = {}
    for spec_id, estim_channels in estim_by_spec.items():
        hd = size_metric.compute_for_spec(
            corr_metric, estim_channels, channels_with_data, coords, pitch=pitch,
            exclude_other_estim=exclude_other_estim)
        sym = _symmetry_offset_for_spec(
            corr_metric, estim_channels, channels_with_data, coords, hd,
            exclude_other_estim=exclude_other_estim,
            geometry_correct=geometry_correct, min_side_channels=min_side_channels)
        cih = _mean_corr_within_for_spec(
            corr_metric, estim_channels, channels_with_data, coords, hd,
            exclude_other_estim=exclude_other_estim, agg=bin_agg)
        out[int(spec_id)] = {HALFDIST_COL: hd, SYM_COL: sym, CORRINHALF_COL: cih}
    return out


def build_spec_metric_table(trial_types, *, start_session_id=None,
                            exclude_session_ids=None, effect_metric=COMPARISON_METRIC,
                            base_required_conditions=None, exclude_other_estim=True,
                            min_on_trials=COMPARISON_MIN_ON_TRIALS,
                            cluster_size_metric=None):
    """Per-(session, estim_spec, trial_type) table with current, effect, and every
    single-Y spec metric (cluster size — corr half-distance by default —, symmetry,
    corr-in-half)."""
    frames = []
    for tt in trial_types:
        rc = _rc_for_trial_type(base_required_conditions, tt)
        print(f"\n--- current/spec membership for trial_type={tt!r} ---")
        df_tt = _effect_and_current_table(
            start_session_id=start_session_id, exclude_session_ids=exclude_session_ids,
            metric=effect_metric, required_conditions=rc)
        if len(df_tt) == 0:
            print(f"  (no specs for trial_type={tt!r})")
            continue
        df_tt = df_tt[df_tt['n_on'] >= min_on_trials].copy()
        df_tt['trial_type'] = tt
        frames.append(df_tt)
    if not frames:
        return pd.DataFrame()
    df = pd.concat(frames, ignore_index=True)
    _attach_estim_metrics(df)

    by_session = {}
    for sid in sorted(df['session_id'].unique().tolist()):
        print(f"\n=== spec metrics for session {sid} ===")
        by_session[sid] = compute_session_spec_metrics(
            sid, exclude_other_estim=exclude_other_estim,
            cluster_size_metric=cluster_size_metric)
    for col in (HALFDIST_COL, SYM_COL, CORRINHALF_COL):
        df[col] = [
            (by_session.get(s, {}).get(int(spec), {}) or {}).get(col)
            for s, spec in zip(df['session_id'], df['estim_spec_id'])]
    return df


def run_spec_metrics(trial_types=None, *, y_metrics=Y_METRIC_SELECTION,
                     x_metrics=(X_METRIC,), heatmap=False,
                     start_session_id=None, exclude_session_ids=None,
                     effect_metric=COMPARISON_METRIC, base_required_conditions=None,
                     exclude_other_estim=True, min_on_trials=COMPARISON_MIN_ON_TRIALS,
                     aggregate_by='spec', by_polarity=True, by_waveform=True,
                     mode=DEFAULT_HEATMAP_MODE, bandwidth=DEFAULT_HEATMAP_BW,
                     save_dir=None):
    """Build the spec-metric table ONCE, then plot every (x_metric, y_metric) combo
    to its own file — scatter, or smoothed effect heatmap when heatmap=True. Rows
    are every present combination of polarity (by_polarity) × waveform
    (by_waveform). x_metrics keys index X_LABELS (e.g. 'total_current_uA',
    'pulse_rate_hz')."""
    if isinstance(y_metrics, str):
        y_metrics = (y_metrics,)
    if isinstance(x_metrics, str):
        x_metrics = (x_metrics,)
    unknown = [k for k in y_metrics if k not in Y_METRICS]
    if unknown:
        raise ValueError(f"unknown y_metrics {unknown}; choose from {list(Y_METRICS)}")
    unknown_x = [k for k in x_metrics if k not in X_LABELS]
    if unknown_x:
        raise ValueError(f"unknown x_metrics {unknown_x}; choose from {list(X_LABELS)}")
    if trial_types is None:
        trial_types = _discover_trial_types(start_session_id, exclude_session_ids)
    print(f"[config] SPEC METRICS  x_metrics={list(x_metrics)}  "
          f"y_metrics={list(y_metrics)}  heatmap={heatmap}  trial_types={trial_types}  "
          f"point={aggregate_by}  by_polarity={by_polarity}  by_waveform={by_waveform}")

    df = build_spec_metric_table(
        trial_types, start_session_id=start_session_id,
        exclude_session_ids=exclude_session_ids, effect_metric=effect_metric,
        base_required_conditions=base_required_conditions,
        exclude_other_estim=exclude_other_estim, min_on_trials=min_on_trials)
    if len(df) == 0:
        print("Nothing to plot.")
        return df, pd.DataFrame()

    cols = [Y_METRICS[k][0] for k in y_metrics]
    points = build_points(df, list(dict.fromkeys(cols + [HALFDIST_COL])), aggregate_by)
    kind = 'heatmap' if heatmap else 'scatter'
    for x_key in x_metrics:
        x_label = X_LABELS.get(x_key, x_key)
        for key in y_metrics:
            col, label = Y_METRICS[key]
            if key == 'half_distance':
                label = _size_label()   # whichever cluster-size metric is configured
            title = _Y_METRIC_TITLES.get(key, label)
            out_path = (os.path.join(save_dir, f"{key}_{kind}_vs_{_slug(x_key)}"
                                                  f"{_size_file_tag()}.png")
                        if save_dir else None)
            print(f"\n### y='{key}' vs x='{x_key}' ({kind}) ###")
            if heatmap:
                plot_effect_heatmap_by_trialtype(
                    points, col, y_label=label, title=title, trial_types=trial_types,
                    by_polarity=by_polarity, by_waveform=by_waveform, mode=mode,
                    bandwidth=bandwidth, point_noun=aggregate_by,
                    x_col=x_key, x_label=x_label, output_path=out_path)
            else:
                plot_metric_vs_current_by_trialtype(
                    points, col, y_label=label, title=title, trial_types=trial_types,
                    by_polarity=by_polarity, by_waveform=by_waveform,
                    point_noun=aggregate_by, x_col=x_key, x_label=x_label,
                    output_path=out_path)
    return df, points


def main_spec_metrics():
    """Scatter (effect-coloured) of each Y metric in Y_METRIC_SELECTION vs current,
    split by trial type × polarity × waveform."""
    run_spec_metrics(
        trial_types=(COMPARISON_TRIAL_TYPES or None), y_metrics=Y_METRIC_SELECTION,
        heatmap=False, start_session_id=COMPARISON_START_SESSION_ID,
        exclude_session_ids=COMPARISON_EXCLUDE_SESSION_IDS, effect_metric=COMPARISON_METRIC,
        base_required_conditions=COMPARISON_REQUIRED_CONDITIONS or None,
        min_on_trials=COMPARISON_MIN_ON_TRIALS, aggregate_by='spec',
        by_polarity=True, by_waveform=True, save_dir=COMPARISON_SAVE_DIR)


def main_spec_metrics_heatmap():
    """Gaussian-smoothed effect field for each Y metric in Y_METRIC_SELECTION,
    split by trial type × polarity × waveform."""
    run_spec_metrics(
        trial_types=(COMPARISON_TRIAL_TYPES or None), y_metrics=Y_METRIC_SELECTION,
        heatmap=True, start_session_id=COMPARISON_START_SESSION_ID,
        exclude_session_ids=COMPARISON_EXCLUDE_SESSION_IDS, effect_metric=COMPARISON_METRIC,
        base_required_conditions=COMPARISON_REQUIRED_CONDITIONS or None,
        min_on_trials=COMPARISON_MIN_ON_TRIALS, aggregate_by='spec',
        by_polarity=True, by_waveform=True, save_dir=COMPARISON_SAVE_DIR)


def main_halfdist_current_vs_frequency(heatmap=True):
    """Y = corr half-distance, one figure for X = total current and one for
    X = pulse rate (frequency), split by trial type × polarity × waveform."""
    run_spec_metrics(
        trial_types=(COMPARISON_TRIAL_TYPES or None), y_metrics=('half_distance',),
        x_metrics=('total_current_uA', 'pulse_rate_hz'), heatmap=heatmap,
        start_session_id=COMPARISON_START_SESSION_ID,
        exclude_session_ids=COMPARISON_EXCLUDE_SESSION_IDS, effect_metric=COMPARISON_METRIC,
        base_required_conditions=COMPARISON_REQUIRED_CONDITIONS or None,
        min_on_trials=COMPARISON_MIN_ON_TRIALS, aggregate_by='spec',
        by_polarity=True, by_waveform=True, save_dir=COMPARISON_SAVE_DIR)


# ===========================================================================
# Estim effect vs ONE current-spread axis — current_per_second, corr half-distance,
# or their RATIO — one point per spec.
#
# The ratio collapses the 2-D (current × half-distance) plane onto one axis: high
# ratio = a lot of current relative to how far tuning reaches (dose concentrated
# in a narrow region); low ratio = little current spread over a wide region.
#
# Two plot families, same grid (rows = anodic / cathodic, cols = trial type, plus
# ALL margins):
#   - smoothed: a 1-D Gaussian-kernel (Nadaraya–Watson) curve through the points,
#     with bootstrap CI and permutation test (plot_smoothed_effect_by_trialtype)
#   - regression: a single-predictor logistic / linear fit
#     (plot_rate_regression_by_trialtype / plot_effect_regression_by_trialtype)
# Y can be the signed effect, P(effect>0), or the per-spec effect z-score. Pick
# which X-axes × plots to draw with EFFECT_X_SELECTION / EFFECT_PLOT_SELECTION
# (bottom of this section) and run main_effect_vs_spread().
# ===========================================================================

RATIO_COL = 'current_per_halfdist'
RATIO_LABEL = 'current_per_second ÷ corr half-distance  ((µA·Hz)/µm)'
# Bandwidth of the 1-D kernel curve drawn through the dots, as a FRACTION of the
# robust spread (~1σ) of the x-axis. Smaller -> wigglier curve hugging local dots;
# larger -> smoother, flatter. Change this ONE number to retune every ratio plot.
DEFAULT_RATIO_BW_FRAC = 0.1
# Fixed x-axis (ratio) limits for the ratio plots, e.g. (0.0, 10.0). Set to None to
# auto-fit to the data's robust (1st–99th percentile) range instead.
RATIO_XLIM = (0.0, 8.0)
# Add marginal "combined" panels: an "ALL trial types" column, an "ALL polarities"
# row, and their combined-across-everything corner. Set False for just the cells.
RATIO_ADD_COMBINED = True
# For the 'rate' (P(effect>0)) figure: overlay a sign-permutation test — shuffle
# effect signs, rebuild the smoothed curve, and draw a SIMULTANEOUS (sup-t) null
# band + a global p-value per panel.
RATIO_RATE_PERM_TEST = True
RATIO_RATE_N_PERM = 10000
# Which NULL the permutation test uses (rate + mean-effect curves):
#   'onoff' — shuffle estim ON/OFF trial labels per spec (precomputed draws). Null =
#             "estim has no effect"; a significant region = a ratio with a RELIABLE
#             effect. This is the design-based null tied to the experiment.
#   'ratio' — permute effect values across ratios. Null = "effect independent of
#             ratio"; tests whether the effect VARIES with ratio (shape only).
RATIO_RATE_NULL_MODE = 'onoff'
# Threshold that counts as "an effect" for the rate figure: the curve is
# P(effect > RATIO_RATE_THRESHOLD). 0 = P(positive effect); 5 or 10 = chance the
# effect exceeds that magnitude (a meaningfully positive effect).
RATIO_RATE_THRESHOLD = 0.0
# Draw the grey permutation NULL band (the "significance shading zone"). The gold
# significant segments and the per-panel p-value are shown regardless; this only
# toggles the shaded null envelope + its dotted mean line.
RATIO_RATE_SHOW_NULL_BAND = False
# Restrict the shuffle to WITHIN each session (controls the session confound but
# needs >= 2 specs/session). False = shuffle signs freely across all specs in the
# panel (more power, but a result can be driven by between-session differences).
RATIO_RATE_PERM_WITHIN_SESSION = False
# Optional bootstrap CI overlay on the 'rate' figure: resample specs WITH
# replacement, rebuild the curve, and draw a pointwise percentile band AROUND the
# observed curve (uncertainty of the estimate — complements the permutation NULL
# band). RATIO_RATE_BOOT_CLUSTER resamples whole sessions instead of specs.
RATIO_RATE_BOOTSTRAP = True
RATIO_RATE_N_BOOT = 2000
RATIO_RATE_BOOT_CLUSTER = False


def _attach_ratio(points, *, x_col='current_per_second', hd_col=HALFDIST_COL,
                  ratio_col=RATIO_COL):
    """Add the current : half-distance ratio column to a points table in place
    (NaN where the half-distance is missing or non-positive)."""
    x = pd.to_numeric(points.get(x_col), errors='coerce').to_numpy(dtype=float)
    hd = pd.to_numeric(points.get(hd_col), errors='coerce').to_numpy(dtype=float)
    with np.errstate(divide='ignore', invalid='ignore'):
        points[ratio_col] = np.where(hd > 0, x / hd, np.nan)
    return points


def _off_axis_mask(x, xlim):
    """Boolean mask of points whose x falls outside a fixed xlim (all False if
    xlim is None)."""
    x = np.asarray(x, dtype=float)
    if not xlim or not len(x):
        return np.zeros(len(x), dtype=bool)
    return (x < xlim[0]) | (x > xlim[1])


def _off_axis_note(x, xlim):
    """Short panel-title note counting points beyond a fixed xlim ('' if none).
    Those points still enter every fit / smoothed curve, so the plot must say so."""
    k = int(_off_axis_mask(x, xlim).sum())
    return f"  ({k} off-axis, shown at edge)" if k else ""


def _draw_off_axis(ax, x, y, xlim, **scatter_kw):
    """Draw points beyond a fixed xlim as ◀ / ▶ pinned to that edge at their true
    y, so specs that pull on the fit are never invisible. scatter_kw colours them
    (e.g. c=, cmap=, vmin=, vmax=) — pass values already masked-aligned to x."""
    x = np.asarray(x, dtype=float)
    y = np.asarray(y, dtype=float)
    if not xlim or not len(x):
        return
    c = scatter_kw.pop('c', None)
    for mask, edge, marker in ((x < xlim[0], xlim[0], '<'), (x > xlim[1], xlim[1], '>')):
        if not mask.any():
            continue
        kw = dict(scatter_kw)
        if c is not None:
            kw['c'] = np.asarray(c)[mask]
        ax.scatter(np.full(int(mask.sum()), edge), y[mask], marker=marker, s=60,
                   edgecolors='black', linewidths=0.5, alpha=0.9, zorder=5,
                   clip_on=False, **kw)


def _clip_to_xlim(x, xlim):
    """x pinned into xlim (for rug ticks), unchanged if xlim is None."""
    return np.clip(x, xlim[0], xlim[1]) if xlim else x


def _robust_limits(series, *, qlo=1, qhi=99, pad=0.05):
    """Percentile-based (lo, hi) limits — robust to a few ratio outliers that would
    otherwise squash the x-axis — or None."""
    v = pd.to_numeric(series, errors='coerce')
    v = v[np.isfinite(v)]
    if len(v) == 0:
        return None
    lo, hi = float(np.percentile(v, qlo)), float(np.percentile(v, qhi))
    if lo == hi:
        d = abs(lo) or 1.0
        return (lo - 0.5 * d, hi + 0.5 * d)
    m = (hi - lo) * pad
    return (lo - m, hi + m)


def _kernel_smooth_1d(x, y, *, gridsize=160, bw_frac=DEFAULT_RATIO_BW_FRAC, xrange=None):
    """1-D Nadaraya–Watson smoothing of y over x with a Gaussian kernel whose
    bandwidth is bw_frac × (robust x-spread). Returns (gx, mean, se) with NaN where
    local support is negligible, or None if < 4 finite points."""
    x = np.asarray(x, dtype=float)
    y = np.asarray(y, dtype=float)
    m = np.isfinite(x) & np.isfinite(y)
    x, y = x[m], y[m]
    if len(x) < 4:
        return None
    spread = (float(np.subtract(*np.percentile(x, [84, 16]))) / 2.0
              or float(np.std(x)) or 1.0)
    h = max(bw_frac * spread, 1e-9)
    lo, hi = (xrange if xrange is not None else (float(x.min()), float(x.max())))
    gx = np.linspace(lo, hi, gridsize)
    d = (gx[:, None] - x[None, :]) / h
    W = np.exp(-0.5 * d * d)
    sw = W.sum(axis=1)
    mean = np.divide((W * y[None, :]).sum(axis=1), sw,
                     out=np.full(gridsize, np.nan), where=sw > 0)
    var = np.divide((W * (y[None, :] - mean[:, None]) ** 2).sum(axis=1), sw,
                    out=np.full(gridsize, np.nan), where=sw > 0)
    neff = np.divide(sw ** 2, (W ** 2).sum(axis=1),
                     out=np.full(gridsize, np.nan), where=sw > 0)
    se = np.sqrt(var / np.clip(neff, 1e-9, None))
    weak = sw < (0.02 * sw.max() if sw.max() > 0 else 0)  # mask ~empty grid regions
    mean[weak] = np.nan
    se[weak] = np.nan
    return gx, mean, se


def _perm_curve_band(x, y, sessions, *, bw_frac, xlim, gridsize=160,
                     n_perm=RATIO_RATE_N_PERM, alpha=0.05, seed=0,
                     within_session=RATIO_RATE_PERM_WITHIN_SESSION, clip01=False,
                     null_draws=None, alternative='two-sided'):
    """Permutation test for a kernel-smoothed curve of y vs ratio (y is per-spec:
    a 0/1 indicator for the rate curve, or the raw/absolute effect for the mean
    curve). Builds a SIMULTANEOUS (sup-t) null envelope from the standardised max
    deviation over the grid — handling the multiple-comparisons-along-x problem.

    Two nulls:
      null_draws is None (default) — RATIO shuffle: permute y among specs (ratios
        fixed). Null = "y independent of ratio" (curve varies with ratio?).
        within_session restricts the shuffle to specs sharing a session.
      null_draws given (n_specs × n_draws) — supplies precomputed null y-values per
        spec (e.g. ON/OFF-label-shuffled effects). Null = "estim has no effect"
        (curve differs from that null at some ratio → reliable effect there).

    alternative='two-sided' flags the curve anywhere OUTSIDE the band (either
    side); 'greater' is one-sided: the statistic is the max standardised deviation
    ABOVE the null mean, and only stretches above the band count (lo is then just
    the null mean). clip01 bounds the band to [0,1] (rate curve). Returns (gx, obs,
    m, lo, hi, sig_mask, p_value, n_var_sess, n_var_specs) or None if not
    identifiable."""
    if alternative not in ('two-sided', 'greater'):
        raise ValueError(f"alternative must be 'two-sided' or 'greater', got {alternative!r}")
    x = np.asarray(x, dtype=float)
    y = np.asarray(y, dtype=float)
    if xlim is None or len(x) < 8:
        return None
    sessions = np.asarray(sessions) if sessions is not None else np.zeros(len(x))
    if null_draws is not None:
        null_draws = np.asarray(null_draws, dtype=float)
        # keep only specs that have a full set of null draws
        keep = np.isfinite(y) & np.isfinite(null_draws).all(axis=1)
        if keep.sum() < 8:
            return None
        x, y, sessions, null_draws = x[keep], y[keep], sessions[keep], null_draws[keep]
    spread = (float(np.subtract(*np.percentile(x, [84, 16]))) / 2.0
              or float(np.std(x)) or 1.0)
    h = max(bw_frac * spread, 1e-9)
    gx = np.linspace(xlim[0], xlim[1], gridsize)
    d = (gx[:, None] - x[None, :]) / h
    W = np.exp(-0.5 * d * d)
    sw = W.sum(axis=1)
    weak = sw < (0.02 * sw.max() if sw.max() > 0 else 0)

    def _curve(yy):
        p = np.divide(W @ yy, sw, out=np.full(gridsize, np.nan), where=sw > 0)
        p[weak] = np.nan
        return p

    if null_draws is not None:
        n_perm = null_draws.shape[1]
        P = np.empty((n_perm, gridsize))
        for b in range(n_perm):
            P[b] = _curve(null_draws[:, b])
        groups = None
    else:
        if within_session:
            groups = [np.where(sessions == s)[0] for s in np.unique(sessions)]
            groups = [g for g in groups if len(g) >= 2]  # only shufflable sessions
        else:
            groups = [np.arange(len(x))]  # shuffle freely across all specs
        if not groups:
            return None
        rng = np.random.default_rng(seed)
        P = np.empty((n_perm, gridsize))
        for b in range(n_perm):
            yp = y.copy()
            for g in groups:
                yp[g] = rng.permutation(yp[g])
            P[b] = _curve(yp)
    with np.errstate(invalid='ignore'):
        m = np.nanmean(P, axis=0)
        s = np.nanstd(P, axis=0)
    fin = np.isfinite(m) & np.isfinite(s) & (s > 1e-9) & ~weak
    if not fin.any():
        return None
    obs = _curve(y)

    def _maxdev(p):
        z = (p - m) / s if alternative == 'greater' else np.abs(p - m) / s
        return float(np.nanmax(z[fin]))

    t_obs = _maxdev(obs)
    t_null = np.array([_maxdev(P[b]) for b in range(len(P))])
    t_null = t_null[np.isfinite(t_null)]
    if not np.isfinite(t_obs) or len(t_null) == 0:
        return None
    pval = (1 + int(np.sum(t_null >= t_obs))) / (len(t_null) + 1)
    tstar = float(np.quantile(t_null, 1 - alpha))
    hi = m + tstar * s
    lo = m.copy() if alternative == 'greater' else m - tstar * s
    if clip01:
        lo, hi = np.clip(lo, 0, 1), np.clip(hi, 0, 1)
    sig = fin & (obs > hi) if alternative == 'greater' else fin & ((obs > hi) | (obs < lo))
    # how many specs actually enter the test.
    if null_draws is not None:
        n_var_specs = int(len(x))
        n_var_sess = int(len(np.unique(sessions)))
    else:
        n_var_specs = int(sum(len(g) for g in groups))
        n_var_sess = (len(groups) if within_session
                      else int(len(np.unique(sessions))))
    return gx, obs, m, lo, hi, sig, pval, n_var_sess, n_var_specs


def _boot_curve_ci(x, y, sessions=None, *, bw_frac, xlim, gridsize=160,
                   n_boot=RATIO_RATE_N_BOOT, alpha=0.05, seed=1, cluster=False,
                   clip01=False):
    """Percentile bootstrap CI for a kernel-smoothed curve of y vs ratio — the
    uncertainty OF THE ESTIMATE (complements the permutation null band).

    Resamples specs WITH replacement (cluster=True resamples whole sessions with
    replacement, respecting the session clustering), recomputes the smoothed curve,
    and takes the pointwise (1-alpha) percentile band. clip01 bounds it to [0,1]
    (rate curve). Returns (gx, lo, hi) or None if not enough data."""
    x = np.asarray(x, dtype=float)
    y = np.asarray(y, dtype=float)
    if xlim is None or len(x) < 8:
        return None
    n = len(x)
    gx = np.linspace(xlim[0], xlim[1], gridsize)
    spread = (float(np.subtract(*np.percentile(x, [84, 16]))) / 2.0
              or float(np.std(x)) or 1.0)
    h = max(bw_frac * spread, 1e-9)

    def _curve(idx):
        xb, yb = x[idx], y[idx]
        d = (gx[:, None] - xb[None, :]) / h
        W = np.exp(-0.5 * d * d)
        sw = W.sum(axis=1)
        p = np.divide(W @ yb, sw, out=np.full(gridsize, np.nan), where=sw > 0)
        p[sw < (0.02 * sw.max() if sw.max() > 0 else 0)] = np.nan
        return p

    rng = np.random.default_rng(seed)
    sess_groups = None
    if cluster and sessions is not None:
        sessions = np.asarray(sessions)
        uniq = np.unique(sessions)
        sess_groups = (uniq, {s: np.where(sessions == s)[0] for s in uniq})
    B = np.full((n_boot, gridsize), np.nan)
    for b in range(n_boot):
        if sess_groups is not None:
            uniq, idx_by = sess_groups
            chosen = rng.choice(uniq, size=len(uniq), replace=True)
            idx = np.concatenate([idx_by[s] for s in chosen])
        else:
            idx = rng.integers(0, n, n)
        B[b] = _curve(idx)
    with np.errstate(invalid='ignore'):
        lo = np.nanpercentile(B, 100 * alpha / 2, axis=0)
        hi = np.nanpercentile(B, 100 * (1 - alpha / 2), axis=0)
    if clip01:
        lo, hi = np.clip(lo, 0, 1), np.clip(hi, 0, 1)
    return gx, lo, hi


@_cached_table
def build_onoff_null_draws(trial_types, *, start_session_id=None,
                           exclude_session_ids=None, effect_metric=COMPARISON_METRIC,
                           base_required_conditions=None, n_draws=RATIO_RATE_N_PERM,
                           seed=0):
    """{(session_id, estim_spec_id, trial_type): np.ndarray(n_draws)} of ON/OFF-label
    -shuffled effect sizes, aligned to the plotted specs. Mirrors the effect table's
    per-trial-type loop (same sessions, same required_conditions) so each draw array
    lines up with a spec's observed effect. Computed once and reused for every mode."""
    session_ids = iso._get_sessions_with_neighbor_scores()
    if start_session_id is not None:
        session_ids = [s for s in session_ids if s >= start_session_id]
    if exclude_session_ids:
        excluded = set(exclude_session_ids)
        session_ids = [s for s in session_ids if s not in excluded]
    out = {}
    for tt in trial_types:
        rc = _rc_for_trial_type(base_required_conditions, tt)
        for sid in session_ids:
            draws = iso.compute_onoff_null_by_spec_for_session(
                sid, metric=effect_metric, required_conditions=rc,
                n_draws=n_draws, seed=seed)
            for spec_id, arr in draws.items():
                out[(sid, int(spec_id), tt)] = arr
    print(f"Built ON/OFF null draws: {len(out)} (session, spec, trial_type) cells × "
          f"{n_draws} shuffles")
    return out


SIGN_POS_COLOR = '#c0392b'   # red   — smoothed curve of the positive-effect points
SIGN_NEG_COLOR = '#2c6fbb'   # blue  — smoothed curve of the negative-effect points
BOOT_CI_COLOR = '#2c8c99'    # teal  — bootstrap CI band around the observed curve


def plot_smoothed_effect_by_trialtype(points, *, trial_types, x_col=RATIO_COL,
                                      x_label=RATIO_LABEL, by_polarity=True,
                                      point_noun='spec', bw_frac=DEFAULT_RATIO_BW_FRAC,
                                      xlim=RATIO_XLIM, split_mode=None,
                                      alternative='two-sided',
                                      add_margins=RATIO_ADD_COMBINED, show=True,
                                      perm_test=RATIO_RATE_PERM_TEST,
                                      n_perm=RATIO_RATE_N_PERM,
                                      within_session=RATIO_RATE_PERM_WITHIN_SESSION,
                                      null_mode=RATIO_RATE_NULL_MODE, onoff_null=None,
                                      effect_threshold=RATIO_RATE_THRESHOLD,
                                      show_null_band=RATIO_RATE_SHOW_NULL_BAND,
                                      bootstrap=RATIO_RATE_BOOTSTRAP,
                                      n_boot=RATIO_RATE_N_BOOT,
                                      boot_cluster=RATIO_RATE_BOOT_CLUSTER,
                                      x_desc='current : corr-half-distance ratio',
                                      x_short='ratio', output_path=None):
    """Grid (rows = anodic/cathodic [+ ALL], cols = trial type [+ ALL]) of a 1-D
    Gaussian-kernel-smoothed curve of the effect over X = x_col (default the
    current : half-distance ratio). Shared axis + colour limits. `split_mode` picks
    what the curve(s) show:

      None   -> one black kernel-smoothed curve (± SE) of the SIGNED effect; dots at
                their signed effect, coloured by effect.
      'abs'  -> Y is |effect|; a RED curve over effect>0 points and a BLUE curve over
                effect<0 points (each ± SE) — how BIG positives vs negatives are.
      'rate' -> Y is P(effect>0 | ratio), the kernel-smoothed fraction of specs that
                are positive (± binomial SE), with 0.5 = balanced. Red fill where
                positives dominate, blue where negatives dominate; dots shown as a
                sign-coloured rug. Answers "where is one sign more LIKELY?".
    alternative='greater' makes the permutation test one-sided: gold only where the
    curve is significantly ABOVE the null (e.g. average z > 0), simultaneous over x.
      'z'    -> Y is the per-spec effect z-score (EFFECT_Z_COL, from the one-sided
                p for effect > 0; needs _attach_effect_z); one black curve with the
                same bootstrap/permutation machinery as None. For the ON/OFF null,
                pass the matching z-scale draws (build_onoff_null_z_draws) as
                onoff_null.
      'signed_split' / 'mag' -> see the RED/BLUE-by-sign and |effect| variants."""
    tts = [tt for tt in trial_types if (points['trial_type'] == tt).any()]
    if not tts:
        print("No trial types with points to plot.")
        return None
    row_cols = _resolve_row_cols(points, by_polarity, by_waveform=False)
    groups, row_cols = _row_groups(points, row_cols)

    # Marginal "combined" panels: an extra "all trial types" COLUMN (pools trial
    # types) and an extra "all polarities" ROW (pools the row split). Their corner
    # is combined-across-everything. Sentinel None = "don't filter on this axis".
    ALL = None
    col_keys = list(tts) + ([ALL] if add_margins and len(tts) > 1 else [])
    row_specs = list(groups) + ([ALL] if add_margins and len(groups) > 1 else [])

    ncols, nrows = len(col_keys), len(row_specs)
    fig, axes = plt.subplots(nrows, ncols, figsize=(5.2 * ncols, 4.2 * nrows),
                             squeeze=False, constrained_layout=True)
    vmax = _effect_vmax(points)
    # Fixed limits when provided (default RATIO_XLIM), else auto-fit robustly.
    xlim = xlim if xlim is not None else _robust_limits(points[x_col])
    yseries = pd.to_numeric(points['effect_size'], errors='coerce')
    if split_mode == 'rate':
        ylim = (-0.03, 1.03)
        y_label = f'P(effect > {effect_threshold:g})  (fraction of specs)'
    elif split_mode == 'z':
        zall = pd.to_numeric(points[EFFECT_Z_COL], errors='coerce')
        ylim = _axis_limits(zall)
        y_label = 'effect z  (Φ⁻¹(1 − p), H1: effect > 0)'
        zfin = zall[np.isfinite(zall)]
        vmax = max(float(np.abs(zfin).max()), 1e-6) if len(zfin) else 1.0
    elif split_mode in ('abs', 'mag'):
        ylim = _axis_limits(yseries.abs())
        ylim = (0.0, ylim[1]) if ylim else None
        y_label = '|estim effect| (ON − OFF %)'
    else:
        ylim = _axis_limits(yseries)
        y_label = 'estim effect (ON − OFF %)'

    def _draw_smooth(ax, xv, yv, color):
        sm = _kernel_smooth_1d(xv, yv, bw_frac=bw_frac, xrange=xlim)
        if sm is None:
            return
        gx, mean, se = sm
        band = np.isfinite(mean) & np.isfinite(se)
        ax.fill_between(gx[band], (mean - se)[band], (mean + se)[band],
                        color=color, alpha=0.15, zorder=3, linewidth=0)
        ax.plot(gx, mean, color=color, lw=2.2, zorder=4)

    def _draw_rate(ax, xv, effv, sessions=None, null_draws=None):
        """Smoothed P(effect>threshold) curve with a rug, optional permutation null band
        (grey + gold significant segments) and/or bootstrap CI. `null_draws` (n×B raw
        effect draws, ON/OFF null) overrides the ratio-shuffle when null_mode='onoff'.
        Returns (perm_p, n_var_sess, n_var_specs) or None if the test didn't run."""
        ax.axhline(0.5, color='#888888', lw=0.8, ls='--', zorder=1)
        # rug: specs above the threshold as red ticks near the top, at/below as blue.
        above = effv > effect_threshold
        xr = _clip_to_xlim(xv, xlim)  # off-axis specs pile up at the edge
        if above.any():
            ax.plot(xr[above], np.full(int(above.sum()), 1.0), '|',
                    color=SIGN_POS_COLOR, ms=7, alpha=0.5, zorder=2, clip_on=False)
        if (~above).any():
            ax.plot(xr[~above], np.full(int((~above).sum()), 0.0), '|',
                    color=SIGN_NEG_COLOR, ms=7, alpha=0.5, zorder=2, clip_on=False)

        yb = above.astype(float)
        sm = _kernel_smooth_1d(xv, yb, bw_frac=bw_frac, xrange=xlim)
        if sm is None:
            return None
        gx, p, se = sm
        fin = np.isfinite(p)
        pf = np.where(fin, p, 0.5)
        # faint direction fill vs 0.5 (which sign dominates — not significance)
        ax.fill_between(gx, 0.5, pf, where=fin & (pf >= 0.5), color=SIGN_POS_COLOR,
                        alpha=0.14, zorder=2, linewidth=0)
        ax.fill_between(gx, 0.5, pf, where=fin & (pf < 0.5), color=SIGN_NEG_COLOR,
                        alpha=0.14, zorder=2, linewidth=0)

        # optional bootstrap CI: uncertainty AROUND the observed curve. Grey by
        # default; teal only when the grey null band is also drawn (so they differ).
        if bootstrap:
            ci = _boot_curve_ci(xv, yb, sessions, bw_frac=bw_frac, xlim=xlim,
                                n_boot=n_boot, cluster=boot_cluster, clip01=True)
            if ci is not None:
                _, blo, bhi = ci
                bok = np.isfinite(blo) & np.isfinite(bhi)
                boot_color = BOOT_CI_COLOR if show_null_band else '#808080'
                ax.fill_between(gx, blo, bhi, where=bok, color=boot_color,
                                alpha=0.22, zorder=3, linewidth=0)

        ret = None
        nd_ind = (None if null_draws is None
                  else (np.asarray(null_draws, dtype=float) > effect_threshold).astype(float))
        skip = (null_mode == 'onoff' and nd_ind is None)
        if perm_test and not skip:
            res = _perm_curve_band(xv, yb, sessions, bw_frac=bw_frac, xlim=xlim,
                                   n_perm=n_perm, within_session=within_session,
                                   clip01=True, null_draws=nd_ind,
                                   alternative=alternative)
            if res is not None:
                _, _, m, lo, hi, sig, pval, n_var_sess, n_var_specs = res
                if show_null_band:
                    # simultaneous NULL envelope (grey) around the null mean (chance).
                    ax.fill_between(gx, lo, hi, color='0.6', alpha=0.20, zorder=2,
                                    linewidth=0)
                    ax.plot(gx, m, color='0.45', lw=1.0, ls=':', zorder=3)
                if sig.any():  # curve leaves the null band -> significant here
                    ax.plot(gx, np.where(sig, p, np.nan), color='#e8a020',
                            lw=3.8, zorder=5)
                ret = (pval, n_var_sess, n_var_specs)
        elif not bootstrap:
            # neither test: pointwise ± binomial SE band as a plain uncertainty gauge
            lo = np.where(fin, np.clip(p - se, 0, 1), 0.5)
            hi = np.where(fin, np.clip(p + se, 0, 1), 0.5)
            ax.fill_between(gx, lo, hi, where=fin, color='0.5', alpha=0.15,
                            zorder=3, linewidth=0)

        ax.plot(gx, np.where(fin, p, np.nan), color='black', lw=2.0, zorder=4)
        return ret

    def _draw_single(ax, xv, yv, sessions=None, color='black', null_draws=None):
        """A single mean curve (signed effect or |effect|) with the SAME test
        machinery as the rate curve: optional bootstrap CI + permutation null band
        (gold significant segments). `null_draws` (n×B, already in yv's space)
        overrides the ratio-shuffle with the ON/OFF null when null_mode='onoff'.
        Returns (perm_p, n_var_sess, n_var_specs) or None."""
        # optional bootstrap CI around the mean curve
        if bootstrap:
            ci = _boot_curve_ci(xv, yv, sessions, bw_frac=bw_frac, xlim=xlim,
                                n_boot=n_boot, cluster=boot_cluster, clip01=False)
            if ci is not None:
                gxb, blo, bhi = ci
                bok = np.isfinite(blo) & np.isfinite(bhi)
                boot_color = BOOT_CI_COLOR if show_null_band else '#808080'
                ax.fill_between(gxb, blo, bhi, where=bok, color=boot_color,
                                alpha=0.22, zorder=3, linewidth=0)
        ret = None
        skip = (null_mode == 'onoff' and null_draws is None)
        if perm_test and not skip:
            res = _perm_curve_band(xv, yv, sessions, bw_frac=bw_frac, xlim=xlim,
                                   n_perm=n_perm, within_session=within_session,
                                   clip01=False, null_draws=null_draws,
                                   alternative=alternative)
            if res is not None:
                gx, obs, m, lo, hi, sig, pval, n_var_sess, n_var_specs = res
                fin = np.isfinite(obs)
                if show_null_band:
                    ax.fill_between(gx, lo, hi, color='0.6', alpha=0.20, zorder=2,
                                    linewidth=0)
                    ax.plot(gx, m, color='0.45', lw=1.0, ls=':', zorder=3)
                ax.plot(gx, np.where(fin, obs, np.nan), color=color, lw=2.0, zorder=4)
                if sig.any():
                    ax.plot(gx, np.where(sig, obs, np.nan), color='#e8a020',
                            lw=3.8, zorder=5)
                return (pval, n_var_sess, n_var_specs)
        # no test (or not identifiable): plain smoothed curve + kernel ± SE band
        _draw_smooth(ax, xv, yv, color)
        return ret

    scatter_ref = None
    for r, group in enumerate(row_specs):
        for c, tt in enumerate(col_keys):
            ax = axes[r][c]
            col_sub = points if tt is ALL else points[points['trial_type'] == tt]
            sub = col_sub if group is ALL else _filter_rows(col_sub, group)
            has_sess = 'session_id' in sub.columns
            id_cols = [c for c in ('session_id', 'estim_spec_id', 'trial_type')
                       if c in sub.columns]
            # in 'z' mode the plotted value is the z-score, so it stands in for eff
            y_src = EFFECT_Z_COL if split_mode == 'z' else 'effect_size'
            keep_cols = list(dict.fromkeys([x_col, y_src] + id_cols))
            sub = sub[keep_cols].dropna(subset=[x_col, y_src])
            x = sub[x_col].to_numpy(dtype=float)
            eff = pd.to_numeric(sub[y_src], errors='coerce').to_numpy(dtype=float)
            sess = sub['session_id'].to_numpy() if has_sess else None
            ok = np.isfinite(x) & np.isfinite(eff)
            x, eff = x[ok], eff[ok]
            if sess is not None:
                sess = sess[ok]

            # ON/OFF null draws for this panel's specs (n × B), aligned to x/eff.
            nd = None
            if (null_mode == 'onoff' and onoff_null
                    and {'session_id', 'estim_spec_id', 'trial_type'} <= set(sub.columns)):
                B = len(next(iter(onoff_null.values())))
                keys = list(zip(sub['session_id'].to_numpy()[ok],
                                sub['estim_spec_id'].to_numpy()[ok],
                                sub['trial_type'].to_numpy()[ok]))
                nd = np.array([onoff_null.get((s, int(sp), t), np.full(B, np.nan))
                               for s, sp, t in keys], dtype=float) if keys else None

            # tint the combined margin panels so they read as summaries, not a cell.
            if tt is ALL or group is ALL:
                ax.set_facecolor('#f4f4f4')

            test_res = None
            if split_mode == 'rate':
                test_res = _draw_rate(ax, x, eff, sess, null_draws=nd)
            else:
                yv = np.abs(eff) if split_mode in ('abs', 'mag') else eff
                if split_mode in (None, 'signed_split', 'z'):  # signed views: 0 line
                    ax.axhline(0, color='#888888', lw=0.8, ls='--', zorder=1)
                if split_mode == 'z':
                    for yref, _ in EFFECT_Z_REF_LINES:
                        ax.axhline(yref, color='#888888', lw=0.8, ls=':', zorder=1)
                if len(x):
                    sc = ax.scatter(x, yv, c=eff, cmap='RdBu_r', vmin=-vmax, vmax=vmax,
                                    s=42, alpha=0.85, edgecolors='black',
                                    linewidths=0.4, zorder=2)
                    scatter_ref = sc
                    _draw_off_axis(ax, x, yv, xlim, c=eff, cmap='RdBu_r',
                                   vmin=-vmax, vmax=vmax)
                if split_mode in ('abs', 'signed_split'):
                    # two lines: positive-effect points and negative-effect points
                    # ('abs' folds both to |effect|; 'signed_split' keeps the sign).
                    _draw_smooth(ax, x[eff > 0], yv[eff > 0], SIGN_POS_COLOR)
                    _draw_smooth(ax, x[eff < 0], yv[eff < 0], SIGN_NEG_COLOR)
                else:  # None (signed), 'z' or 'mag' (|effect|): one tested black curve
                    nd_single = (None if nd is None
                                 else (np.abs(nd) if split_mode == 'mag' else nd))
                    test_res = _draw_single(ax, x, yv, sess, color='black',
                                            null_draws=nd_single)

            col_label = 'ALL trial types' if tt is ALL else tt
            row_label = ('ALL polarities' if group is ALL
                         else (_row_label(group, row_cols) if row_cols else ''))
            lines = []
            if r == 0:
                lines.append(col_label)
            if row_label:
                lines.append(row_label)
            n_line = f"n={len(x)} {point_noun}s{_off_axis_note(x, xlim)}"
            if perm_test and split_mode in (None, 'rate', 'mag', 'z'):
                if test_res is not None:
                    pval, n_var_sess, n_var_specs = test_res
                    if null_mode == 'onoff':
                        note = (f"ON/OFF null{' 1-sided' if alternative == 'greater' else ''}"
                                f", n={n_var_specs}")
                    elif within_session:
                        note = f"{n_var_specs} specs in {n_var_sess} multi-spec sess"
                    else:
                        note = f"{x_short} null, n={n_var_specs}"
                    n_line += (f"   perm p={pval:.3g}{' *' if pval < 0.05 else ''}"
                               f"  ({note})")
                else:
                    n_line += "   perm p=n/a"
            lines.append(n_line)
            ax.set_title("\n".join(lines), fontsize=10)
            if xlim:
                ax.set_xlim(xlim)
            if ylim:
                ax.set_ylim(ylim)
            if r == nrows - 1:
                ax.set_xlabel(x_label, fontsize=9)
            if c == 0:
                ax.set_ylabel(y_label, fontsize=10)
            ax.grid(True, alpha=0.3)

    if scatter_ref is not None:
        cbar = fig.colorbar(scatter_ref, ax=axes.ravel().tolist(), shrink=0.6, pad=0.02)
        cbar.set_label(('effect z' if split_mode == 'z' else 'estim effect (ON − OFF %)')
                       + '  — red = positive, blue = negative', fontsize=10)
    _null_word = ("ON/OFF-shuffle null = reliable effect" if null_mode == 'onoff'
                  else f"{x_short}-shuffle null = varies with {x_short}")
    if alternative == 'greater':
        _null_word = f"one-sided, ABOVE null; {_null_word}"
    _test_desc = (
        (f"; gold = significant ({_null_word}), perm p per panel" if perm_test else "")
        + ("; grey = null band (95% simultaneous)" if perm_test and show_null_band else "")
        + (f"; {'teal' if show_null_band else 'grey'} = bootstrap 95% CI"
           if bootstrap else ""))
    curve_desc = {
        'rate': f"Y = P(effect>{effect_threshold:g}); gold = significant ({_null_word}), "
                "perm p per panel"
                + ("; grey = null band (95% simultaneous)" if show_null_band else "")
                + (f"; {'teal' if show_null_band else 'grey'} = bootstrap 95% CI"
                   if bootstrap else ""),
        'signed_split': "SIGNED MAGNITUDE: red = typical positive effect (above 0), "
                        "blue = typical negative effect (below 0)",
        'mag': "MAGNITUDE: Y = |effect|; black = smoothed overall effect size"
               + (_test_desc if perm_test or bootstrap else " ± SE"),
        'abs': "MAGNITUDE folded by sign: Y = |effect|; red = effect>0, blue = effect<0",
        'z': "Y = effect z (one-sided p for effect>0); black = smoothed curve"
             + (_test_desc if perm_test or bootstrap else " ± SE")
             + "; dotted = z=±1.645",
    }.get(split_mode, "SIGNED mean effect; black = smoothed curve"
          + (_test_desc if perm_test or bootstrap else " ± SE"))
    fig.suptitle(f"Estim effect vs {x_desc}  "
                 f"({curve_desc}"
                 f"{'; rows = ' + ' × '.join(row_cols) if row_cols else ''})",
                 fontsize=14, fontweight='bold')
    if output_path:
        os.makedirs(os.path.dirname(output_path), exist_ok=True)
        fig.savefig(output_path, dpi=150, bbox_inches='tight')
        fig.savefig(output_path.rsplit('.', 1)[0] + '.svg', bbox_inches='tight')
        print(f"Saved plot to {output_path}")
    if show:
        plt.show()
    return fig


# ---------------------------------------------------------------------------
# Simple logistic regression: P(effect > 0) vs ONE predictor
#
# Companion to the ratio plots: rather than the current : half-distance ratio,
# regress the effect DIRECTION on each ingredient on its own — current_per_second
# alone, and corr half-distance alone — each in its own figure. Same layout as the
# ratio plots (rows = anodic / cathodic, cols = trial type, plus ALL margins).
# Each panel shows the fitted logistic curve (± 95% CI, delta method), the specs
# as a sign-coloured rug, binned empirical proportions as dots, and the slope's
# Wald p-value.
# ---------------------------------------------------------------------------

RATE_REG_N_BINS = 6   # quantile bins for the empirical-proportion dots


def _fit_logistic_1d(x, y, *, max_iter=100, tol=1e-8):
    """Logistic regression y ~ 1 + x by Newton/IRLS on a standardised x. Returns
    dict(b0, b1, cov, p_slope, n, n_pos) in ORIGINAL x units, or None if it can't be
    fit (too few points, one class only, constant x, or separation)."""
    x = np.asarray(x, dtype=float)
    y = np.asarray(y, dtype=float)
    n = len(x)
    if n < 3 or y.min() == y.max() or np.ptp(x) == 0:
        return None
    mu, sd = x.mean(), x.std()
    X = np.column_stack([np.ones(n), (x - mu) / sd])
    beta = np.zeros(2)
    for _ in range(max_iter):
        p = 1.0 / (1.0 + np.exp(-(X @ beta)))
        w = p * (1 - p)
        H = X.T @ (X * w[:, None])
        try:
            step = np.linalg.solve(H, X.T @ (y - p))
        except np.linalg.LinAlgError:
            return None
        beta = beta + step
        if np.max(np.abs(step)) < tol:
            break
    if not np.all(np.isfinite(beta)) or np.abs(beta).max() > 30:  # ~separation
        return None
    p = 1.0 / (1.0 + np.exp(-(X @ beta)))
    try:
        cov_z = np.linalg.inv(X.T @ (X * (p * (1 - p))[:, None]))
    except np.linalg.LinAlgError:
        return None
    # back-transform from standardised x: b1 = g1/sd, b0 = g0 - g1*mu/sd
    T = np.array([[1.0, -mu / sd], [0.0, 1.0 / sd]])
    b = T @ beta
    cov = T @ cov_z @ T.T
    z = beta[1] / np.sqrt(cov_z[1, 1])
    p_slope = float(math.erfc(abs(z) / math.sqrt(2)))
    return dict(b0=float(b[0]), b1=float(b[1]), cov=cov, p_slope=p_slope,
                n=n, n_pos=int(y.sum()))


def _logistic_curve(fit, gx, z=1.96):
    """Fitted P and a (lo, hi) CI band on grid gx from a _fit_logistic_1d result."""
    X = np.column_stack([np.ones(len(gx)), gx])
    eta = X @ np.array([fit['b0'], fit['b1']])
    se = np.sqrt(np.einsum('ij,jk,ik->i', X, fit['cov'], X))
    sig = lambda v: 1.0 / (1.0 + np.exp(-v))
    return sig(eta), sig(eta - z * se), sig(eta + z * se)


def plot_rate_regression_by_trialtype(points, x_col, *, trial_types, x_label,
                                      by_polarity=True, point_noun='spec',
                                      effect_threshold=RATIO_RATE_THRESHOLD,
                                      add_margins=RATIO_ADD_COMBINED, xlim=None,
                                      n_bins=RATE_REG_N_BINS, model='linear',
                                      x_display=None, show=True, output_path=None):
    """Grid (rows = polarity [+ ALL], cols = trial type [+ ALL]) of a logistic
    regression P(effect > threshold) ~ x_col (model='linear') or ~ x + x²
    (model='quadratic': curvature Wald test, turning point marked). Returns the
    figure."""
    if model not in ('linear', 'quadratic'):
        raise ValueError(f"P(effect>0) supports model 'linear' or 'quadratic', got {model!r}")
    tts = [tt for tt in trial_types if (points['trial_type'] == tt).any()]
    if not tts:
        print("No trial types with points to plot.")
        return None
    row_cols = _resolve_row_cols(points, by_polarity, by_waveform=False)
    groups, row_cols = _row_groups(points, row_cols)

    ALL = None
    col_keys = list(tts) + ([ALL] if add_margins and len(tts) > 1 else [])
    row_specs = list(groups) + ([ALL] if add_margins and len(groups) > 1 else [])
    ncols, nrows = len(col_keys), len(row_specs)
    fig, axes = plt.subplots(nrows, ncols, figsize=(5.2 * ncols, 4.2 * nrows),
                             squeeze=False, constrained_layout=True)
    xlim = xlim if xlim is not None else _robust_limits(points[x_col])

    for r, group in enumerate(row_specs):
        for c, tt in enumerate(col_keys):
            ax = axes[r][c]
            col_sub = points if tt is ALL else points[points['trial_type'] == tt]
            sub = col_sub if group is ALL else _filter_rows(col_sub, group)
            x = pd.to_numeric(sub[x_col], errors='coerce').to_numpy(dtype=float)
            eff = pd.to_numeric(sub['effect_size'], errors='coerce').to_numpy(dtype=float)
            ok = np.isfinite(x) & np.isfinite(eff)
            x, eff = x[ok], eff[ok]
            y = (eff > effect_threshold).astype(float)

            if tt is ALL or group is ALL:
                ax.set_facecolor('#f4f4f4')
            ax.axhline(0.5, color='#888888', lw=0.8, ls='--', zorder=1)
            # rug: positive specs at the top (red), the rest at the bottom (blue)
            pos = y > 0
            xr = _clip_to_xlim(x, xlim)  # off-axis specs pile up at the edge
            if pos.any():
                ax.plot(xr[pos], np.full(int(pos.sum()), 1.0), '|',
                        color=SIGN_POS_COLOR, ms=7, alpha=0.5, zorder=2, clip_on=False)
            if (~pos).any():
                ax.plot(xr[~pos], np.full(int((~pos).sum()), 0.0), '|',
                        color=SIGN_NEG_COLOR, ms=7, alpha=0.5, zorder=2, clip_on=False)

            # binned empirical proportions (quantile bins) as a visual check
            if len(x) >= 2 * n_bins:
                edges = np.unique(np.quantile(x, np.linspace(0, 1, n_bins + 1)))
                idx = np.clip(np.searchsorted(edges, x, side='right') - 1,
                              0, len(edges) - 2)
                for b in range(len(edges) - 1):
                    m = idx == b
                    if m.any():
                        ax.plot(np.median(x[m]), y[m].mean(), 'o', color='0.3',
                                ms=4 + 8 * m.sum() / len(x), alpha=0.8, zorder=3)

            fit = (_fit_logistic_1d(x, y) if model == 'linear'
                   else _fit_logistic_quadratic(x, y))
            stat_line = f"logistic {model} fit n/a"
            if fit is not None:
                lo_x, hi_x = xlim if xlim else (x.min(), x.max())
                gx = np.linspace(lo_x, hi_x, 200)
                if model == 'linear':
                    pc, plo, phi = _logistic_curve(fit, gx)
                    sig = fit['p_slope'] < 0.05
                    stat_line = (f"slope={fit['b1']:.3g}  p={fit['p_slope']:.3g}"
                                 f"{' *' if sig else ''}")
                else:
                    pc, plo, phi = _logistic_quadratic_curve(fit, gx)
                    sig = fit['p_curv'] < 0.05
                    v = fit['vertex']
                    shown = f"{x_display(v):.3g}" if (v is not None and x_display) else (
                        f"{v:.3g}" if v is not None else None)
                    where = (f"{fit['kind']} at {shown}" if shown
                             else f"no {fit['kind']} in range")
                    stat_line = (f"curvature p={fit['p_curv']:.3g}"
                                 f"{' *' if sig else ''}  {where}")
                    if v is not None and lo_x <= v <= hi_x:
                        ax.axvline(v, color='#e8a020' if sig else 'black', lw=1.0,
                                   ls=':', zorder=4)
                ax.fill_between(gx, plo, phi, color='#808080', alpha=0.22, zorder=3,
                                linewidth=0)
                ax.plot(gx, pc, color='#e8a020' if sig else 'black', lw=2.2, zorder=4)

            col_label = 'ALL trial types' if tt is ALL else tt
            row_label = ('ALL polarities' if group is ALL
                         else (_row_label(group, row_cols) if row_cols else ''))
            lines = []
            if r == 0:
                lines.append(col_label)
            if row_label:
                lines.append(row_label)
            lines.append(f"n={len(x)} {point_noun}s ({int(y.sum())} pos)"
                         f"{_off_axis_note(x, xlim)}   {stat_line}")
            ax.set_title("\n".join(lines), fontsize=10)
            if xlim:
                ax.set_xlim(xlim)
            ax.set_ylim(-0.03, 1.03)
            if r == nrows - 1:
                ax.set_xlabel(x_label, fontsize=9)
            if c == 0:
                ax.set_ylabel(f'P(effect > {effect_threshold:g})', fontsize=10)
            ax.grid(True, alpha=0.3)

    fig.suptitle(f"P(effect > {effect_threshold:g}) vs {x_label} — "
                 + ("logistic regression (grey = 95% CI; gold = slope p<0.05"
                    if model == 'linear' else
                    "quadratic logistic regression (grey = 95% CI; gold = curvature "
                    "p<0.05; dotted = turning point")
                 + "; dots = binned proportions"
                 f"{'; rows = ' + ' × '.join(row_cols) if row_cols else ''})",
                 fontsize=14, fontweight='bold')
    if output_path:
        os.makedirs(os.path.dirname(output_path), exist_ok=True)
        fig.savefig(output_path, dpi=150, bbox_inches='tight')
        fig.savefig(output_path.rsplit('.', 1)[0] + '.svg', bbox_inches='tight')
        print(f"Saved plot to {output_path}")
    if show:
        plt.show()
    return fig


EFFECT_Z_COL = 'effect_z'
EFFECT_P_COL = 'effect_p_positive'
# one-sided p = 0.05 / 0.01 in z units, drawn as dotted guides on the z plots
EFFECT_Z_REF_LINES = ((1.645, 'z=±1.645 (one-sided p=0.05)'), (-1.645, ''))


def _attach_effect_z(points):
    """Add, per spec, the one-sided p-value for H1: estim effect > 0 (EFFECT_P_COL)
    and its signed z-score z = Φ⁻¹(1 − p) (EFFECT_Z_COL), in place.

    Outcomes are binary, so the ON/OFF label-shuffle test is exactly Fisher's exact
    test: given the pooled ON+OFF trials and their total hypothesised choices, the
    number of hypothesised choices landing in the ON group is hypergeometric. We use
    the mid-p (P(X > k) + ½·P(X = k)) so a zero effect maps to p ≈ 0.5, z ≈ 0, and
    equal-and-opposite effects get equal-and-opposite z. Positive z = evidence FOR a
    positive effect, negative z = evidence for a negative one; |z| grows with both
    the effect size and the number of trials. NaN where counts are missing."""
    from scipy import stats
    p = np.full(len(points), np.nan)
    for i, (n_on, n_off, k_on, k_off) in _onoff_counts(points).items():
        p[i] = _midp_positive(k_on, n_on + n_off, k_on + k_off, n_on)
    points[EFFECT_P_COL] = p
    points[EFFECT_Z_COL] = stats.norm.isf(p)
    return points


def _onoff_counts(points):
    """{row position: (n_on, n_off, k_on, k_off)} of trial counts and hypothesised-
    choice counts per spec, recovered from n_on/n_off/on_pct/off_pct. Rows missing
    any of them (e.g. aggregate_by='experiment') are left out."""
    def col(name):
        if name not in points.columns:
            return np.full(len(points), np.nan)
        return pd.to_numeric(points[name], errors='coerce').to_numpy(dtype=float)
    n_on, n_off, on_pct, off_pct = (col(c) for c in ('n_on', 'n_off', 'on_pct', 'off_pct'))
    ok = (np.isfinite(n_on) & np.isfinite(n_off) & np.isfinite(on_pct)
          & np.isfinite(off_pct) & (n_on > 0) & (n_off > 0))
    return {int(i): (int(n_on[i]), int(n_off[i]),
                     int(round(on_pct[i] * n_on[i] / 100)),
                     int(round(off_pct[i] * n_off[i] / 100)))
            for i in np.where(ok)[0]}


def _midp_positive(k_on, total, succ, n_on):
    """One-sided mid-p for 'ON has more hypothesised choices than chance', i.e.
    P(X > k_on) + ½·P(X = k_on) with X ~ Hypergeom(total, succ, n_on). k_on may be
    an array."""
    from scipy import stats
    return (stats.hypergeom.sf(k_on, total, succ, n_on)
            + 0.5 * stats.hypergeom.pmf(k_on, total, succ, n_on))


def build_onoff_null_z_draws(points, n_draws=RATIO_RATE_N_PERM, seed=0):
    """{(session_id, estim_spec_id, trial_type): np.ndarray(n_draws)} of ON/OFF-label-
    shuffled effect z-scores — the smoothed 'z' plot's null, matching
    build_onoff_null_draws but on the z scale.

    With binary outcomes and each spec's pooled ON+OFF trials held fixed, shuffling
    the labels makes the ON group's hypothesised-choice count exactly
    hypergeometric, so it is sampled directly (no second pass over the trial data)
    and mapped to z through the same mid-p as _attach_effect_z."""
    from scipy import stats
    rng = np.random.default_rng(seed)
    keys = list(zip(points['session_id'], points['estim_spec_id'], points['trial_type']))
    out = {}
    for i, (n_on, n_off, k_on, k_off) in _onoff_counts(points).items():
        total, succ = n_on + n_off, k_on + k_off
        z_of_k = stats.norm.isf(_midp_positive(np.arange(n_on + 1), total, succ, n_on))
        ks = rng.hypergeometric(succ, total - succ, n_on, size=n_draws)
        s_id, spec, tt = keys[i]
        out[(s_id, int(spec), tt)] = z_of_k[ks]
    print(f"Built ON/OFF z-null draws: {len(out)} specs × {n_draws} shuffles")
    return out


def _fit_linear_1d(x, y):
    """OLS y ~ 1 + x. Returns dict(b0, b1, cov, r, p_slope, n) or None if it can't
    be fit (fewer than 3 points or constant x). p_slope is the two-sided t-test on
    the slope (n − 2 df)."""
    from scipy import stats
    x = np.asarray(x, dtype=float)
    y = np.asarray(y, dtype=float)
    n = len(x)
    if n < 3 or np.ptp(x) == 0:
        return None
    X = np.column_stack([np.ones(n), x])
    beta, *_ = np.linalg.lstsq(X, y, rcond=None)
    resid = y - X @ beta
    sigma2 = float(resid @ resid) / (n - 2)
    cov = sigma2 * np.linalg.inv(X.T @ X)
    se_b1 = np.sqrt(cov[1, 1])
    t = beta[1] / se_b1 if se_b1 > 0 else np.inf
    p_slope = float(2 * stats.t.sf(abs(t), n - 2))
    r = float(np.corrcoef(x, y)[0, 1]) if np.ptp(y) > 0 else 0.0
    return dict(b0=float(beta[0]), b1=float(beta[1]), cov=cov, r=r,
                p_slope=p_slope, n=n)


# ---------------------------------------------------------------------------
# Peaked fits: quadratic and Gaussian (for "rises then falls" relationships)
# ---------------------------------------------------------------------------

# Gaussian peak fit: grid over peak position (GAUSS_GRID_MU points spanning the
# data's x range) × width (GAUSS_GRID_SIGMA log-spaced from range/25 to 1.5×range);
# at each grid point baseline + amplitude are solved in closed form, then the best
# one is refined by least squares. Peak significance = permutation test, peak
# location CI + curve band = bootstrap.
GAUSS_GRID_MU = 80
GAUSS_GRID_SIGMA = 30
GAUSS_N_PERM = 1000
GAUSS_N_BOOT = 300
# The permutation test only asks "does a bump beat a flat line?" — a monotonic
# trend passes it with the bump parked at an edge. A peak counts as real (gold)
# only if its bootstrap 95% CI also stays this fraction of the x range clear of
# both ends of the data.
GAUSS_EDGE_MARGIN = 0.05
REGRESSION_MODELS = ('linear', 'quadratic', 'gaussian')


def _std_design(x, degree):
    """Polynomial design [1, z, z², …] on standardised z = (x − mu)/sd."""
    mu, sd = float(np.mean(x)), float(np.std(x)) or 1.0
    z = (np.asarray(x, dtype=float) - mu) / sd
    return np.column_stack([z ** k for k in range(degree + 1)]), mu, sd


def _vertex(beta, mu, sd, x):
    """(x of the quadratic's turning point, 'peak'/'trough') if it lies within the
    data's x range, else (None, kind)."""
    kind = 'peak' if beta[2] < 0 else 'trough'
    if beta[2] == 0:
        return None, kind
    xv = mu + sd * (-beta[1] / (2 * beta[2]))
    return (xv if x.min() <= xv <= x.max() else None), kind


def _fit_quadratic_1d(x, y):
    """OLS y ~ 1 + z + z² (z = standardised x). Returns dict(beta, cov, mu, sd,
    p_curv [two-sided t-test on the z² term], vertex, kind, r2, n) or None."""
    from scipy import stats
    x = np.asarray(x, dtype=float)
    y = np.asarray(y, dtype=float)
    n = len(x)
    if n < 5 or np.ptp(x) == 0:
        return None
    X, mu, sd = _std_design(x, 2)
    beta, *_ = np.linalg.lstsq(X, y, rcond=None)
    resid = y - X @ beta
    dof = n - 3
    sigma2 = float(resid @ resid) / dof
    try:
        cov = sigma2 * np.linalg.inv(X.T @ X)
    except np.linalg.LinAlgError:
        return None
    se2 = np.sqrt(cov[2, 2])
    p_curv = float(2 * stats.t.sf(abs(beta[2] / se2), dof)) if se2 > 0 else 1.0
    ss_tot = float(((y - y.mean()) ** 2).sum())
    vx, kind = _vertex(beta, mu, sd, x)
    return dict(beta=beta, cov=cov, mu=mu, sd=sd, p_curv=p_curv, vertex=vx, kind=kind,
                r2=1 - float(resid @ resid) / ss_tot if ss_tot > 0 else 0.0, n=n,
                dof=dof)


def _quadratic_curve(fit, gx, level=0.95):
    """Fitted mean and CI band of a _fit_quadratic_1d result on grid gx."""
    from scipy import stats
    z = (gx - fit['mu']) / fit['sd']
    G = np.column_stack([np.ones_like(z), z, z ** 2])
    yhat = G @ fit['beta']
    se = np.sqrt(np.einsum('ij,jk,ik->i', G, fit['cov'], G))
    t = stats.t.ppf(0.5 + level / 2, fit['dof'])
    return yhat, yhat - t * se, yhat + t * se


def _fit_logistic_quadratic(x, y, *, max_iter=100, tol=1e-8):
    """Logistic P(y=1) ~ 1 + z + z² by IRLS. Returns dict(beta, cov, mu, sd, p_curv
    [Wald test on z²], vertex, kind, n) or None (too few points, one class,
    separation)."""
    x = np.asarray(x, dtype=float)
    y = np.asarray(y, dtype=float)
    n = len(x)
    if n < 5 or y.min() == y.max() or np.ptp(x) == 0:
        return None
    X, mu, sd = _std_design(x, 2)
    beta = np.zeros(3)
    for _ in range(max_iter):
        p = 1.0 / (1.0 + np.exp(-(X @ beta)))
        H = X.T @ (X * (p * (1 - p))[:, None])
        try:
            step = np.linalg.solve(H, X.T @ (y - p))
        except np.linalg.LinAlgError:
            return None
        beta = beta + step
        if np.max(np.abs(step)) < tol:
            break
    if not np.all(np.isfinite(beta)) or np.abs(beta).max() > 30:  # ~separation
        return None
    p = 1.0 / (1.0 + np.exp(-(X @ beta)))
    try:
        cov = np.linalg.inv(X.T @ (X * (p * (1 - p))[:, None]))
    except np.linalg.LinAlgError:
        return None
    zstat = beta[2] / np.sqrt(cov[2, 2])
    vx, kind = _vertex(beta, mu, sd, x)
    return dict(beta=beta, cov=cov, mu=mu, sd=sd, vertex=vx, kind=kind, n=n,
                p_curv=float(math.erfc(abs(zstat) / math.sqrt(2))))


def _logistic_quadratic_curve(fit, gx, z=1.96):
    zz = (gx - fit['mu']) / fit['sd']
    G = np.column_stack([np.ones_like(zz), zz, zz ** 2])
    eta = G @ fit['beta']
    se = np.sqrt(np.einsum('ij,jk,ik->i', G, fit['cov'], G))
    sig = lambda v: 1.0 / (1.0 + np.exp(-v))
    return sig(eta), sig(eta - z * se), sig(eta + z * se)


def _gauss_grid(x):
    lo, hi = float(np.min(x)), float(np.max(x))
    span = hi - lo
    mus = np.linspace(lo, hi, GAUSS_GRID_MU)
    sigmas = np.geomspace(span / 25, span * 1.5, GAUSS_GRID_SIGMA)
    M, S = np.meshgrid(mus, sigmas, indexing='ij')
    return M.ravel(), S.ravel()


def _gauss_basis(x, M, S):
    """(grid × n) matrix of exp(−(x − μ)² / 2σ²) for every grid (μ, σ)."""
    return np.exp(-0.5 * ((x[None, :] - M[:, None]) / S[:, None]) ** 2)


def _best_peak(basis, Y):
    """For each row of Y (P × n), the grid index whose Gaussian basis explains the
    most variance with a POSITIVE amplitude, and that explained sum of squares.
    baseline + amplitude are the closed-form least-squares solution."""
    bc = basis - basis.mean(axis=1, keepdims=True)
    var = (bc ** 2).sum(axis=1)
    ok = var > 1e-12
    Yc = Y - Y.mean(axis=1, keepdims=True)
    cov = bc @ Yc.T                                   # grid × P
    red = np.where((cov > 0) & ok[:, None], cov ** 2 / np.where(ok, var, 1)[:, None], 0.0)
    k = red.argmax(axis=0)
    return k, red[k, np.arange(Y.shape[0])], cov[k, np.arange(Y.shape[0])], var[k]


def _gauss_eval(gx, b0, amp, mu, sigma):
    return b0 + amp * np.exp(-0.5 * ((gx - mu) / sigma) ** 2)


def _fit_gaussian_peak(x, y, *, gx=None, n_perm=GAUSS_N_PERM, n_boot=GAUSS_N_BOOT,
                       seed=0):
    """y ≈ b0 + A·exp(−(x − μ)² / 2σ²) with A > 0 (a PEAK). Returns dict(b0, amp,
    mu, sigma, r2, p [permutation: is the best peak fit better than on x-shuffled
    data?], mu_ci [bootstrap 95%], interior [mu_ci clear of both data edges, see
    GAUSS_EDGE_MARGIN], band=(lo, hi) on gx, n) or None.

    p alone does not establish a peak: a monotonic trend also beats a flat line
    (with μ at an edge). Treat it as a peak only when p < 0.05 AND interior."""
    from scipy.optimize import curve_fit
    x = np.asarray(x, dtype=float)
    y = np.asarray(y, dtype=float)
    n = len(x)
    if n < 8 or np.ptp(x) == 0 or np.ptp(y) == 0:
        return None
    M, S = _gauss_grid(x)
    basis = _gauss_basis(x, M, S)
    k, red, cov, var = _best_peak(basis, y[None, :])
    k, red = int(k[0]), float(red[0])
    if red <= 0:
        return None  # no positive-amplitude bump fits better than a flat line
    g = basis[k]
    amp = float(cov[0] / var[0])
    b0 = float(y.mean() - amp * g.mean())
    mu, sigma = float(M[k]), float(S[k])
    span = float(np.ptp(x))
    try:  # refine the grid optimum
        (b0, amp, mu, sigma), _ = curve_fit(
            _gauss_eval, x, y, p0=(b0, amp, mu, sigma),
            bounds=([-np.inf, 0, x.min() - 0.1 * span, span / 25],
                    [np.inf, np.inf, x.max() + 0.1 * span, span * 3]), maxfev=5000)
    except Exception:
        pass
    ss_tot = float(((y - y.mean()) ** 2).sum())
    resid = y - _gauss_eval(x, b0, amp, mu, sigma)
    r2 = 1 - float(resid @ resid) / ss_tot

    rng = np.random.default_rng(seed)
    # permutation null: shuffle y across x, keep the best-peak explained SS
    null = np.empty(n_perm)
    for start in range(0, n_perm, 250):  # chunks keep the grid × P matrix small
        m = min(250, n_perm - start)
        Yp = np.stack([rng.permutation(y) for _ in range(m)])
        null[start:start + m] = _best_peak(basis, Yp)[1]
    p = (1 + int(np.sum(null >= red))) / (n_perm + 1)

    # bootstrap: resample specs, refit on the grid -> μ CI and a curve band
    gx = np.linspace(x.min(), x.max(), 200) if gx is None else gx
    mus, curves = [], []
    for _ in range(n_boot):
        idx = rng.integers(0, n, n)
        xb, yb = x[idx], y[idx]
        if np.ptp(xb) == 0:
            continue
        kb, rb, cb, vb = _best_peak(_gauss_basis(xb, M, S), yb[None, :])
        if rb[0] <= 0:
            continue
        a_b = cb[0] / vb[0]
        gb = _gauss_eval(xb, 0.0, 1.0, M[kb[0]], S[kb[0]])
        mus.append(M[kb[0]])
        curves.append(_gauss_eval(gx, yb.mean() - a_b * gb.mean(), a_b,
                                  M[kb[0]], S[kb[0]]))
    mu_ci = tuple(np.percentile(mus, [2.5, 97.5])) if len(mus) > 10 else (np.nan, np.nan)
    margin = GAUSS_EDGE_MARGIN * span
    interior = bool(np.isfinite(mu_ci[0]) and mu_ci[0] > x.min() + margin
                    and mu_ci[1] < x.max() - margin)
    band = (tuple(np.percentile(np.array(curves), [2.5, 97.5], axis=0))
            if len(curves) > 10 else None)
    return dict(b0=b0, amp=amp, mu=mu, sigma=sigma, r2=r2, p=p, mu_ci=mu_ci,
                interior=interior, band=band, gx=gx, n=n)


def _draw_regression(ax, x, y, model, xlim, x_display=None):
    """Draw a continuous-y regression of the given model on ax (curve + 95% band,
    gold when significant, a dotted marker at a fitted peak). Returns the stats
    text for the panel title."""
    from scipy import stats
    fmt = (lambda v: f"{x_display(v):.3g}") if x_display else (lambda v: f"{v:.3g}")
    lo_x, hi_x = xlim if xlim else ((x.min(), x.max()) if len(x) else (0, 1))
    gx = np.linspace(lo_x, hi_x, 200)
    if model == 'linear':
        fit = _fit_linear_1d(x, y)
        if fit is None:
            return "linear fit n/a"
        G = np.column_stack([np.ones(len(gx)), gx])
        yhat = G @ np.array([fit['b0'], fit['b1']])
        se = np.sqrt(np.einsum('ij,jk,ik->i', G, fit['cov'], G))
        t = stats.t.ppf(0.975, fit['n'] - 2)
        lo, hi, sig = yhat - t * se, yhat + t * se, fit['p_slope'] < 0.05
        text = (f"slope={fit['b1']:.3g}  r={fit['r']:.2f}  "
                f"p={fit['p_slope']:.3g}{' *' if sig else ''}")
        peak = None
    elif model == 'quadratic':
        fit = _fit_quadratic_1d(x, y)
        if fit is None:
            return "quadratic fit n/a"
        yhat, lo, hi = _quadratic_curve(fit, gx)
        sig = fit['p_curv'] < 0.05
        peak = fit['vertex']
        where = (f"{fit['kind']} at {fmt(peak)}" if peak is not None
                 else f"no {fit['kind']} in range")
        text = (f"curvature p={fit['p_curv']:.3g}{' *' if sig else ''}  "
                f"{where}  R²={fit['r2']:.2f}")
    elif model == 'gaussian':
        fit = _fit_gaussian_peak(x, y, gx=gx)
        if fit is None:
            return "Gaussian peak fit n/a (no peak)"
        yhat = _gauss_eval(gx, fit['b0'], fit['amp'], fit['mu'], fit['sigma'])
        lo, hi = fit['band'] if fit['band'] is not None else (yhat, yhat)
        sig = fit['p'] < 0.05 and fit['interior']
        peak = fit['mu']
        ci = fit['mu_ci']
        flag = (' *' if sig else
                ' (edge: monotonic?)' if fit['p'] < 0.05 else '')
        text = (f"peak at {fmt(peak)} [{fmt(ci[0])}, {fmt(ci[1])}]  "
                f"σ={fit['sigma']:.3g}  perm p={fit['p']:.3g}{flag}")
    else:
        raise ValueError(f"model must be one of {REGRESSION_MODELS}, got {model!r}")
    color = '#e8a020' if sig else 'black'
    ax.fill_between(gx, lo, hi, color='#808080', alpha=0.22, zorder=3, linewidth=0)
    ax.plot(gx, yhat, color=color, lw=2.2, zorder=4)
    if peak is not None and lo_x <= peak <= hi_x:
        ax.axvline(peak, color=color, lw=1.0, ls=':', zorder=4)
    return text


def plot_effect_regression_by_trialtype(points, x_col, *, trial_types, x_label,
                                        by_polarity=True, point_noun='spec',
                                        add_margins=RATIO_ADD_COMBINED, xlim=None,
                                        y_col='effect_size',
                                        y_label='estim effect (ON − OFF %)',
                                        y_desc='Estim effect', ref_lines=(),
                                        model='linear', x_display=None,
                                        show=True, output_path=None):
    """Grid (rows = polarity [+ ALL], cols = trial type [+ ALL]) of every spec's
    y_col (default the RAW estim effect) vs x_col, coloured by y_col on a symmetric
    scale, with a regression fit ± 95% band: model='linear' (OLS line),
    'quadratic' (OLS y ~ x + x²; curvature t-test, turning point marked) or
    'gaussian' (baseline + positive Gaussian bump; permutation p, bootstrap CI on
    the peak location). x_display maps x to the units printed for a peak (e.g.
    10**x on a log axis). ref_lines = extra ((y, label), ...) dotted horizontal
    guides. Returns the figure."""
    tts = [tt for tt in trial_types if (points['trial_type'] == tt).any()]
    if not tts:
        print("No trial types with points to plot.")
        return None
    row_cols = _resolve_row_cols(points, by_polarity, by_waveform=False)
    groups, row_cols = _row_groups(points, row_cols)

    ALL = None
    col_keys = list(tts) + ([ALL] if add_margins and len(tts) > 1 else [])
    row_specs = list(groups) + ([ALL] if add_margins and len(groups) > 1 else [])
    ncols, nrows = len(col_keys), len(row_specs)
    fig, axes = plt.subplots(nrows, ncols, figsize=(5.2 * ncols, 4.2 * nrows),
                             squeeze=False, constrained_layout=True)
    xlim = xlim if xlim is not None else _robust_limits(points[x_col])
    yall = pd.to_numeric(points[y_col], errors='coerce')
    ylim = _axis_limits(yall)
    yfin = yall[np.isfinite(yall)]
    vmax = max(float(np.abs(yfin).max()), 1e-6) if len(yfin) else 1.0

    scatter_ref = None
    for r, group in enumerate(row_specs):
        for c, tt in enumerate(col_keys):
            ax = axes[r][c]
            col_sub = points if tt is ALL else points[points['trial_type'] == tt]
            sub = col_sub if group is ALL else _filter_rows(col_sub, group)
            x = pd.to_numeric(sub[x_col], errors='coerce').to_numpy(dtype=float)
            eff = pd.to_numeric(sub[y_col], errors='coerce').to_numpy(dtype=float)
            ok = np.isfinite(x) & np.isfinite(eff)
            x, eff = x[ok], eff[ok]

            if tt is ALL or group is ALL:
                ax.set_facecolor('#f4f4f4')
            ax.axhline(0, color='#888888', lw=0.8, ls='--', zorder=1)
            for yref, _ in ref_lines:
                ax.axhline(yref, color='#888888', lw=0.8, ls=':', zorder=1)
            if len(x):
                scatter_ref = ax.scatter(x, eff, c=eff, cmap='RdBu_r', vmin=-vmax,
                                         vmax=vmax, s=42, alpha=0.85,
                                         edgecolors='black', linewidths=0.4, zorder=2)
                _draw_off_axis(ax, x, eff, xlim, c=eff, cmap='RdBu_r',
                               vmin=-vmax, vmax=vmax)

            stat_line = _draw_regression(ax, x, eff, model, xlim, x_display)

            col_label = 'ALL trial types' if tt is ALL else tt
            row_label = ('ALL polarities' if group is ALL
                         else (_row_label(group, row_cols) if row_cols else ''))
            lines = []
            if r == 0:
                lines.append(col_label)
            if row_label:
                lines.append(row_label)
            lines.append(f"n={len(x)} {point_noun}s{_off_axis_note(x, xlim)}   {stat_line}")
            ax.set_title("\n".join(lines), fontsize=10)
            if xlim:
                ax.set_xlim(xlim)
            if ylim:
                ax.set_ylim(ylim)
            if r == nrows - 1:
                ax.set_xlabel(x_label, fontsize=9)
            if c == 0:
                ax.set_ylabel(y_label, fontsize=10)
            ax.grid(True, alpha=0.3)

    if scatter_ref is not None:
        cbar = fig.colorbar(scatter_ref, ax=axes.ravel().tolist(), shrink=0.6, pad=0.02)
        cbar.set_label(f'{y_label}  — red = positive, blue = negative', fontsize=10)
    ref_desc = "".join(f"; dotted = {lab}" for _, lab in ref_lines[:1])
    model_desc = {
        'linear': "linear regression (grey = 95% CI of the fit; gold = slope p<0.05",
        'quadratic': "quadratic regression (grey = 95% CI of the fit; gold = "
                     "curvature p<0.05; dotted = turning point",
        'gaussian': "Gaussian peak fit (grey = bootstrap 95% band; gold = peak perm "
                    "p<0.05 AND its 95% CI [..] clear of the data's edges; "
                    "'edge: monotonic?' = beats flat only as a trend; dotted = peak",
    }[model]
    fig.suptitle(f"{y_desc} vs {x_label} — {model_desc}{ref_desc}"
                 f"{'; rows = ' + ' × '.join(row_cols) if row_cols else ''})",
                 fontsize=14, fontweight='bold')
    if output_path:
        os.makedirs(os.path.dirname(output_path), exist_ok=True)
        fig.savefig(output_path, dpi=150, bbox_inches='tight')
        fig.savefig(output_path.rsplit('.', 1)[0] + '.svg', bbox_inches='tight')
        print(f"Saved plot to {output_path}")
    if show:
        plt.show()
    return fig


# ---------------------------------------------------------------------------
# Effect-vs-spread entry point: every X-axis × plot combination from ONE table
# ---------------------------------------------------------------------------

# The X-axes. xlim=None auto-fits to the data's 1st–99th percentile range.
EFFECT_X_AXES = {
    'current': dict(col='current_per_second', label=X_LABELS['current_per_second'],
                    title='current_per_second', short='current', xlim=None),
    'half_distance': dict(col=HALFDIST_COL, label='corr half-distance (µm)',
                          title='corr half-distance', short='half-distance', xlim=None),
    'ratio': dict(col=RATIO_COL, label=RATIO_LABEL,
                  title='current : corr-half-distance ratio', short='ratio',
                  xlim=RATIO_XLIM),
}



def effect_x_axis(x_key, cluster_size_metric=None):
    """EFFECT_X_AXES[x_key] (a copy) with the cluster-size / ratio labels of
    cluster_size_metric (None = the shared config's). The ratio's fixed RATIO_XLIM
    was chosen for the half-distance, so other metrics auto-fit it."""
    cfg = dict(EFFECT_X_AXES[x_key])
    m = _size_metric(cluster_size_metric)
    if x_key == 'half_distance':
        cfg.update(label=m.label, title=m.short, short=m.short)
    elif x_key == 'ratio':
        cfg.update(label=csm.ratio_label(m), title=f'current : {m.short} ratio')
        if m.name != 'half_distance':
            cfg['xlim'] = None
    return cfg


# The plots: key -> (family, y mode, extra plot kwargs). Each (X-axis, plot) pair
# is its own figure, saved as <plot>_vs_<x-axis>.png.
EFFECT_PLOTS = {
    # Gaussian-kernel-smoothed curves (bootstrap CI + permutation test):
    'smooth_effect': ('smooth', None, {}),        # signed effect, one black curve
    'smooth_rate': ('smooth', 'rate', {}),        # P(effect>0): which sign is likelier
    'smooth_z': ('smooth', 'z', {}),              # average effect z; two-sided test
    # average effect z; ONE-sided test: gold only where it is significantly > 0
    'smooth_z_pos': ('smooth', 'z', {'alternative': 'greater'}),
    'smooth_signed_split': ('smooth', 'signed_split', {}),  # red/blue, sign kept
    'smooth_mag': ('smooth', 'mag', {}),          # |effect|, one black curve
    'smooth_abs': ('smooth', 'abs', {}),          # |effect|, red/blue by sign
    # Single-predictor regressions (one straight / logistic fit per panel):
    'reg_rate': ('regress', 'rate', {}),          # logistic P(effect>0)
    'reg_effect': ('regress', 'effect', {}),      # OLS on the raw effect
    'reg_z': ('regress', 'z', {}),                # OLS on the effect z-score
    # Peaked fits, for "rises then falls" relationships:
    'reg_rate_quad': ('regress', 'rate', {'model': 'quadratic'}),   # logistic ~ x + x²
    'reg_effect_quad': ('regress', 'effect', {'model': 'quadratic'}),
    'reg_z_quad': ('regress', 'z', {'model': 'quadratic'}),
    'reg_effect_gauss': ('regress', 'effect', {'model': 'gaussian'}),  # bump + baseline
    'reg_z_gauss': ('regress', 'z', {'model': 'gaussian'}),
}

# What main_effect_vs_spread() draws by default: every X-axis × every plot here.
EFFECT_X_SELECTION = ('ratio', 'current', 'half_distance')
EFFECT_PLOT_SELECTION = ('smooth_effect', 'smooth_rate', 'smooth_z', 'smooth_z_pos',
                         'reg_rate', 'reg_effect', 'reg_z')


def prepare_effect_points(trial_types=None, *, start_session_id=None,
                          exclude_session_ids=None, effect_metric=COMPARISON_METRIC,
                          base_required_conditions=None, exclude_other_estim=True,
                          min_on_trials=COMPARISON_MIN_ON_TRIALS,
                          far_fraction=DEFAULT_FAR_FRACTION, near_bins=DEFAULT_NEAR_BINS,
                          bin_agg=DEFAULT_BIN_AGG, smoothing=DEFAULT_SMOOTHING,
                          aggregate_by='spec', corr_method='spearman',
                          cluster_size_metric=None):
    """The (cached) cluster-size table as plotting points with every X-axis column
    (current_per_second, cluster size in HALFDIST_COL, their ratio) and the effect
    z-score attached. cluster_size_metric: a cluster_size_metrics name (None = the
    shared config's COMPARISON_CLUSTER_SIZE_METRIC). Returns (trial_types, df,
    points); points is empty if nothing matched."""
    if trial_types is None:
        trial_types = _discover_trial_types(start_session_id, exclude_session_ids)
    df = build_current_spread_halfdist_table(
        trial_types, start_session_id=start_session_id,
        exclude_session_ids=exclude_session_ids, effect_metric=effect_metric,
        base_required_conditions=base_required_conditions,
        exclude_other_estim=exclude_other_estim, min_on_trials=min_on_trials,
        far_fraction=far_fraction, near_bins=near_bins,
        bin_agg=bin_agg, smoothing=smoothing, corr_method=corr_method,
        cluster_size_metric=cluster_size_metric)
    if len(df) == 0:
        return trial_types, df, pd.DataFrame()
    points = build_points(df, [HALFDIST_COL], aggregate_by)
    _attach_ratio(points)
    _attach_effect_z(points)
    return trial_types, df, points


def _log10_x(points, col):
    """(points copy with a log10(col) column, that column's name). Non-positive or
    missing x become NaN, so those specs drop out of a log-x plot."""
    log_col = f"log10__{col}"
    x = pd.to_numeric(points[col], errors='coerce').to_numpy(dtype=float)
    out = points.copy()
    with np.errstate(divide='ignore', invalid='ignore'):
        out[log_col] = np.where(x > 0, np.log10(x), np.nan)
    return out, log_col


def _label_log_ticks(fig):
    """On log10-transformed x-axes, put ticks at 1-2-5 × 10^k and label them in the
    ORIGINAL units, so the axis reads like a log-scale axis."""
    for ax in fig.axes:
        if not getattr(ax, '_log10_x', False):
            continue
        lo, hi = ax.get_xlim()
        decades = range(int(np.floor(lo)) - 1, int(np.ceil(hi)) + 1)
        vals = [m * 10.0 ** k for k in decades for m in (1, 2, 5)]
        ticks = [np.log10(v) for v in vals if lo <= np.log10(v) <= hi]
        if len(ticks) > 9:  # crowded: keep only the decades
            ticks = [t for t in ticks if abs(t - round(t)) < 1e-9] or ticks
        ax.set_xticks(ticks)
        ax.set_xticklabels([f"{10 ** t:g}" for t in ticks])
        ax.set_xlim(lo, hi)


def _save_figure(fig, output_path):
    if output_path:
        os.makedirs(os.path.dirname(output_path), exist_ok=True)
        fig.savefig(output_path, dpi=150, bbox_inches='tight')
        fig.savefig(output_path.rsplit('.', 1)[0] + '.svg', bbox_inches='tight')
        print(f"Saved plot to {output_path}")


def draw_effect_vs_spread(points, x_key, plot_key, *, trial_types, onoff_null=None,
                          onoff_null_z=None, by_polarity=True, aggregate_by='spec',
                          add_margins=RATIO_ADD_COMBINED, bw_frac=DEFAULT_RATIO_BW_FRAC,
                          perm_test=RATIO_RATE_PERM_TEST, n_perm=RATIO_RATE_N_PERM,
                          within_session=RATIO_RATE_PERM_WITHIN_SESSION,
                          null_mode=RATIO_RATE_NULL_MODE,
                          effect_threshold=RATIO_RATE_THRESHOLD,
                          show_null_band=RATIO_RATE_SHOW_NULL_BAND,
                          bootstrap=RATIO_RATE_BOOTSTRAP, n_boot=RATIO_RATE_N_BOOT,
                          boot_cluster=RATIO_RATE_BOOT_CLUSTER, alternative=None,
                          xlim='default', log_x=False, output_path=None,
                          cluster_size_metric=None):
    """Draw ONE (X-axis, plot) figure — keys of EFFECT_X_AXES / EFFECT_PLOTS — from a
    prepare_effect_points table and return it (not shown). onoff_null /
    onoff_null_z are the raw-effect / z-scale ON/OFF null draws a smoothed plot's
    permutation test needs (None skips the ON/OFF test). alternative overrides the
    plot's own two-sided/'greater' setting for smoothed plots. xlim='default' uses
    the axis's EFFECT_X_AXES limits; None auto-fits; (lo, hi) fixes them — always
    in the ORIGINAL x units.

    log_x=True analyses x on a log10 scale: the fit, the smoothing (bandwidth in
    log units) and the tests all use log10(x), ticks are labelled in the original
    units, and specs with x <= 0 are dropped. A limit <= 0 falls back to auto."""
    ax_cfg = effect_x_axis(x_key, cluster_size_metric)
    if xlim != 'default':
        ax_cfg['xlim'] = xlim
    if log_x:
        points, ax_cfg['col'] = _log10_x(points, ax_cfg['col'])
        lim = ax_cfg['xlim']
        ax_cfg['xlim'] = ((np.log10(lim[0]), np.log10(lim[1]))
                          if lim and lim[0] > 0 and lim[1] > lim[0] else None)
        ax_cfg['label'] = f"{ax_cfg['label']}  [log scale]"
        ax_cfg['title'] = f"log {ax_cfg['title']}"
        ax_cfg['short'] = f"log {ax_cfg['short']}"
    family, mode, extra = EFFECT_PLOTS[plot_key]
    common = dict(trial_types=trial_types, by_polarity=by_polarity,
                  point_noun=aggregate_by, add_margins=add_margins, show=False,
                  output_path=None)  # saved below, after any log-tick relabelling
    if family == 'smooth':
        extra = dict(extra, **({'alternative': alternative} if alternative else {}))
        fig = plot_smoothed_effect_by_trialtype(
            points, x_col=ax_cfg['col'], x_label=ax_cfg['label'],
            x_desc=ax_cfg['title'], x_short=ax_cfg['short'], xlim=ax_cfg['xlim'],
            split_mode=mode, bw_frac=bw_frac, perm_test=perm_test, n_perm=n_perm,
            within_session=within_session, null_mode=null_mode,
            onoff_null=onoff_null_z if mode == 'z' else onoff_null,
            effect_threshold=effect_threshold, show_null_band=show_null_band,
            bootstrap=bootstrap, n_boot=n_boot, boot_cluster=boot_cluster,
            **extra, **common)
    else:
        # regression extras: the model, and peak locations printed in original
        # units when x is log10-transformed
        extra = dict(extra, x_display=(lambda v: 10 ** v) if log_x else None)
        if mode == 'rate':
            fig = plot_rate_regression_by_trialtype(
                points, ax_cfg['col'], x_label=ax_cfg['label'], xlim=ax_cfg['xlim'],
                effect_threshold=effect_threshold, **extra, **common)
        elif mode == 'effect':
            fig = plot_effect_regression_by_trialtype(
                points, ax_cfg['col'], x_label=ax_cfg['label'], xlim=ax_cfg['xlim'],
                **extra, **common)
        else:  # 'z'
            fig = plot_effect_regression_by_trialtype(
                points, ax_cfg['col'], x_label=ax_cfg['label'], xlim=ax_cfg['xlim'],
                y_col=EFFECT_Z_COL, y_label='effect z  (Φ⁻¹(1 − p), H1: effect > 0)',
                y_desc='Estim effect z-score', ref_lines=EFFECT_Z_REF_LINES,
                **extra, **common)
    if fig is None:
        return None
    if log_x:
        for ax in fig.axes:
            # panel axes carry the x label on the bottom row only; mark all panels
            # (every axes but the colourbar has data on x)
            ax._log10_x = ax.get_label() != '<colorbar>'
        _label_log_ticks(fig)
    _save_figure(fig, output_path)
    return fig


def run_effect_vs_spread(x_axes=EFFECT_X_SELECTION, plots=EFFECT_PLOT_SELECTION,
                         trial_types=None, *, start_session_id=None,
                         exclude_session_ids=None, effect_metric=COMPARISON_METRIC,
                         base_required_conditions=None, exclude_other_estim=True,
                         min_on_trials=COMPARISON_MIN_ON_TRIALS,
                         far_fraction=DEFAULT_FAR_FRACTION, near_bins=DEFAULT_NEAR_BINS,
                         bin_agg=DEFAULT_BIN_AGG, smoothing=DEFAULT_SMOOTHING,
                         aggregate_by='spec', by_polarity=True,
                         add_margins=RATIO_ADD_COMBINED, bw_frac=DEFAULT_RATIO_BW_FRAC,
                         perm_test=RATIO_RATE_PERM_TEST, n_perm=RATIO_RATE_N_PERM,
                         within_session=RATIO_RATE_PERM_WITHIN_SESSION,
                         null_mode=RATIO_RATE_NULL_MODE,
                         effect_threshold=RATIO_RATE_THRESHOLD,
                         show_null_band=RATIO_RATE_SHOW_NULL_BAND,
                         bootstrap=RATIO_RATE_BOOTSTRAP, n_boot=RATIO_RATE_N_BOOT,
                         boot_cluster=RATIO_RATE_BOOT_CLUSTER, log_x=False,
                         save_dir=None, show=True, cluster_size_metric=None):
    """Draw every (X-axis in x_axes) × (plot in plots) figure — keys of
    EFFECT_X_AXES / EFFECT_PLOTS — from ONE points table. The ON/OFF null draws
    are built once too (raw-effect scale only if a non-z smoothed plot is asked
    for, z scale only if 'smooth_z' is). Returns (df, points)."""
    bad = ([x for x in x_axes if x not in EFFECT_X_AXES]
           + [p for p in plots if p not in EFFECT_PLOTS])
    if bad:
        raise ValueError(f"unknown x-axis/plot key(s) {bad}; choose from "
                         f"{list(EFFECT_X_AXES)} / {list(EFFECT_PLOTS)}")
    trial_types, df, points = prepare_effect_points(
        trial_types, start_session_id=start_session_id,
        exclude_session_ids=exclude_session_ids, effect_metric=effect_metric,
        base_required_conditions=base_required_conditions,
        exclude_other_estim=exclude_other_estim, min_on_trials=min_on_trials,
        far_fraction=far_fraction, near_bins=near_bins, bin_agg=bin_agg,
        smoothing=smoothing, aggregate_by=aggregate_by,
        cluster_size_metric=cluster_size_metric)
    print(f"[config] EFFECT vs SPREAD  x_axes={list(x_axes)}  plots={list(plots)}  "
          f"trial_types={trial_types}  effect_metric={effect_metric}  "
          f"min_on={min_on_trials}  point={aggregate_by}  by_polarity={by_polarity}  "
          f"bw_frac={bw_frac}  null={null_mode if perm_test else 'off'}")
    if len(points) == 0:
        print("Nothing to plot.")
        return df, points

    smooth_modes = {EFFECT_PLOTS[k][1] for k in plots if EFFECT_PLOTS[k][0] == 'smooth'}
    onoff_null, onoff_null_z = None, None
    if perm_test and null_mode == 'onoff':
        if smooth_modes - {'z', 'signed_split', 'abs'}:  # modes that run the test
            onoff_null = build_onoff_null_draws(
                trial_types, start_session_id=start_session_id,
                exclude_session_ids=exclude_session_ids, effect_metric=effect_metric,
                base_required_conditions=base_required_conditions, n_draws=n_perm)
        if 'z' in smooth_modes:
            onoff_null_z = build_onoff_null_z_draws(points, n_draws=n_perm)

    settings = dict(trial_types=trial_types, by_polarity=by_polarity,
                    aggregate_by=aggregate_by, add_margins=add_margins, bw_frac=bw_frac,
                    perm_test=perm_test, n_perm=n_perm, within_session=within_session,
                    null_mode=null_mode, effect_threshold=effect_threshold,
                    show_null_band=show_null_band, bootstrap=bootstrap, n_boot=n_boot,
                    boot_cluster=boot_cluster)
    for x_key in x_axes:
        for plot_key in plots:
            draw_effect_vs_spread(
                points, x_key, plot_key, onoff_null=onoff_null,
                onoff_null_z=onoff_null_z,
                log_x=log_x, cluster_size_metric=cluster_size_metric,
                output_path=(os.path.join(
                    save_dir, f"{plot_key}_vs_{'log_' if log_x else ''}{x_key}"
                              f"{_size_file_tag(cluster_size_metric) if x_key != 'current' else ''}"
                              ".png")
                    if save_dir else None),
                **settings)
    if show:
        plt.show()  # every figure pops up together
    return df, points


def _comparison_config_kwargs():
    """The shared COMPARISON_* config, as run_effect_vs_spread kwargs."""
    return dict(
        trial_types=(COMPARISON_TRIAL_TYPES or None),  # None/[] -> auto-discover
        start_session_id=COMPARISON_START_SESSION_ID,
        exclude_session_ids=COMPARISON_EXCLUDE_SESSION_IDS,
        effect_metric=COMPARISON_METRIC,
        base_required_conditions=COMPARISON_REQUIRED_CONDITIONS or None,
        exclude_other_estim=True, min_on_trials=COMPARISON_MIN_ON_TRIALS,
        aggregate_by='spec', by_polarity=True, save_dir=COMPARISON_SAVE_DIR)


def main_effect_vs_spread(x_axes=EFFECT_X_SELECTION, plots=EFFECT_PLOT_SELECTION):
    """Estim effect vs current-spread axes with the shared COMPARISON_* config. By
    default every X-axis in EFFECT_X_SELECTION × plot in EFFECT_PLOT_SELECTION; pass
    subsets for fewer, e.g. main_effect_vs_spread(('ratio',), ('smooth_z',))."""
    return run_effect_vs_spread(x_axes, plots, **_comparison_config_kwargs())


def main_effect_vs_ratio():
    """The original ratio figures: smoothed signed effect and P(effect>0) vs the
    current : half-distance ratio."""
    return main_effect_vs_spread(('ratio',), ('smooth_effect', 'smooth_rate'))


def main():
    """Current-spread-vs-tuning grid, one figure per trial type, using the shared
    COMPARISON_* config."""
    # rho above this counts as "high correlation" for the area-of-high-corr row.
    high_corr_threshold = DEFAULT_HIGH_CORR_THRESHOLD
    # Probe scales shown as columns (n_neighbors): local / half-probe / whole-probe.
    scales = DEFAULT_SCALES

    run_current_spread_vs_tuning(
        trial_types=(COMPARISON_TRIAL_TYPES or None),  # None/[] -> auto-discover
        start_session_id=COMPARISON_START_SESSION_ID,
        exclude_session_ids=COMPARISON_EXCLUDE_SESSION_IDS,
        effect_metric=COMPARISON_METRIC,
        base_required_conditions=COMPARISON_REQUIRED_CONDITIONS or None,
        scales=scales,
        threshold=high_corr_threshold,
        exclude_other_estim=True,
        min_on_trials=COMPARISON_MIN_ON_TRIALS,
        save_dir=COMPARISON_SAVE_DIR,
    )


if __name__ == '__main__':
    #   - main()                      -> current vs tuning grid (scatter)
    #   - main_half_distance()        -> correlation half-distance vs current (scatter)
    #   - main_half_distance_heatmap()-> smoothed effect field over current ×
    #                                    correlation half-distance
    #   - main_tuning_heatmap()       -> smoothed effect field of the tuning grid
    #   - main_symmetry()             -> tuning-region symmetry offset vs current
    #                                    (scatter, effect-coloured)
    #   - main_symmetry_heatmap()     -> smoothed effect field over current ×
    #                                    symmetry offset
    #   - main_corr_in_half_distance() / _heatmap() -> correlation strength within
    #                                    the half-distance vs current
    #
    # PREFERRED entry — one table, one file per Y metric in Y_METRIC_SELECTION
    # (edit that tuple / the Y_METRICS registry to choose the y-axis metric):
    #   - main_spec_metrics_heatmap() -> smoothed effect field per selected metric
    #   - main_spec_metrics()         -> effect-coloured scatter per selected metric
    #   - main_halfdist_current_vs_frequency() -> corr half-distance heatmaps with
    #                                    X = total current AND X = frequency (2 figs)
    #   - main_effect_vs_spread()     -> estim effect vs current_per_second, corr
    #                                    half-distance and their ratio: smoothed curves
    #                                    + regressions, Y = effect / P(effect>0) / z.
    #                                    Choose with EFFECT_X_SELECTION and
    #                                    EFFECT_PLOT_SELECTION, or pass subsets.
    #   - main_effect_vs_ratio()      -> just the original smoothed ratio figures
    main_effect_vs_spread()
    # main_halfdist_current_vs_frequency()
    # main_spec_metrics_heatmap()
    # main_spec_metrics()
    # main_corr_in_half_distance_heatmap()
    # main_symmetry_heatmap()
    # main_half_distance_heatmap()
    # main_half_distance()
    # main_tuning_heatmap()
    # main()
