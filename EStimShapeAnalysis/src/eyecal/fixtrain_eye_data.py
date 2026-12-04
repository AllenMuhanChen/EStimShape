"""
Data side of the FixTrain manual eye calibration (fixtrain_calibration_gui.py).

Reads one monkey's FixTrain database (allen_fixtrain_<monkey>):
  - sessions: each ExperimentStart -> ExperimentStop in BehMsg
  - trials: CalibrationPointSetup (target position, deg) at trial start, then the image is up
    from FixationPointOn until the first of TrialComplete / EyeInBreak / EyeInHoldFail /
    InitialEyeInFail / TrialStop
  - eye samples: raw voltages (EyeDeviceMessage in BehMsgEye) while the image is up

and reads / writes the eye calibration in SystemVar.

Calibration model (same as xper's LinearMappingAlgorithm):
  H = H0 + Sxh * X + Syh * Y
  V = V0 + Sxv * X + Syv * Y
  (X, Y = position in deg; H, V = eye voltage)
SystemVar: xper_<eye>_iscan_mapping_algorithm_parameter [0..3] = Sxh, Sxv, Syh, Syv
           xper_<eye>_iscan_eye_zero [0..1] = H0, V0
"""
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, List, Optional, Tuple

import numpy as np

EYE_IDS = ["leftIscan", "rightIscan"]
_EYE_PREFIX = {"leftIscan": "left", "rightIscan": "right"}

IMAGE_OFF_TYPES = ("TrialComplete", "EyeInBreak", "EyeInHoldFail", "InitialEyeInFail", "TrialStop")
TRIAL_TYPES = ("ExperimentStart", "ExperimentStop", "CalibrationPointSetup", "FixationPointOn") + IMAGE_OFF_TYPES

_EYE_RE = re.compile(r"<id>\s*(\w+)\s*</id>.*?<volt>\s*<x>\s*([-0-9.eE]+)\s*</x>\s*<y>\s*([-0-9.eE]+)\s*</y>",
                     re.S)
_POS_RE = re.compile(r"<fixationPosition>\s*<x>\s*([-0-9.eE]+)\s*</x>\s*<y>\s*([-0-9.eE]+)\s*</y>", re.S)
_CLASS_RE = re.compile(r"<stimClass>\s*([\w.$]+)\s*</stimClass>")


# ----------------------------------------------------------------------------------------------
# Calibration
# ----------------------------------------------------------------------------------------------
@dataclass
class Calibration:
    h0: float
    v0: float
    sxh: float
    sxv: float
    syh: float
    syv: float

    @staticmethod
    def identity() -> "Calibration":
        return Calibration(0.0, 0.0, 1.0, 0.0, 0.0, 1.0)

    def deg_to_volt(self, xy_deg: np.ndarray) -> np.ndarray:
        xy = np.atleast_2d(xy_deg)
        h = self.h0 + self.sxh * xy[:, 0] + self.syh * xy[:, 1]
        v = self.v0 + self.sxv * xy[:, 0] + self.syv * xy[:, 1]
        return np.column_stack([h, v])

    def volt_to_deg(self, hv: np.ndarray) -> np.ndarray:
        hv = np.atleast_2d(hv)
        m = np.array([[self.sxh, self.syh], [self.sxv, self.syv]])
        offset = hv - np.array([self.h0, self.v0])
        return np.linalg.solve(m, offset.T).T

    def __str__(self):
        return (f"H0={self.h0:.4f}  V0={self.v0:.4f}\n"
                f"Sxh={self.sxh:.4f}  Sxv={self.sxv:.4f}\n"
                f"Syh={self.syh:.4f}  Syv={self.syv:.4f}")


