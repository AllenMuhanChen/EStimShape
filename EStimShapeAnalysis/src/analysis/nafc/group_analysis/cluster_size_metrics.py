"""
Cluster-size metrics: one place that defines HOW the size of the cluster around an
estim spec's channels is measured (µm), so every analysis can pick a metric by name
and the current : cluster-size ratio is built the same way everywhere.

Every analysis that uses a cluster size or the ratio reads it through:
    get_spec_cluster_sizes(session_id, metric, corr_method)
        -> {estim_spec_id: size µm or None}
    get_spec_ratios(session_id, metric, corr_method)
        -> {estim_spec_id: current_per_second / size  ((µA·Hz)/µm) or None}
    get_spec_spread(session_id, metric, corr_method)
        -> {estim_spec_id: (current_per_second, size, ratio)}
`metric` is a name from CLUSTER_SIZE_METRICS (e.g. 'half_distance') or a metric
object with custom parameters, e.g. RhoExtent(rho_threshold=0.6).

Metrics (all per estim spec, from the session's channel correlations of
ga_mean_response vectors, Spearman by default):

  'half_distance'  (the original, unchanged)  Pool ρ(estim channel, other channel)
      against distance, bin by probe pitch, and read off where the profile falls
      halfway from its near-field level to its far-field baseline. Relative to the
      spec's own near/far levels. See plot_current_spread_vs_tuning._half_distance_for_spec.

  'rho_extent'  Fixed-ρ contiguous extent, the same rule as
      plot_cluster_correlation_spread but centred on the spec's estim channels
      instead of the GA channels. Reference response = the estim channels' responses,
      each z-scored across stimuli, averaged. Each probe channel is correlated with
      that reference; starting at the top-most (bottom-most) estim channel, walk up
      (down) and stop after n_misses_to_stop channels in a row with ρ below
      rho_threshold. Size = distance between the upper and lower boundary channels
      (edge to edge, so it includes the estim channels' own span). This is a
      DIAMETER, where the half-distance is a radius-like distance, so ratios from the
      two metrics are on different scales.

To add a metric: subclass ClusterSizeMetric, implement compute_for_spec, and add an
instance to CLUSTER_SIZE_METRICS.
"""

import numpy as np

DEFAULT_CLUSTER_SIZE_METRIC = 'half_distance'
CORR_METRIC_NAME = 'channel_corr'


# ---------------------------------------------------------------- metrics

def _key_from(name, params):
    """'name' or 'name__k1v1_k2v2' (sorted params), safe for filenames."""
    if not params:
        return name
    parts = [f"{k}{v:g}" if isinstance(v, (int, float)) and not isinstance(v, bool)
             else f"{k}{v}" for k, v in sorted(params.items())]
    return name + "__" + "_".join(parts)


class ClusterSizeMetric:
    """Base class. `name` is the registry key; `label` the axis label (µm);
    `short` a few words for titles. `params` (dict) identifies the configuration, so
    two metrics with different parameters are cached and labelled separately."""
    name = 'base'
    label = 'cluster size (µm)'
    short = 'cluster size'

    def __init__(self, **params):
        self.params = params

    @property
    def key(self):
        """Unique, filename-safe id of this metric + its parameters."""
        return _key_from(self.name, self.params)

    def compute_for_spec(self, corr_metric, estim_channels, channels_with_data, coords,
                         *, pitch, corr_method='spearman', exclude_other_estim=True):
        """Size (µm) for one spec, or None if undefined."""
        raise NotImplementedError

    def __repr__(self):
        return f"{type(self).__name__}({self.params})"


