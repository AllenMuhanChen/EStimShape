package org.xper.fixtrain.app;

import org.springframework.config.java.context.JavaConfigApplicationContext;
import org.xper.allen.nafc.experiment.RewardButtonExperimentRunner;
import org.xper.fixtrain.FixTrainConfig;
import org.xper.util.FileUtil;

/**
 * Experiment (monkey screen) side of FixTrain. Built into fixtrain.jar.
 */
public class FixTrainExperiment {
	public static void main(String[] args) {
		JavaConfigApplicationContext context = new JavaConfigApplicationContext(
				FileUtil.loadConfigClass("fixcal.config_class", FixTrainConfig.class));
		RewardButtonExperimentRunner runner = context.getBean(RewardButtonExperimentRunner.class);
		runner.run();
	}
}
