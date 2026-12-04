package org.xper.fixtrain.app;

import javax.swing.UIManager;

import org.springframework.config.java.context.JavaConfigApplicationContext;
import org.xper.allen.fixcal.RewardButtonExperimentConsole;
import org.xper.exception.XGLException;
import org.xper.fixtrain.FixTrainConfig;
import org.xper.util.FileUtil;

/**
 * Console (operator) side of FixTrain. Built into fixtrain_console.jar, started by shellScripts/cFixTrain.
 */
public class FixTrainConsole {
	public static void main(String[] args) {
		try {
			UIManager.setLookAndFeel(UIManager.getSystemLookAndFeelClassName());
		} catch (Exception e) {
			throw new XGLException(e);
		}
		JavaConfigApplicationContext context = new JavaConfigApplicationContext(
				FileUtil.loadConfigClass("fixcal.config_class", FixTrainConfig.class));
		RewardButtonExperimentConsole console = context.getBean(RewardButtonExperimentConsole.class);
		console.run();
	}
}
