package org.xper.fixtrain;

import org.junit.Test;
import org.xper.drawing.Coordinates2D;

import java.util.Random;

import static org.junit.Assert.*;

public class FixTrainCalibratorTest {

    /** Fake eye data from a known calibration, with the calibration degree changed mid-session. */
    @Test
    public void recovers_known_calibration_when_calibration_degree_changes() {
        double h0 = 0.3, v0 = -0.2, sxh = 0.11, sxv = 0.01, syh = -0.02, syv = 0.09;
        double[][] unitPoints = {{0, 0}, {1, 0}, {-1, 0}, {0, 1}, {0, -1}};
        Random rand = new Random(1);

        FixTrainCalibrator calibrator = new FixTrainCalibrator();
        for (double degree : new double[]{10, 7.5, 5}) {
            for (int rep = 0; rep < 4; rep++) {
                for (double[] p : unitPoints) {
                    double x = p[0] * degree, y = p[1] * degree;
                    double h = h0 + sxh * x + syh * y + rand.nextGaussian() * 0.005;
                    double v = v0 + sxv * x + syv * y + rand.nextGaussian() * 0.005;
                    calibrator.addPoint(new Coordinates2D(x, y), h, v);
                }
            }
        }

        FixTrainCalibrator.Result r = calibrator.fit();
        assertNotNull(r);
        assertEquals(h0, r.h0, 0.01);
        assertEquals(v0, r.v0, 0.01);
        assertEquals(sxh, r.sxh, 0.002);
        assertEquals(sxv, r.sxv, 0.002);
        assertEquals(syh, r.syh, 0.002);
        assertEquals(syv, r.syv, 0.002);
    }

    @Test
    public void does_not_fit_without_vertical_points() {
        FixTrainCalibrator calibrator = new FixTrainCalibrator();
        for (int i = 0; i < 10; i++) {
            calibrator.addPoint(new Coordinates2D(5 * (i % 3 - 1), 0), 0.1 * i, 0);
        }
        assertNull(calibrator.fit());
        assertNotNull(calibrator.whyNotFittable());
    }

    @Test
    public void does_not_fit_with_too_few_trials() {
        FixTrainCalibrator calibrator = new FixTrainCalibrator();
        calibrator.addPoint(new Coordinates2D(5, 0), 1, 0);
        calibrator.addPoint(new Coordinates2D(0, 5), 0, 1);
        assertNull(calibrator.fit());
    }
}
