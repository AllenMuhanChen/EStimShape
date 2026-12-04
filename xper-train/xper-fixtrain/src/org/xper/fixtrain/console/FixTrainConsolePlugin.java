package org.xper.fixtrain.console;

import org.xper.Dependency;
import org.xper.console.IConsolePlugin;
import org.xper.drawing.Context;
import org.xper.fixtrain.FixTrainStimSpec;
import org.xper.fixtrain.drawing.FixTrainDrawable;


import javax.swing.*;
import java.awt.Font;
import java.awt.GridBagConstraints;
import java.awt.GridBagLayout;
import java.awt.Insets;
import java.awt.event.KeyEvent;
import java.awt.event.MouseEvent;
import java.awt.event.MouseWheelEvent;
import java.util.LinkedList;
import java.util.List;
import java.util.Map;

public class FixTrainConsolePlugin implements IConsolePlugin {
    @Dependency
    public double MAX_CALIBRATION_DEGREE = 30;

    @Dependency
    Map<String, FixTrainDrawable<?>> fixTrainObjectMap;

    @Dependency
    FixTrainClient client;

    @Dependency
    double calibrationDegree;

    private final static double SIZE_SCALE_FACTOR = 0.1;

    private String currentStimType;
    private FixTrainDrawable<?> currentStim;
    private CyclicIterator<String> stimTypeSpecs;

    // On-screen controls (same actions as the keys). Buttons are not focusable so the
    // console's keyboard shortcuts keep working after a click.
    private JComboBox<String> stimTypeBox;
    private JLabel spacingValue;
    private JLabel sizeValue;
    private JLabel statusLabel;
    private boolean updatingPanel = false;


    @Override
    public void handleKeyStroke(KeyStroke k) {
        if (KeyStroke.getKeyStroke(KeyEvent.VK_A, 0).equals(k)){
            changeStimType(stimTypes().next());
        }
        if (KeyStroke.getKeyStroke(KeyEvent.VK_D, 0).equals(k)){
            changeStimType(stimTypes().previous());
        }
        if (KeyStroke.getKeyStroke(KeyEvent.VK_W, 0).equals(k)){
            nextCalibrationDegree();
            updateToCurrentStim();
        }
        if (KeyStroke.getKeyStroke(KeyEvent.VK_S, 0).equals(k)){
            previousCalibrationDegree();
            updateToCurrentStim();
        }
    }

    private CyclicIterator<String> stimTypes() {
        if (stimTypeSpecs == null) {
            stimTypeSpecs = new CyclicIterator<String>(fixTrainObjectMap.keySet());
            currentStimType = stimTypeSpecs.first();
        }
        return stimTypeSpecs;
    }

    private void changeStimType(String nextStimType) {
        this.currentStimType = nextStimType;
        updateToCurrentStim();
        System.out.println("Stim type changed to " + currentStimType);
    }

    private void updateToCurrentStim(){
        stimTypes();
        currentStim = fixTrainObjectMap.get(currentStimType);
        String currentStimSpec = FixTrainStimSpec.getStimSpecFromFixTrainDrawable(currentStim, calibrationDegree);
        sendToExperiment(currentStimSpec);
        refreshPanel();
    }

    /**
     * Sends the stim spec to the experiment (fixtrain.jar). If the experiment isn't running
     * the console keeps the new values and shows a message instead of throwing.
     */
    private void sendToExperiment(String stimSpec) {
        try {
            client.changeStim(stimSpec);
            setStatus(" ");
        } catch (Exception e) {
            System.out.println("FixTrain: could not send the change to the experiment: " + e.getMessage());
            setStatus("Not sent: is the experiment (fixtrain.jar) running?");
        }
    }

    @Override
    public void stopPlugin() {

    }

    @Override
    public void startPlugin() {
        stimTypes();
        refreshPanel();
    }

    @Override
    public void onSwitchToPluginAction() {

    }

