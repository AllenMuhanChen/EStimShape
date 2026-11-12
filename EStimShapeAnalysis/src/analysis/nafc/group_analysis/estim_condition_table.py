"""
One flat table of every EStimEffects condition, with everything you might want to
filter / group / compare on as its own column — the data layer behind
estim_condition_explorer_gui (and usable from scripts).

EStimEffects rows are keyed by a JSON condition dict that (since conditions were
keyed by estim_spec_id) only holds the behavioural conditions + estim_spec_id. This
expands that dict into columns and joins on, per (session, estim spec):
  - estim parameters from EStimParameters over the active channels (a1 > 0):
    num_channels plus every parameter column (waveform, pulse train incl.
    post_trigger_delay / refractory period, amp settle, charge recovery) — see
    SPEC_PARAM_COLUMNS. Uniform across a spec's active channels under the current
    paradigm; MIN is taken, and a1 is the MAX
  - pulse timing: pulse_period_us / pulse_rate_hz (true time between pulses: level
    trigger -> refractory + trigger delay, edge trigger -> pulse train period) and
    total_current_per_pulse (a1 × num_channels)
  - current spread (optional, slower): current_per_second and, for every
    cluster-size metric in cluster_size_metrics (correlation half-distance,
    ρ extent, ...), the size and the current : size ratio — see spread_columns
  - session-level metrics from EStimShapeSessionData (lineage_score,
    avg_distance_scaled_correlation), if present
Keys already present in a row's condition dict (older rows) are kept as stored.

summarize_groups() reproduces average_estim_groups_by_condition's statistic for any
grouping: per group, the mean of per-session mean effects ± SEM across sessions,
and a p-value against the grand null built the same way from the stored
EStimPermutationTests null distributions (mean over a session's conditions, then
over sessions).
"""

import json
import math
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).parents[3]))

from clat.util.connection import Connection
from src.analysis.nafc.group_analysis.analyze_estim_by_condition import (
    METRIC_PCT_HYPOTHESIZED, METRIC_PCT_HYP_VS_DELTA)

METRICS = (METRIC_PCT_HYPOTHESIZED, METRIC_PCT_HYP_VS_DELTA)

# Core (non-condition) columns of the table.
EFFECT_COL = 'effect_size'
ON_COL, OFF_COL = 'on_pct', 'off_pct'
N_ON_COL, N_OFF_COL = 'n_on', 'n_off'
CORE_COLUMNS = ('session_id', 'conditions', EFFECT_COL, ON_COL, OFF_COL,
                N_ON_COL, N_OFF_COL)

# every EStimParameters column except a1 (taken as MAX) and the keys / channel
SPEC_PARAM_COLUMNS = ('shape', 'polarity', 'd1', 'd2', 'dp', 'a2',
                      'pulse_repetition', 'num_repetitions', 'pulse_train_period',
                      'post_stim_refractory_period', 'trigger_edge_or_level',
                      'post_trigger_delay',
                      'enable_amp_settle', 'pre_stim_amp_settle', 'post_stim_amp_settle',
                      'maintain_amp_settle_during_pulse_train',
                      'enable_charge_recovery', 'post_stim_charge_recovery_on',
                      'post_stim_charge_recovery_off')
# current spread columns of the default metric; every other cluster-size metric adds
# its own '<name>_um' / 'ratio_<name>' pair (spread_columns)
SPREAD_COLUMNS = ('current_per_second', 'corr_half_distance_um', 'ratio')
SESSION_METRIC_COLUMNS = ('lineage_score', 'avg_distance_scaled_correlation')


def list_algorithm_labels():
    conn = Connection("allen_data_repository")
    conn.execute("SELECT DISTINCT algorithm_label FROM EStimEffects ORDER BY algorithm_label")
    return [r[0] for r in conn.fetch_all()]


def _fetch_effect_rows(algorithm_label, metric):
    conn = Connection("allen_data_repository")
    conn.execute(
        "SELECT session_id, conditions, effect_size, estim_on_pct_hypothesized, "
        "estim_off_pct_hypothesized, estim_on_n_trials, estim_off_n_trials "
        "FROM EStimEffects WHERE effect_size IS NOT NULL "
        "AND algorithm_label = %s AND metric = %s", (algorithm_label, metric))
    return pd.DataFrame(conn.fetch_all(), columns=list(CORE_COLUMNS))