def fit_calibration(targets_deg: List[Tuple[float, float]], centroids_volt: List[Tuple[float, float]]) -> Calibration:
    """
    Least-squares fit of the linear model to hand-placed centroids (one per target position).
    Needs at least 3 targets that are not on one line (e.g. centre + one left/right + one up/down);
    with exactly 3 it is an exact solve.
    """
    if len(targets_deg) != len(centroids_volt):
        raise ValueError("Need one centroid per target")
    if len(targets_deg) < 3:
        raise ValueError(f"Need centroids for at least 3 targets (have {len(targets_deg)})")
    xy = np.asarray(targets_deg, dtype=float)
    hv = np.asarray(centroids_volt, dtype=float)
    a = np.column_stack([np.ones(len(xy)), xy])
    if np.linalg.matrix_rank(a) < 3:
        raise ValueError("Targets with centroids are all on one line: add a target off that line "
                         "(e.g. an up/down point if you only have left/right)")
    bh = np.linalg.lstsq(a, hv[:, 0], rcond=None)[0]
    bv = np.linalg.lstsq(a, hv[:, 1], rcond=None)[0]
    cal = Calibration(h0=bh[0], v0=bv[0], sxh=bh[1], syh=bh[2], sxv=bv[1], syv=bv[2])
    if abs(cal.sxh * cal.syv - cal.syh * cal.sxv) < 1e-12:
        raise ValueError("Fit is degenerate (centroids collapse onto a line)")
    return cal


# ----------------------------------------------------------------------------------------------
# Sessions and trials
# ----------------------------------------------------------------------------------------------
@dataclass
class Session:
    start: int  # tstamp, microseconds
    stop: int
    n_trials: int

    def label(self) -> str:
        t0 = datetime.fromtimestamp(self.start / 1e6)
        t1 = datetime.fromtimestamp(self.stop / 1e6)
        return f"{t0:%Y-%m-%d  %H:%M}-{t1:%H:%M}   ({self.n_trials} trials)"


@dataclass
class Trial:
    target: Tuple[float, float]  # deg
    stim_class: str
    image_on: int  # tstamp, us
    image_off: int
    completed: bool


@dataclass
class EyeData:
    """Eye samples while the image was up, for one eye."""
    hv: np.ndarray  # (n, 2) volts
    target: np.ndarray  # (n, 2) deg, target of the trial each sample came from
    completed: np.ndarray  # (n,) bool, whether that trial was completed
    trial_index: np.ndarray  # (n,)
    ms_after_on: np.ndarray = None  # (n,) ms since the image came on
    ms_before_off: np.ndarray = None  # (n,) ms until the image went off

    def subset(self, keep: np.ndarray) -> "EyeData":
        return EyeData(self.hv[keep], self.target[keep], self.completed[keep], self.trial_index[keep],
                       self.ms_after_on[keep], self.ms_before_off[keep])

    def targets(self) -> List[Tuple[float, float]]:
        uniq = {tuple(float(v) for v in np.round(t, 3)) for t in self.target}
        return sorted(uniq, key=lambda t: (np.hypot(*t), np.arctan2(t[1], t[0])))


def find_sessions(behmsg_rows: List[Tuple[int, str, str]]) -> List[Session]:
    """behmsg_rows: (tstamp, type, msg) sorted by tstamp, types at least ExperimentStart/Stop + CalibrationPointSetup."""
    sessions = []
    start = None
    n = 0
    last_t = None
    for t, typ, _ in behmsg_rows:
        if typ == "ExperimentStart":
            if start is not None:  # previous run never stopped (crash)
                sessions.append(Session(start, last_t, n))
            start, n = t, 0
        elif typ == "ExperimentStop" and start is not None:
            sessions.append(Session(start, t, n))
            start = None
        elif typ == "CalibrationPointSetup" and start is not None:
            n += 1
        last_t = t
    if start is not None:
        sessions.append(Session(start, last_t, n))
    return [s for s in sessions if s.n_trials > 0]


def parse_trials(behmsg_rows: List[Tuple[int, str, str]]) -> List[Trial]:
    trials = []
    current = None  # (target, class)
    image_on = None
    for t, typ, msg in behmsg_rows:
        if typ == "CalibrationPointSetup":
            m = _POS_RE.search(msg or "")
            c = _CLASS_RE.search(msg or "")
            current = ((float(m.group(1)), float(m.group(2))) if m else None,
                       c.group(1).split(".")[-1] if c else "")
            image_on = None
        elif typ == "FixationPointOn" and current is not None and current[0] is not None:
            image_on = t
        elif typ in IMAGE_OFF_TYPES and image_on is not None:
            trials.append(Trial(current[0], current[1], image_on, t, typ == "TrialComplete"))
            image_on = None
            current = None
    return trials