    /**
     * Panel with the same controls as the keys: stimulus type (A/D), target spacing (W/S)
     * and stimulus size (mouse wheel). Works whether or not the console is in FixTrain mode (F).
     */
    @Override
    public JPanel pluginPanel() {
        stimTypes();
        JPanel panel = new JPanel(new GridBagLayout());
        panel.setBorder(BorderFactory.createTitledBorder("Fixation training"));

        stimTypeBox = new JComboBox<String>();
        for (String type : fixTrainObjectMap.keySet()) {
            stimTypeBox.addItem(displayName(type));
        }
        stimTypeBox.setFocusable(false);
        stimTypeBox.addActionListener(e -> {
            if (updatingPanel) return;
            int index = stimTypeBox.getSelectedIndex();
            stimTypes().i = index;
            changeStimType(stimTypes().get(index));
        });

        spacingValue = new JLabel();
        sizeValue = new JLabel();
        statusLabel = new JLabel(" ");
        statusLabel.setFont(statusLabel.getFont().deriveFont(Font.ITALIC));

        int row = 0;
        addRow(panel, row++, "Stimulus (A/D)", stimTypeBox, null, null);
        addRow(panel, row++, "Target spacing (W/S)", spacingValue,
                button("\u2212", () -> { previousCalibrationDegree(); updateToCurrentStim(); }),
                button("+", () -> { nextCalibrationDegree(); updateToCurrentStim(); }));
        addRow(panel, row++, "Stimulus size (wheel)", sizeValue,
                button("\u2212", () -> updateSize(-1)),
                button("+", () -> updateSize(1)));
        GridBagConstraints c = constraints(0, row);
        c.gridwidth = 4;
        panel.add(statusLabel, c);

        refreshPanel();
        return panel;
    }

    private static void addRow(JPanel panel, int row, String name, JComponent value, JButton minus, JButton plus) {
        panel.add(new JLabel(name), constraints(0, row));
        if (minus != null) panel.add(minus, constraints(1, row));
        GridBagConstraints c = constraints(2, row);
        if (minus == null) {
            c.gridx = 1;
            c.gridwidth = 3;
            c.fill = GridBagConstraints.HORIZONTAL;
        }
        panel.add(value, c);
        if (plus != null) panel.add(plus, constraints(3, row));
    }

    private static GridBagConstraints constraints(int x, int y) {
        GridBagConstraints c = new GridBagConstraints();
        c.gridx = x;
        c.gridy = y;
        c.anchor = GridBagConstraints.WEST;
        c.insets = new Insets(2, 4, 2, 4);
        return c;
    }

    private static JButton button(String text, Runnable action) {
        JButton b = new JButton(text);
        b.setFocusable(false);
        b.setMargin(new Insets(1, 8, 1, 8));
        b.addActionListener(e -> action.run());
        return b;
    }

    private static String displayName(String stimClass) {
        if (stimClass.endsWith("FixTrainRandImage")) return "Random image";
        if (stimClass.endsWith("FixTrainFixationPoint")) return "Fixation point";
        return stimClass.substring(stimClass.lastIndexOf('.') + 1);
    }

    /** Size in degrees: width for images, diameter for the fixation point. */
    private static String sizeText(Object size) {
        if (size instanceof org.xper.drawing.Coordinates2D) {
            org.xper.drawing.Coordinates2D d = (org.xper.drawing.Coordinates2D) size;
            return String.format("%.2f \u00d7 %.2f\u00b0", d.getX(), d.getY());
        }
        if (size instanceof Number) {
            return String.format("%.2f\u00b0", ((Number) size).doubleValue());
        }
        return "\u2013";
    }

    private void refreshPanel() {
        if (stimTypeBox == null) return;
        SwingUtilities.invokeLater(() -> {
            updatingPanel = true;
            try {
                stimTypeBox.setSelectedIndex(stimTypes().getPosition());
                spacingValue.setText(String.format("%.2f\u00b0", calibrationDegree));
                sizeValue.setText(sizeText(fixTrainObjectMap.get(currentStimType).getSize()));
            } finally {
                updatingPanel = false;
            }
        });
    }