class HalfDistance(ClusterSizeMetric):
    """Correlation half-distance (the original metric). Parameters default to
    plot_current_spread_vs_tuning's DEFAULT_* values; only non-default ones are kept
    in `params`, so the default instance's key is just 'half_distance'."""
    name = 'half_distance'
    label = 'corr half-distance (µm)'
    short = 'corr half-distance'

    def __init__(self, far_fraction=None, near_bins=None, bin_agg=None, smoothing=None):
        given = dict(far_fraction=far_fraction, near_bins=near_bins, bin_agg=bin_agg,
                     smoothing=smoothing)
        super().__init__(**{k: v for k, v in given.items() if v is not None})

    def _resolved(self):
        from src.analysis.nafc.group_analysis import plot_current_spread_vs_tuning as cs
        p = dict(far_fraction=cs.DEFAULT_FAR_FRACTION, near_bins=cs.DEFAULT_NEAR_BINS,
                 bin_agg=cs.DEFAULT_BIN_AGG, smoothing=cs.DEFAULT_SMOOTHING)
        p.update(self.params)
        return p

    @property
    def key(self):
        # drop params equal to the defaults, so equivalent configs share a key
        from src.analysis.nafc.group_analysis import plot_current_spread_vs_tuning as cs
        defaults = dict(far_fraction=cs.DEFAULT_FAR_FRACTION,
                        near_bins=cs.DEFAULT_NEAR_BINS, bin_agg=cs.DEFAULT_BIN_AGG,
                        smoothing=cs.DEFAULT_SMOOTHING)
        extra = {k: v for k, v in self.params.items() if defaults.get(k) != v}
        return _key_from(self.name, extra)

    def compute_for_spec(self, corr_metric, estim_channels, channels_with_data, coords,
                         *, pitch, corr_method='spearman', exclude_other_estim=True):
        from src.analysis.nafc.group_analysis import plot_current_spread_vs_tuning as cs
        return cs._half_distance_for_spec(
            corr_metric, estim_channels, channels_with_data, coords,
            exclude_other_estim=exclude_other_estim, pitch=pitch, **self._resolved())


class RhoExtent(ClusterSizeMetric):
    """Fixed-ρ contiguous extent around the estim channels (see module docstring)."""
    name = 'rho_extent'
    short = 'ρ extent'

    def __init__(self, rho_threshold=0.5, n_misses_to_stop=2):
        super().__init__(rho_threshold=float(rho_threshold),
                         n_misses_to_stop=int(n_misses_to_stop))

    @property
    def key(self):
        defaults = {'rho_threshold': 0.5, 'n_misses_to_stop': 2}
        return _key_from(self.name, {k: v for k, v in self.params.items()
                                     if defaults.get(k) != v})

    @property
    def label(self):
        return f"ρ ≥ {self.params['rho_threshold']:g} extent (µm)"

    def compute_for_spec(self, corr_metric, estim_channels, channels_with_data, coords,
                         *, pitch, corr_method='spearman', exclude_other_estim=True):
        from src.analysis.nafc.group_analysis.compute_estim_neighbor_scores import (
            channel_to_str)
        from src.analysis.nafc.group_analysis.plot_cluster_correlation_spread import (
            contiguous_extent, correlate, zscore_average)
        matrix = getattr(corr_metric, '_matrix', None)
        if not matrix:
            return None
        # probe channels top -> bottom (highest y first), with their y position
        chans = sorted(channels_with_data, key=lambda c: -float(coords[c][1]))
        channel_strs = [channel_to_str(c) for c in chans]
        positions = [float(coords[c][1]) for c in chans]
        estim_strs = [channel_to_str(e) for e in estim_channels
                      if e in channels_with_data and channel_to_str(e) in matrix]
        if not estim_strs:
            return None
        target = zscore_average(matrix, estim_strs)
        if len(target) < 3:
            return None
        other_estim = ({channel_to_str(e) for e in estim_channels} - set(estim_strs)
                       if exclude_other_estim else set())
        rho_n = {}
        for ch in channel_strs:
            if ch in other_estim or ch not in matrix:
                continue
            rho_n[ch] = correlate(matrix[ch], target, corr_method)
        ext = contiguous_extent(channel_strs, positions, rho_n, set(estim_strs),
                                rho_threshold=self.params['rho_threshold'],
                                n_misses_to_stop=self.params['n_misses_to_stop'])
        return None if ext is None else ext['extent_total_um']


# Registry: name -> default instance. Analyses pick one by name.
CLUSTER_SIZE_METRICS = {
    'half_distance': HalfDistance(),
    'rho_extent': RhoExtent(),
}


def resolve_metric(metric=None):
    """A ClusterSizeMetric from a registry name, an instance, or None (the default)."""
    if metric is None:
        metric = DEFAULT_CLUSTER_SIZE_METRIC
    if isinstance(metric, ClusterSizeMetric):
        return metric
    if metric not in CLUSTER_SIZE_METRICS:
        raise ValueError(f"unknown cluster size metric {metric!r}; "
                         f"choose from {list(CLUSTER_SIZE_METRICS)}")
    return CLUSTER_SIZE_METRICS[metric]


def size_label(metric=None):
    """Axis label of the cluster size, e.g. 'corr half-distance (µm)'."""
    return resolve_metric(metric).label


def ratio_label(metric=None):
    """Axis label of the current : cluster-size ratio."""
    return f"current_per_second ÷ {resolve_metric(metric).short}  ((µA·Hz)/µm)"