def _expand_conditions(df):
    """One column per key of the condition JSON (missing keys -> NaN)."""
    conds = pd.DataFrame([json.loads(c) for c in df['conditions']], index=df.index)
    for col in conds.columns:
        if col in df.columns:
            raise ValueError(f"condition key {col!r} clashes with a core column")
    out = pd.concat([df, conds], axis=1)
    if 'estim_spec_id' in out.columns:
        out['estim_spec_id'] = pd.to_numeric(out['estim_spec_id'], errors='coerce')
    return out


def _fetch_spec_params(session_ids):
    """DataFrame keyed (session_id, estim_spec_id) of active-channel estim params."""
    if not session_ids:
        return pd.DataFrame(columns=['session_id', 'estim_spec_id'])
    conn = Connection("allen_data_repository")
    cols = ", ".join(f"MIN({c}) AS {c}" for c in SPEC_PARAM_COLUMNS)
    placeholders = ', '.join(['%s'] * len(session_ids))
    conn.execute(
        f"SELECT session_id, estim_spec_id, COUNT(DISTINCT channel) AS num_channels, "
        f"MAX(a1) AS a1, {cols} FROM EStimParameters "
        f"WHERE a1 > 0 AND session_id IN ({placeholders}) "
        "GROUP BY session_id, estim_spec_id", tuple(session_ids))
    names = ['session_id', 'estim_spec_id', 'num_channels', 'a1', *SPEC_PARAM_COLUMNS]
    out = pd.DataFrame(conn.fetch_all(), columns=names)
    out['estim_spec_id'] = pd.to_numeric(out['estim_spec_id'])
    return out


def spread_columns(metric_name):
    """(size column, ratio column) of one cluster-size metric in the table. The
    original half-distance keeps its old names (corr_half_distance_um, ratio)."""
    if metric_name == 'half_distance':
        return 'corr_half_distance_um', 'ratio'
    return f'{metric_name}_um', f'ratio_{metric_name}'


def _fetch_spread(session_ids, corr_method='spearman', metrics=None):
    """DataFrame keyed (session_id, estim_spec_id) with current_per_second and, for
    every cluster-size metric (cluster_size_metrics.CLUSTER_SIZE_METRICS, or the names
    in `metrics`), its size and current : size ratio — see spread_columns for the
    column names. Sessions that fail are skipped. corr_method: 'spearman' | 'pearson'
    for the channel correlations the sizes are built from."""
    # heavy modules (probe geometry, tuning metrics): import only when asked for
    from src.analysis.nafc.group_analysis import cluster_size_metrics as csm
    names = list(metrics) if metrics else list(csm.CLUSTER_SIZE_METRICS)
    cols = ['current_per_second'] + [c for n in names for c in spread_columns(n)]
    rows = {}
    for sid in session_ids:
        try:
            spread = {n: csm.get_spec_spread(sid, n, corr_method) for n in names}
        except Exception as exc:
            print(f"  {sid}: current spread failed ({type(exc).__name__}: {exc}); skipped")
            continue
        for n, by_spec in spread.items():
            size_col, ratio_col = spread_columns(n)
            for spec, (c, size, ratio) in by_spec.items():
                row = rows.setdefault((sid, int(spec)), {
                    'session_id': sid, 'estim_spec_id': int(spec),
                    'current_per_second': c})
                row[size_col], row[ratio_col] = size, ratio
    return pd.DataFrame(list(rows.values()), columns=['session_id', 'estim_spec_id', *cols])


def _fetch_session_metrics():
    conn = Connection("allen_data_repository")
    try:
        conn.execute(f"SELECT session_id, {', '.join(SESSION_METRIC_COLUMNS)} "
                     "FROM EStimShapeSessionData")
    except Exception as exc:
        print(f"  session metrics unavailable ({type(exc).__name__}: {exc})")
        return pd.DataFrame(columns=['session_id'])
    return pd.DataFrame(conn.fetch_all(), columns=['session_id', *SESSION_METRIC_COLUMNS])


def _join_fill(df, extra, keys):
    """Left-join extra on keys; columns already in df keep their stored values and
    only have their gaps filled from extra."""
    if extra is None or len(extra) == 0:
        return df
    merged = df.merge(extra, on=keys, how='left', suffixes=('', '__new'))
    for col in [c for c in merged.columns if c.endswith('__new')]:
        base = col[:-len('__new')]
        merged[base] = merged[base].where(merged[base].notna(), merged[col])
        merged = merged.drop(columns=col)
    return merged