    private void setStatus(String text) {
        if (statusLabel == null) return;
        SwingUtilities.invokeLater(() -> statusLabel.setText(text));
    }

    @Override
    public void drawCanvas(Context context, String devId) {

    }

    @Override
    public void handleMouseMove(int x, int y) {

    }

    @Override
    public void handleMouseWheel(MouseWheelEvent e) {
        int clicks = e.getWheelRotation();

        updateSize(clicks);
    }

    /** Each wheel notch (or +/- click) scales the current stimulus by 1.1 or 0.9. */
    private void updateSize(int clicks) {
        if (clicks != 0) {
            double scaleFactor = clicks > 0
                    ? Math.pow(1.0 + SIZE_SCALE_FACTOR, clicks)
                    : Math.pow(1.0 - SIZE_SCALE_FACTOR, -clicks);
            stimTypes();
            currentStim = fixTrainObjectMap.get(currentStimType);
            currentStim.scaleSize(scaleFactor);
            String currentStimSpec = FixTrainStimSpec.getStimSpecFromFixTrainDrawable(currentStim, calibrationDegree);
            sendToExperiment(currentStimSpec);
            refreshPanel();
            System.out.println("Size changed to " + currentStim.getSize().toString());
        }
    }


    private void nextCalibrationDegree() {
        double scaleFactor = 1.0 + SIZE_SCALE_FACTOR;
    	calibrationDegree = calibrationDegree * scaleFactor;
        if ( calibrationDegree > MAX_CALIBRATION_DEGREE) {
            calibrationDegree = MAX_CALIBRATION_DEGREE;
        }
        System.out.println("Calibration degree changed to " + calibrationDegree);
    }

    private void previousCalibrationDegree() {
        double scaleFactor = 1.0 - SIZE_SCALE_FACTOR;
        calibrationDegree = calibrationDegree * scaleFactor;
        System.out.println("Calibration degree changed to " + calibrationDegree);
    }

    @Override
    public String getPluginName() {
        return "fixation training";

    }

    @Override
    public KeyStroke getToken() {
        return KeyStroke.getKeyStroke(KeyEvent.VK_F, 0);
    }

    @Override
    public List<KeyStroke> getCommandKeys() {
        List<KeyStroke> keys = new LinkedList<KeyStroke>();
        keys.add(KeyStroke.getKeyStroke(KeyEvent.VK_A, 0));
        keys.add(KeyStroke.getKeyStroke(KeyEvent.VK_D, 0));
        keys.add(KeyStroke.getKeyStroke(KeyEvent.VK_W, 0));
        keys.add(KeyStroke.getKeyStroke(KeyEvent.VK_S, 0));
        return keys;
    }

    @Override
    public String getPluginHelp() {
        return "<html><strong>A/D</strong>: next/previous stimulus<br><strong>W/S</strong>: target spacing up/down"
                + "<br><strong>mouse wheel</strong>: stimulus size</html>";
    }

    @Override
    public void handleMouseClicked(MouseEvent e) {

    }

    public Map<String, FixTrainDrawable<?>> getFixTrainObjectMap() {
        return fixTrainObjectMap;
    }

    public void setFixTrainObjectMap(Map<String, FixTrainDrawable<?>> fixTrainObjectMap) {
        this.fixTrainObjectMap = fixTrainObjectMap;
    }

    public FixTrainClient getClient() {
        return client;
    }

    public void setClient(FixTrainClient client) {
        this.client = client;
    }

    public double getCalibrationDegree() {
        return calibrationDegree;
    }

    public void setCalibrationDegree(double calibrationDegree) {
        this.calibrationDegree = calibrationDegree;
    }

    public double getMAX_CALIBRATION_DEGREE() {
        return MAX_CALIBRATION_DEGREE;
    }

    public void setMAX_CALIBRATION_DEGREE(double MAX_CALIBRATION_DEGREE) {
        this.MAX_CALIBRATION_DEGREE = MAX_CALIBRATION_DEGREE;
    }
}