def metric_suffix(metric=None):
    """'' for the default metric, else '__<key>' — append to output filenames so runs
    with different metrics never overwrite each other."""
    m = resolve_metric(metric)
    return '' if m.key == DEFAULT_CLUSTER_SIZE_METRIC else '__' + m.key


# ---------------------------------------------------------------- session data

_PREP_CACHE = {}       # (session_id, corr_method) -> prepared session (last one only)
_SIZE_CACHE = {}       # (session_id, metric key, corr_method, exclude_other_estim) -> sizes
_CURRENT_CACHE = {}    # session_id -> {spec: current_per_second}


def _prepare_session(session_id, corr_method):
    """(corr_metric, channels_with_data, coords, pitch, estim_by_spec) or None.
    Keeps only the most recent session in memory (response matrices are large)."""
    key = (session_id, corr_method)
    if key not in _PREP_CACHE:
        from src.analysis.nafc.group_analysis import plot_current_spread_vs_tuning as cs
        from src.analysis.nafc.group_analysis.compute_estim_neighbor_scores import (
            prepare_session_metrics)
        from src.cluster.cluster_isolation_score import (
            fetch_active_estim_channels_by_spec)
        _PREP_CACHE.clear()
        metrics, channels_with_data, coords = prepare_session_metrics(
            session_id, corr_method=corr_method)
        prep = None
        if metrics is not None:
            corr_metric = next((m for m in metrics if m.name == CORR_METRIC_NAME), None)
            if corr_metric is None:
                print(f"  {session_id}: no '{CORR_METRIC_NAME}' metric available; skipping")
            else:
                prep = (corr_metric, channels_with_data, coords, cs._probe_pitch(coords),
                        fetch_active_estim_channels_by_spec(session_id))
        _PREP_CACHE[key] = prep
    return _PREP_CACHE[key]


def get_spec_cluster_sizes(session_id, metric=None, corr_method='spearman',
                           exclude_other_estim=True):
    """{estim_spec_id: cluster size (µm) or None} for one session. Cached per
    (session, metric + parameters, corr_method) for the life of this Python process."""
    m = resolve_metric(metric)
    key = (session_id, m.key, corr_method, bool(exclude_other_estim))
    if key not in _SIZE_CACHE:
        prep = _prepare_session(session_id, corr_method)
        out = {}
        if prep is not None:
            corr_metric, channels_with_data, coords, pitch, estim_by_spec = prep
            for spec_id, estim_channels in estim_by_spec.items():
                v = m.compute_for_spec(corr_metric, estim_channels, channels_with_data,
                                       coords, pitch=pitch, corr_method=corr_method,
                                       exclude_other_estim=exclude_other_estim)
                out[int(spec_id)] = (float(v) if v is not None and np.isfinite(v)
                                     else None)
        _SIZE_CACHE[key] = out
    return dict(_SIZE_CACHE[key])


def _current_per_second(session_id, spec_ids):
    have = _CURRENT_CACHE.setdefault(session_id, {})
    missing = [s for s in spec_ids if int(s) not in have]
    if missing:
        from src.analysis.nafc.group_analysis.analyze_estim_isolation_effect import (
            _fetch_current_per_second)
        got = _fetch_current_per_second([(session_id, int(s)) for s in missing])
        for s in missing:
            have[int(s)] = got.get((session_id, int(s)))
    return {int(s): have[int(s)] for s in spec_ids}


def get_spec_spread(session_id, metric=None, corr_method='spearman',
                    exclude_other_estim=True):
    """{estim_spec_id: (current_per_second, size µm, ratio)}; any piece may be None.
    ratio = current_per_second / size, None if either is missing or size <= 0."""
    sizes = get_spec_cluster_sizes(session_id, metric, corr_method, exclude_other_estim)
    cps = _current_per_second(session_id, list(sizes))
    out = {}
    for spec, size in sizes.items():
        c = cps.get(int(spec))
        ok = (size is not None and c is not None and np.isfinite(c) and size > 0)
        out[int(spec)] = (c, size, float(c) / float(size) if ok else None)
    return out


def get_spec_ratios(session_id, metric=None, corr_method='spearman',
                    exclude_other_estim=True):
    """{estim_spec_id: current_per_second / cluster size, or None}."""
    return {spec: r for spec, (_, _, r) in
            get_spec_spread(session_id, metric, corr_method, exclude_other_estim).items()}


def clear_caches():
    """Forget every cached session / size / current (e.g. after the DB changed)."""
    _PREP_CACHE.clear()
    _SIZE_CACHE.clear()
    _CURRENT_CACHE.clear()