def load_condition_table(algorithm_label='none', metric=METRIC_PCT_HYPOTHESIZED, *,
                         with_spread=True, session_ids=None):
    """Every EStimEffects condition for (algorithm_label, metric) as a DataFrame,
    one row per condition, with the condition keys, estim parameters, current
    spread (if with_spread) and session metrics as columns. session_ids optionally
    limits the sessions loaded."""
    df = _fetch_effect_rows(algorithm_label, metric)
    if session_ids is not None:
        df = df[df['session_id'].isin(set(session_ids))]
    df = df.reset_index(drop=True)
    print(f"EStimEffects ({algorithm_label!r}, {metric!r}): {len(df)} conditions in "
          f"{df['session_id'].nunique()} sessions")
    if len(df) == 0:
        return df
    for col in (EFFECT_COL, ON_COL, OFF_COL, N_ON_COL, N_OFF_COL):
        df[col] = pd.to_numeric(df[col], errors='coerce')
    df = _expand_conditions(df)
    sessions = sorted(df['session_id'].unique().tolist())
    if 'estim_spec_id' in df.columns:
        df = _join_fill(df, _fetch_spec_params(sessions), ['session_id', 'estim_spec_id'])
        if with_spread:
            print("Computing current spread (cluster sizes) per session…")
            df = _join_fill(df, _fetch_spread(sessions), ['session_id', 'estim_spec_id'])
        df = _add_pulse_timing(df)
    df = _join_fill(df, _fetch_session_metrics(), ['session_id'])
    return df


def _add_pulse_timing(df):
    """pulse_period_us / pulse_rate_hz (the TRUE time between pulses) and
    total_current_per_pulse, from the joined estim parameters — computed with
    estim_hyperparameters.pulse_rate_hz, the same rule current_per_second uses:
      Level trigger (held, re-triggering single pulses):
          period = post_stim_refractory_period + post_trigger_delay
      Edge trigger (one specified train):  period = pulse_train_period
    current_per_second is filled from these too where the spread step didn't
    provide it (e.g. with_spread=False)."""
    from src.analysis.nafc.estim_hyperparameters import pulse_rate_hz

    def col(name):
        return df[name] if name in df.columns else pd.Series([None] * len(df), index=df.index)

    rates = [pulse_rate_hz(trig, train, refr, delay) for trig, train, refr, delay in
             zip(col('trigger_edge_or_level'), col('pulse_train_period'),
                 col('post_stim_refractory_period'), col('post_trigger_delay'))]
    df['pulse_rate_hz'] = pd.to_numeric(pd.Series(rates, index=df.index), errors='coerce')
    df['pulse_period_us'] = 1e6 / df['pulse_rate_hz']
    df['total_current_per_pulse'] = (pd.to_numeric(col('a1'), errors='coerce')
                                     * pd.to_numeric(col('num_channels'), errors='coerce'))
    derived_cps = df['total_current_per_pulse'] * df['pulse_rate_hz']
    if 'current_per_second' in df.columns:
        df['current_per_second'] = pd.to_numeric(df['current_per_second'], errors='coerce')
        df['current_per_second'] = df['current_per_second'].fillna(derived_cps)
    else:
        df['current_per_second'] = derived_cps
    return df


def load_permutation_nulls(algorithm_label='none', metric=METRIC_PCT_HYPOTHESIZED,
                           session_ids=None):
    """{(session_id, conditions JSON): null distribution array} from
    EStimPermutationTests for this algorithm_label / metric."""
    conn = Connection("allen_data_repository")
    query = ("SELECT session_id, conditions, null_distribution FROM EStimPermutationTests "
             "WHERE algorithm_label = %s AND metric = %s AND null_distribution IS NOT NULL")
    params = [algorithm_label, metric]
    if session_ids:
        query += f" AND session_id IN ({', '.join(['%s'] * len(session_ids))})"
        params += list(session_ids)
    conn.execute(query, tuple(params))
    return {(sid, cond): np.asarray(json.loads(null), dtype=float)
            for sid, cond, null in conn.fetch_all() if null}


def _mean_of_arrays(arrays):
    """Element-wise mean, truncated to the shortest array (n_permutations may differ)."""
    n = min(len(a) for a in arrays)
    return np.mean([a[:n] for a in arrays], axis=0)