def parse_eye_rows(eye_rows: List[Tuple[int, str]], eye_id: str) -> Tuple[np.ndarray, np.ndarray]:
    """eye_rows: (tstamp, msg) of EyeDeviceMessage. Returns tstamps (n,), volts (n, 2) for eye_id."""
    ts, hv = [], []
    for t, msg in eye_rows:
        m = _EYE_RE.search(msg)
        if m and m.group(1) == eye_id:
            ts.append(t)
            hv.append((float(m.group(2)), float(m.group(3))))
    return np.asarray(ts, dtype=np.int64), np.asarray(hv, dtype=float).reshape(-1, 2)


def assign_samples_to_trials(ts: np.ndarray, hv: np.ndarray, trials: List[Trial]) -> EyeData:
    keep_hv, keep_target, keep_done, keep_idx, keep_on, keep_off = [], [], [], [], [], []
    if len(ts):
        order = np.argsort(ts)
        ts, hv = ts[order], hv[order]
        for i, tr in enumerate(trials):
            lo = np.searchsorted(ts, tr.image_on, side="left")
            hi = np.searchsorted(ts, tr.image_off, side="right")
            if hi <= lo:
                continue
            keep_hv.append(hv[lo:hi])
            keep_target.append(np.tile(tr.target, (hi - lo, 1)))
            keep_done.append(np.full(hi - lo, tr.completed))
            keep_idx.append(np.full(hi - lo, i))
            keep_on.append((ts[lo:hi] - tr.image_on) / 1000.0)
            keep_off.append((tr.image_off - ts[lo:hi]) / 1000.0)
    if not keep_hv:
        return empty_eye_data()
    return EyeData(np.vstack(keep_hv), np.vstack(keep_target), np.concatenate(keep_done),
                   np.concatenate(keep_idx), np.concatenate(keep_on), np.concatenate(keep_off))


def empty_eye_data() -> EyeData:
    return EyeData(np.zeros((0, 2)), np.zeros((0, 2)), np.zeros(0, bool), np.zeros(0, int), np.zeros(0), np.zeros(0))


