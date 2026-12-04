package org.xper.fixtrain;

import org.apache.commons.math.stat.descriptive.DescriptiveStatistics;
import org.lwjgl.opengl.GL11;
import org.xper.Dependency;
import org.xper.classic.TrialEventListener;
import org.xper.classic.vo.TrialContext;
import org.xper.drawing.AbstractTaskScene;
import org.xper.drawing.Context;
import org.xper.drawing.Coordinates2D;
import org.xper.drawing.Drawable;
import org.xper.experiment.ExperimentTask;
import org.xper.experiment.listener.ExperimentEventListener;
import org.xper.eye.EyeMonitor;
import org.xper.eye.listener.EyeDeviceMessageListener;
import org.xper.fixcal.FixCalEventListener;
import org.xper.fixtrain.drawing.FixTrainDrawable;
import org.xper.fixtrain.drawing.FixTrainFixationPoint;
import org.xper.util.DbUtil;
import org.xper.util.EventUtil;

import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.atomic.AtomicBoolean;

public class FixTrainScene extends AbstractTaskScene implements TrialEventListener,
        EyeDeviceMessageListener,
        ExperimentEventListener {

    @Dependency
    Map<String, FixTrainDrawable<?>> fixTrainObjectMap;

    @Dependency
    List<FixCalEventListener> fixCalEventListeners;

    @Dependency
    EyeMonitor eyeMonitor;

    @Dependency
    double calibrationDegree;

    /** device id => SystemVar name of the eye mapping parameters (sxh, sxv, syh, syv) */
    @Dependency
    HashMap<String, String> deviceDbVariableMap;

    /** device id => SystemVar name of the eye zero (h0, v0) */
    @Dependency
    HashMap<String, String> eyeZeroDbVariableMap;

    @Dependency
    DbUtil dbUtil;

    /** if false, the calibration is computed and printed but not written to SystemVar */
    @Dependency
    boolean saveCalibration = true;

    private FixTrainStimSpec spec;

    /*
     * Calibration (see FixTrainCalibrator). Eye voltages are recorded while the monkey holds
     * fixation (fixationSucceed -> trialComplete). Each successful trial adds one
     * (target position in degrees, median-filtered mean voltage) pair per eye device.
     */
    private static final int MIN_SAMPLE_COUNT = 10;
    private final AtomicBoolean recordEyeReading = new AtomicBoolean(false);
    private final Map<String, DescriptiveStatistics[]> currentTrialStat = new HashMap<>();
    private final Map<String, FixTrainCalibrator> calibrators = new HashMap<>();
    private Coordinates2D currentTargetDegrees = new Coordinates2D(0, 0);

    private final Coordinates2D[] calibrationPoints = new Coordinates2D[] {
            new Coordinates2D(0, 0), new Coordinates2D(1, 0),
            new Coordinates2D(-1, 0), new Coordinates2D(0, 1),
            new Coordinates2D(0, -1) };
    private int currentPointIndex = 0;
    private final AtomicBoolean trialSucceed = new AtomicBoolean(false);

    @Override
    public Drawable getFixation() {
        return new Drawable() {
            @Override
            public void draw(Context context) {
                drawFixation(context);
            }
        };
    }

    private void drawFixation(Context context) {
        FixTrainDrawable<?> obj = currentFixationPoint();
        if (obj != null) {
            GL11.glStencilFunc(GL11.GL_EQUAL, 0, 0);
            obj.draw(context);

        }
    }

    private FixTrainDrawable<?> currentFixationPoint() {
        String objClass;
        if (spec != null) {
            objClass = spec.getStimClass();
        } else {
            objClass = FixTrainFixationPoint.class.getName();
        }
        return fixTrainObjectMap.get(objClass);
    }

    @Override
    public void setTask(ExperimentTask task) {

    }

    @Override
    public void trialInit(long timestamp, TrialContext context) {

    }

    @Override
    public void trialStart(long timestamp, TrialContext context) {
        trialSucceed.set(false);
        recordEyeReading.set(false);
        for (DescriptiveStatistics[] stat : currentTrialStat.values()) {
            stat[0] = DescriptiveStatistics.newInstance();
            stat[1] = DescriptiveStatistics.newInstance();
        }
        if (spec==null) { //first trial of the experiment won't have a spec yet
            //and there's no previous trialStop to set this info.
            updateFixationSpec(context);
        }
        fireCalibrationPointSetupEvent(timestamp, context);
    }

    private void updateFixationSpec(TrialContext context) {
        ExperimentTask task = context.getCurrentTask();
        spec = FixTrainStimSpec.fromXml(task.getStimSpec());
        if (spec != null) {
            FixTrainDrawable<?> obj = currentFixationPoint();
            if (obj != null) {
                obj.setSpec(spec.getStimSpec());
            }

        }
    }

    private void fireCalibrationPointSetupEvent(long timestamp, TrialContext context) {
        double x = calibrationPoints[currentPointIndex].getX()
                * calibrationDegree;
        double y = calibrationPoints[currentPointIndex].getY()
                * calibrationDegree;
        currentTargetDegrees = new Coordinates2D(x, y);
        EventUtil.fireCalibrationPointSetupEvent(timestamp,
                fixCalEventListeners, new Coordinates2D(x, y), context);
    }

    @Override
    public void trialStop(long timestamp, TrialContext context) {
        recordEyeReading.set(false);
        if (trialSucceed.get()) {
            addTrialToCalibration();
        }
        updateFixationSpec(context);
        if (trialSucceed.get()) {
            setupCalibrationPoint();
        }
    }

    private void addTrialToCalibration() {
        for (Map.Entry<String, DescriptiveStatistics[]> ent : currentTrialStat.entrySet()) {
            DescriptiveStatistics[] stat = ent.getValue();
            if (stat[0].getN() >= MIN_SAMPLE_COUNT && stat[1].getN() >= MIN_SAMPLE_COUNT) {
                double h = FixTrainCalibrator.removeOutliers(stat[0]).getMean();
                double v = FixTrainCalibrator.removeOutliers(stat[1]).getMean();
                calibrators.get(ent.getKey()).addPoint(currentTargetDegrees, h, v);
            }
        }
    }

    @Override
    public void experimentStart(long timestamp) {
        currentTrialStat.clear();
        calibrators.clear();
        if (deviceDbVariableMap != null) {
            for (String id : deviceDbVariableMap.keySet()) {
                currentTrialStat.put(id, new DescriptiveStatistics[]{
                        DescriptiveStatistics.newInstance(), DescriptiveStatistics.newInstance()});
                calibrators.put(id, new FixTrainCalibrator());
            }
        }
        setupCalibrationPoint();
    }

    private void setupCalibrationPoint() {
        if (spec!=null) {
            calibrationDegree = spec.getCalibrationDegree();
        }
        double x = calibrationPoints[currentPointIndex].getX()
                * calibrationDegree;
        double y = calibrationPoints[currentPointIndex].getY()
                * calibrationDegree;
        Coordinates2D calibrationPointPositionDegrees = new Coordinates2D(x, y);
        currentFixationPoint().next(calibrationPointPositionDegrees);
        eyeMonitor.setEyeWinCenter(calibrationPointPositionDegrees);
    }

    @Override
    public void trialComplete(long timestamp, TrialContext context) {
        recordEyeReading.set(false);
        currentPointIndex = (currentPointIndex + 1) % calibrationPoints.length;
        trialSucceed.set(true);
    }



    @Override
    public void drawStimulus(Context context) {

    }

    @Override
    public void fixationPointOn(long timestamp, TrialContext context) {

    }

    @Override
    public void initialEyeInFail(long timestamp, TrialContext context) {
        recordEyeReading.set(false);
    }

    @Override
    public void initialEyeInSucceed(long timestamp, TrialContext context) {

    }

    @Override
    public void eyeInHoldFail(long timestamp, TrialContext context) {
        recordEyeReading.set(false);
    }

    @Override
    public void fixationSucceed(long timestamp, TrialContext context) {
        recordEyeReading.set(true);
    }

    @Override
    public void eyeInBreak(long timestamp, TrialContext context) {
        recordEyeReading.set(false);
    }

    @Override
    public void experimentStop(long timestamp) {
        for (Map.Entry<String, FixTrainCalibrator> ent : calibrators.entrySet()) {
            String id = ent.getKey();
            FixTrainCalibrator calibrator = ent.getValue();
            System.out.println("----------------------------- FixTrain calibration: " + id + " -----------------------------");
            System.out.println(calibrator.summary());
            FixTrainCalibrator.Result result = calibrator.fit();
            if (result == null) {
                System.out.println("NOT SAVED for " + id + ": " + calibrator.whyNotFittable());
                continue;
            }
            System.out.println(result);
            if (!saveCalibration) {
                System.out.println("NOT SAVED for " + id + ": fixtrain.save_calibration=false");
                continue;
            }
            String varName = deviceDbVariableMap.get(id);
            dbUtil.writeSystemVar(varName, 0, String.valueOf(result.sxh), timestamp);
            dbUtil.writeSystemVar(varName, 1, String.valueOf(result.sxv), timestamp);
            dbUtil.writeSystemVar(varName, 2, String.valueOf(result.syh), timestamp);
            dbUtil.writeSystemVar(varName, 3, String.valueOf(result.syv), timestamp);
            String eyeZeroName = eyeZeroDbVariableMap.get(id);
            dbUtil.writeSystemVar(eyeZeroName, 0, String.valueOf(result.h0), timestamp);
            dbUtil.writeSystemVar(eyeZeroName, 1, String.valueOf(result.v0), timestamp);
            dbUtil.writeExpLog(timestamp, "FixTrain calibration saved for " + id + ": " + result);
            System.out.println("SAVED calibration for " + id + " to SystemVar.");
        }
    }

    @Override
    public void eyeDeviceMessage(long timestamp, String id, Coordinates2D volt, Coordinates2D degree) {
        if (recordEyeReading.get()) {
            DescriptiveStatistics[] stat = currentTrialStat.get(id);
            if (stat != null) {
                stat[0].addValue(volt.getX());
                stat[1].addValue(volt.getY());
            }
        }
    }


    private void setDefaultSpec(FixTrainDrawable drawable){
        drawable.setSpec("");
    }

    public Map<String, FixTrainDrawable<?>> getFixTrainObjectMap() {
        return fixTrainObjectMap;
    }

    public void setFixTrainObjectMap(Map<String, FixTrainDrawable<?>> fixTrainObjectMap) {
        this.fixTrainObjectMap = fixTrainObjectMap;
    }


    public List<FixCalEventListener> getFixCalEventListeners() {
        return fixCalEventListeners;
    }

    public void setFixCalEventListeners(List<FixCalEventListener> fixCalEventListeners) {
        this.fixCalEventListeners = fixCalEventListeners;
    }

    public EyeMonitor getEyeMonitor() {
        return eyeMonitor;
    }

    public void setEyeMonitor(EyeMonitor eyeMonitor) {
        this.eyeMonitor = eyeMonitor;
    }

    public HashMap<String, String> getDeviceDbVariableMap() {
        return deviceDbVariableMap;
    }

    public void setDeviceDbVariableMap(HashMap<String, String> deviceDbVariableMap) {
        this.deviceDbVariableMap = deviceDbVariableMap;
    }

    public HashMap<String, String> getEyeZeroDbVariableMap() {
        return eyeZeroDbVariableMap;
    }

    public void setEyeZeroDbVariableMap(HashMap<String, String> eyeZeroDbVariableMap) {
        this.eyeZeroDbVariableMap = eyeZeroDbVariableMap;
    }

    public DbUtil getDbUtil() {
        return dbUtil;
    }

    public void setDbUtil(DbUtil dbUtil) {
        this.dbUtil = dbUtil;
    }

    public boolean isSaveCalibration() {
        return saveCalibration;
    }

    public void setSaveCalibration(boolean saveCalibration) {
        this.saveCalibration = saveCalibration;
    }

    public double getCalibrationDegree() {
        return calibrationDegree;
    }

    public void setCalibrationDegree(double calibrationDegree) {
        this.calibrationDegree = calibrationDegree;
    }
}