def grand_null(group_df, nulls):
    """Grand null of a group's mean-of-session-means: each session's condition nulls
    averaged, then averaged over sessions. None if no condition has a null."""
    session_nulls = []
    for _, sdf in group_df.groupby('session_id'):
        arrs = [nulls[k] for k in zip(sdf['session_id'], sdf['conditions']) if k in nulls]
        if arrs:
            session_nulls.append(_mean_of_arrays(arrs))
    return _mean_of_arrays(session_nulls) if session_nulls else None


def p_value(observed, null, alternative='two-sided'):
    if null is None or len(null) == 0 or not np.isfinite(observed):
        return None
    if alternative == 'greater':
        return float(np.mean(null >= observed))
    if alternative == 'less':
        return float(np.mean(null <= observed))
    return float(np.mean(np.abs(null) >= abs(observed)))


def _sem(values):
    values = np.asarray(values, dtype=float)
    return float(np.std(values) / np.sqrt(len(values))) if len(values) else np.nan


def summarize_groups(df, group_cols, nulls=None, alternative='two-sided'):
    """One row per combination of group_cols: n_conditions, n_sessions, effect
    (mean of per-session mean effects) ± effect_sem, the same for ON% / OFF%, trial
    totals, and the permutation p-value (None without nulls) with its null size n_null. group_cols may be []
    (one group of everything)."""
    group_cols = list(group_cols)
    groups = df.groupby(group_cols, dropna=False, sort=True, observed=True) if group_cols else [((), df)]
    rows = []
    for key, gdf in groups:
        key = key if isinstance(key, tuple) else (key,)
        per_session = gdf.groupby('session_id')[[EFFECT_COL, ON_COL, OFF_COL]].mean()
        effect = float(per_session[EFFECT_COL].mean())
        row = dict(zip(group_cols, key))
        null = grand_null(gdf, nulls) if nulls is not None and alternative else None
        row.update({
            'n_conditions': len(gdf), 'n_sessions': len(per_session),
            'effect': effect, 'effect_sem': _sem(per_session[EFFECT_COL]),
            'on': float(per_session[ON_COL].mean()), 'on_sem': _sem(per_session[ON_COL]),
            'off': float(per_session[OFF_COL].mean()), 'off_sem': _sem(per_session[OFF_COL]),
            'n_on_trials': int(gdf[N_ON_COL].sum()), 'n_off_trials': int(gdf[N_OFF_COL].sum()),
            'p': p_value(effect, null, alternative) if null is not None else None,
            # null size: the smallest nonzero p is 1 / n_null
            'n_null': len(null) if null is not None else None,
        })
        rows.append(row)
    return pd.DataFrame(rows)


def significance_marker(p):
    if p is None or not np.isfinite(p):
        return ''
    return '***' if p < 0.001 else '**' if p < 0.01 else '*' if p < 0.05 else 'ns'


# ---------------------------------------------------------------------------
# Pairwise comparison of two groups
# ---------------------------------------------------------------------------

PAIRWISE_N_PERM = 5000