# ----------------------------------------------------------------------------------------------
# Database
# ----------------------------------------------------------------------------------------------
class FixTrainDb:
    """MySQL access to one FixTrain database."""

    def __init__(self, database: str, host: str, user: str, password: str):
        self.database = database
        self.config = dict(host=host, user=user, password=password, database=database)

    def _connect(self):
        import mysql.connector
        return mysql.connector.connect(**self.config)

    def _query(self, sql, params=()):
        conn = self._connect()
        try:
            cur = conn.cursor()
            cur.execute(sql, params)
            return cur.fetchall()
        finally:
            conn.close()

    def behmsg(self, types, t0: Optional[int] = None, t1: Optional[int] = None) -> List[Tuple[int, str, str]]:
        placeholders = ", ".join(["%s"] * len(types))
        sql = f"SELECT tstamp, type, msg FROM BehMsg WHERE type IN ({placeholders})"
        params = list(types)
        if t0 is not None:
            sql += " AND tstamp BETWEEN %s AND %s"
            params += [t0, t1]
        return [(int(t), typ, msg) for t, typ, msg in self._query(sql + " ORDER BY tstamp", params)]

    def eye_messages(self, t0: int, t1: int) -> List[Tuple[int, str]]:
        rows = self._query("SELECT tstamp, msg FROM BehMsgEye WHERE type = 'EyeDeviceMessage' "
                           "AND tstamp BETWEEN %s AND %s ORDER BY tstamp", (t0, t1))
        return [(int(t), msg) for t, msg in rows]

    def delete_session(self, session: "Session") -> Tuple[int, int]:
        """Deletes the session's BehMsg and BehMsgEye rows (its ExperimentStart..ExperimentStop range).
        SystemVar (calibrations) is not touched. Returns (BehMsg rows, BehMsgEye rows) deleted."""
        conn = self._connect()
        try:
            cur = conn.cursor()
            cur.execute("DELETE FROM BehMsg WHERE tstamp BETWEEN %s AND %s", (session.start, session.stop))
            n_beh = cur.rowcount
            cur.execute("DELETE FROM BehMsgEye WHERE tstamp BETWEEN %s AND %s", (session.start, session.stop))
            n_eye = cur.rowcount
            conn.commit()
        finally:
            conn.close()
        return n_beh, n_eye

    def read_calibration(self, eye_id: str) -> Calibration:
        prefix = _EYE_PREFIX[eye_id]
        rows = self._query(
            "SELECT name, arr_ind, val FROM SystemVar s WHERE name IN (%s, %s) AND tstamp = "
            "(SELECT MAX(tstamp) FROM SystemVar s2 WHERE s2.name = s.name AND s2.arr_ind = s.arr_ind)",
            (f"xper_{prefix}_iscan_mapping_algorithm_parameter", f"xper_{prefix}_iscan_eye_zero"))
        vals = {(name, int(i)): float(v) for name, i, v in rows}
        p = f"xper_{prefix}_iscan_mapping_algorithm_parameter"
        z = f"xper_{prefix}_iscan_eye_zero"
        try:
            return Calibration(h0=vals[(z, 0)], v0=vals[(z, 1)], sxh=vals[(p, 0)], sxv=vals[(p, 1)],
                               syh=vals[(p, 2)], syv=vals[(p, 3)])
        except KeyError as e:
            raise RuntimeError(f"{self.database}: calibration SystemVar missing {e}")

    def write_calibration(self, eye_id: str, cal: Calibration) -> int:
        """Adds new SystemVar rows (newest tstamp wins, older calibrations stay as history)."""
        prefix = _EYE_PREFIX[eye_id]
        tstamp = int(time.time() * 1e6)
        p = f"xper_{prefix}_iscan_mapping_algorithm_parameter"
        z = f"xper_{prefix}_iscan_eye_zero"
        rows = [(p, 0, tstamp, repr(cal.sxh)), (p, 1, tstamp, repr(cal.sxv)),
                (p, 2, tstamp, repr(cal.syh)), (p, 3, tstamp, repr(cal.syv)),
                (z, 0, tstamp, repr(cal.h0)), (z, 1, tstamp, repr(cal.v0))]
        conn = self._connect()
        try:
            cur = conn.cursor()
            cur.executemany("INSERT INTO SystemVar (name, arr_ind, tstamp, val) VALUES (%s, %s, %s, %s)", rows)
            conn.commit()
        finally:
            conn.close()
        return tstamp


def load_sessions(db: FixTrainDb) -> List[Session]:
    return find_sessions(db.behmsg(("ExperimentStart", "ExperimentStop", "CalibrationPointSetup")))


def load_eye_data(db: FixTrainDb, sessions: List[Session], eye_ids=tuple(EYE_IDS)) -> Dict[str, EyeData]:
    """Eye samples while the image was up, from all the given sessions, for each eye (one DB read)."""
    parts = {eye: [] for eye in eye_ids}
    n_trials = 0
    for s in sessions:
        trials = parse_trials(db.behmsg(TRIAL_TYPES, s.start, s.stop))
        rows = db.eye_messages(s.start, s.stop)
        for eye in eye_ids:
            ts, hv = parse_eye_rows(rows, eye)
            d = assign_samples_to_trials(ts, hv, trials)
            d.trial_index = d.trial_index + n_trials
            parts[eye].append(d)
        n_trials += len(trials)
    fields = ("hv", "target", "completed", "trial_index", "ms_after_on", "ms_before_off")
    return {eye: (EyeData(*(np.concatenate([getattr(d, f) for d in ds]) for f in fields)) if ds else empty_eye_data())
            for eye, ds in parts.items()}
