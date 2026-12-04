package org.xper.fixtrain.console;

import javax.swing.JPanel;

import org.xper.allen.fixcal.RewardButtonExperimentConsole;
import org.xper.console.IConsolePlugin;

/**
 * Reward-button console that also shows the plugins' on-screen panels
 * (RewardButtonExperimentConsole itself doesn't add them), so the FixTrain controls
 * appear as buttons under the console instead of being keyboard-only.
 */
public class FixTrainExperimentConsole extends RewardButtonExperimentConsole {
	private static final long serialVersionUID = 1L;

	@Override
	public void initComponents() {
		super.initComponents();
		for (IConsolePlugin p : getConsolePlugins()) {
			JPanel panel = p.pluginPanel();
			if (panel != null) {
				getContentPane().add(panel);
			}
		}
		getContentPane().revalidate();
		pack();
	}
}