def pairwise_label_permutation(df, label_col, a, b, n_perm=PAIRWISE_N_PERM, seed=0):
    """Test whether group a's effect differs from group b's (rows of df with
    label_col == a / b), using the bars' own statistic: mean of per-session mean
    effects of a minus that of b.

    Null (labels a / b exchangeable), permuting at the level the data allow:
      - a session with conditions in BOTH groups: the a / b labels are shuffled
        among its conditions (group sizes kept), so its session-level offset stays
        on both sides;
      - sessions with only ONE group: their session means are shuffled between a
        and b as whole sessions (how many sessions are a-only / b-only kept).
    So every pair is testable, but sessions — not conditions — stay the unit: when
    no session has both groups the test is a session-level permutation, and with
    few sessions its smallest attainable p is large (see n_arrangements).

    Returns {'diff', 'p' (two-sided, (k+1)/(n_perm+1); None if the data allow only
    one arrangement), 'n_sessions_a', 'n_sessions_b', 'n_shared', 'n_arrangements'
    (distinct relabellings, capped at 1e9)}."""
    rng = np.random.default_rng(seed)
    sub = df[df[label_col].isin([a, b])]
    obs_a, obs_b = [], []
    null_a = np.zeros(n_perm)
    null_b = np.zeros(n_perm)
    single_means, single_is_a = [], []
    n_shared = 0
    log_arrangements = 0.0
    for _, sdf in sub.groupby('session_id'):
        e = sdf[EFFECT_COL].to_numpy(dtype=float)
        is_a = (sdf[label_col] == a).to_numpy(dtype=bool)
        n_a = int(is_a.sum())
        n_b = len(e) - n_a
        if n_a:
            obs_a.append(e[is_a].mean())
        if n_b:
            obs_b.append(e[~is_a].mean())
        if n_a and n_b:
            n_shared += 1
            log_arrangements += math.log(math.comb(len(e), n_a))
            # a random a/b relabelling per permutation, keeping n_a conditions as a
            ranks = rng.random((n_perm, len(e))).argsort(axis=1).argsort(axis=1)
            mask = ranks < n_a
            null_a += (mask * e).sum(axis=1) / n_a
            null_b += (~mask * e).sum(axis=1) / n_b
        else:
            single_means.append(e.mean())
            single_is_a.append(bool(n_a))
    out = {'diff': np.nan, 'p': None, 'n_sessions_a': len(obs_a),
           'n_sessions_b': len(obs_b), 'n_shared': n_shared, 'n_arrangements': 1}
    if not obs_a or not obs_b:
        return out
    out['diff'] = float(np.mean(obs_a) - np.mean(obs_b))
    if single_means:
        m = np.asarray(single_means)
        k_a = int(np.sum(single_is_a))
        log_arrangements += math.log(math.comb(len(m), k_a))
        # shuffle which single-group sessions count as a (k_a of them stay a)
        ranks = rng.random((n_perm, len(m))).argsort(axis=1).argsort(axis=1)
        as_a = ranks < k_a
        null_a += (as_a * m).sum(axis=1)
        null_b += (~as_a * m).sum(axis=1)
    out['n_arrangements'] = int(min(round(math.exp(log_arrangements)), 1e9))
    if out['n_arrangements'] > 1:
        null = null_a / len(obs_a) - null_b / len(obs_b)
        k = int(np.sum(np.abs(null) >= abs(out['diff']) - 1e-12))
        out['p'] = (k + 1) / (n_perm + 1)
    return out


def pairwise_welch(df, label_col, a, b, equal_var=False):
    """Welch's (unequal-variance; equal_var=True: Student's, pooled-variance)
    t-test between group a and group b on their
    per-session mean effects — one value per session per group, the same numbers
    the bars and their SEMs are built from. Sessions need not appear in both
    groups. Treats a session in both groups as two independent values (no
    pairing). Needs >= 2 sessions per group, else p is None.

    Returns {'diff', 'p' (two-sided), 't', 'n_sessions_a', 'n_sessions_b',
    'n_shared'}."""
    from scipy import stats as sp_stats
    sub = df[df[label_col].isin([a, b])]
    means = sub.groupby(['session_id', label_col], observed=True)[EFFECT_COL].mean()
    means = means.reset_index()
    va = means.loc[means[label_col] == a, EFFECT_COL].to_numpy(dtype=float)
    vb = means.loc[means[label_col] == b, EFFECT_COL].to_numpy(dtype=float)
    shared = (set(means.loc[means[label_col] == a, 'session_id'])
              & set(means.loc[means[label_col] == b, 'session_id']))
    out = {'diff': np.nan, 'p': None, 't': np.nan, 'n_sessions_a': len(va),
           'n_sessions_b': len(vb), 'n_shared': len(shared)}
    if len(va) and len(vb):
        out['diff'] = float(va.mean() - vb.mean())
    if len(va) >= 2 and len(vb) >= 2:
        t, p = sp_stats.ttest_ind(va, vb, equal_var=equal_var)
        if np.isfinite(p):
            out['t'], out['p'] = float(t), float(p)
    return out


def pairwise_student(df, label_col, a, b):
    """Student's (equal-variance) t-test on per-session mean effects; otherwise
    as pairwise_welch."""
    return pairwise_welch(df, label_col, a, b, equal_var=True)


def holm(p_values):
    """Holm-Bonferroni adjusted p-values (same order; None / NaN stay None)."""
    idx = [i for i, p in enumerate(p_values) if p is not None and np.isfinite(p)]
    adjusted = [None] * len(p_values)
    m = len(idx)
    running = 0.0
    for rank, i in enumerate(sorted(idx, key=lambda i: p_values[i])):
        running = max(running, min(1.0, (m - rank) * p_values[i]))
        adjusted[i] = running
    return adjusted
