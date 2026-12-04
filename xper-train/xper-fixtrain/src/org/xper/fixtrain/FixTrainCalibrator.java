package org.xper.fixtrain;

import org.apache.commons.math.stat.descriptive.DescriptiveStatistics;
import org.xper.drawing.Coordinates2D;

import java.util.ArrayList;
import java.util.List;

/**
 * Fits the eye calibration for one eye device from successful FixTrain trials.
 *
 * Same linear model as xper's LinearMappingAlgorithm:
 *   H = H0 + Sxh * X + Syh * Y
 *   V = V0 + Sxv * X + Syv * Y
 * (X, Y = target position in degrees; H, V = eye voltage while holding fixation)
 *
 * xper's FixationCalibration solves this from the mean voltage at 5 fixed points
 * (center, left, right, up, down at one fixed calibration degree). In FixTrain the
 * calibration degree can be changed from the console during a session, so instead each
 * successful trial contributes one (X, Y, H, V) point and H and V are each fit by ordinary
 * least squares on [1, X, Y]. With a fixed calibration degree and the same number of trials
 * at every point this gives the same slopes as FixationCalibration.
 */
public class FixTrainCalibrator {

    /** minimum number of successful trials before a calibration is saved */
    public static final int MIN_TRIALS = 5;

    private final List<double[]> points = new ArrayList<>(); // {x, y, h, v}

    public void addPoint(Coordinates2D targetDegrees, double h, double v) {
        points.add(new double[]{targetDegrees.getX(), targetDegrees.getY(), h, v});
    }

    public int getTrialCount() {
        return points.size();
    }

    public static class Result {
        public final double h0, v0, sxh, sxv, syh, syv;
        public final int nTrials;

        Result(double h0, double v0, double sxh, double sxv, double syh, double syv, int nTrials) {
            this.h0 = h0;
            this.v0 = v0;
            this.sxh = sxh;
            this.sxv = sxv;
            this.syh = syh;
            this.syv = syv;
            this.nTrials = nTrials;
        }

        @Override
        public String toString() {
            return String.format("n=%d trials, h0=%.4f v0=%.4f, Sxh=%.4f Sxv=%.4f Syh=%.4f Syv=%.4f",
                    nTrials, h0, v0, sxh, sxv, syh, syv);
        }
    }

    /**
     * @return the fit, or null if there are too few trials or the targets don't
     * span both X and Y (see whyNotFittable()).
     */
    public Result fit() {
        if (whyNotFittable() != null) {
            return null;
        }
        // normal equations A^T A b = A^T y with A = [1, x, y]
        double[][] ata = new double[3][3];
        double[] ath = new double[3];
        double[] atv = new double[3];
        for (double[] p : points) {
            double[] row = {1, p[0], p[1]};
            for (int i = 0; i < 3; i++) {
                for (int j = 0; j < 3; j++) {
                    ata[i][j] += row[i] * row[j];
                }
                ath[i] += row[i] * p[2];
                atv[i] += row[i] * p[3];
            }
        }
        double[] bh = solve3(ata, ath);
        double[] bv = solve3(ata, atv);
        if (bh == null || bv == null) {
            return null;
        }
        Result r = new Result(bh[0], bv[0], bh[1], bv[1], bh[2], bv[2], points.size());
        double det = r.syv * r.sxh - r.syh * r.sxv;
        if (!isValid(det) || Math.abs(det) < 1e-12) {
            return null;
        }
        for (double d : new double[]{r.h0, r.v0, r.sxh, r.sxv, r.syh, r.syv}) {
            if (!isValid(d)) return null;
        }
        return r;
    }

    /** @return null if fittable, otherwise a reason. */
    public String whyNotFittable() {
        if (points.size() < MIN_TRIALS) {
            return "only " + points.size() + " successful trials with eye data (need " + MIN_TRIALS + ")";
        }
        boolean hasX = false, hasY = false;
        for (double[] p : points) {
            if (Math.abs(p[0]) > 1e-9) hasX = true;
            if (Math.abs(p[1]) > 1e-9) hasY = true;
        }
        if (!hasX) return "no successful trials at a left/right point";
        if (!hasY) return "no successful trials at an up/down point";
        if (solve3(normalMatrix(), new double[]{0, 0, 0}) == null) {
            return "target positions don't span both X and Y";
        }
        return null;
    }

    public String summary() {
        StringBuilder sb = new StringBuilder();
        sb.append(points.size()).append(" successful trials with eye data");
        return sb.toString();
    }

    private double[][] normalMatrix() {
        double[][] ata = new double[3][3];
        for (double[] p : points) {
            double[] row = {1, p[0], p[1]};
            for (int i = 0; i < 3; i++)
                for (int j = 0; j < 3; j++)
                    ata[i][j] += row[i] * row[j];
        }
        return ata;
    }

    /** Cramer's rule for a 3x3 system; null if singular. */
    static double[] solve3(double[][] m, double[] b) {
        double det = det3(m);
        double scale = 0;
        for (double[] row : m) for (double d : row) scale = Math.max(scale, Math.abs(d));
        if (scale == 0 || Math.abs(det) < 1e-9 * scale * scale * scale) {
            return null;
        }
        double[] x = new double[3];
        for (int c = 0; c < 3; c++) {
            double[][] mc = new double[3][3];
            for (int i = 0; i < 3; i++) {
                for (int j = 0; j < 3; j++) {
                    mc[i][j] = (j == c) ? b[i] : m[i][j];
                }
            }
            x[c] = det3(mc) / det;
        }
        return x;
    }

    static double det3(double[][] m) {
        return m[0][0] * (m[1][1] * m[2][2] - m[1][2] * m[2][1])
                - m[0][1] * (m[1][0] * m[2][2] - m[1][2] * m[2][0])
                + m[0][2] * (m[1][0] * m[2][1] - m[1][1] * m[2][0]);
    }

    /** Same outlier rule as xper's FixationCalibration: drop samples > 1.5 IQR from the median. */
    public static DescriptiveStatistics removeOutliers(DescriptiveStatistics stat) {
        DescriptiveStatistics result = DescriptiveStatistics.newInstance();
        double median = stat.getPercentile(50);
        double range = stat.getPercentile(75) - stat.getPercentile(25);
        for (double d : stat.getValues()) {
            if (range <= 0 || Math.abs(d - median) < 1.5 * range) {
                result.addValue(d);
            }
        }
        return result;
    }

    private static boolean isValid(double v) {
        return !(Double.isInfinite(v) || Double.isNaN(v));
    }
}
