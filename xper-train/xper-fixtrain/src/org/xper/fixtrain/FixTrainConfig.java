package org.xper.fixtrain;

import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.config.java.annotation.*;
import org.springframework.config.java.annotation.valuesource.SystemPropertiesValueSource;
import org.springframework.config.java.plugin.context.AnnotationDrivenConfig;
import org.springframework.config.java.util.DefaultScopes;
import org.xper.acq.mock.SocketSamplingDeviceServer;
import org.xper.allen.fixcal.RewardButtonExperimentConsole;
import org.xper.allen.fixcal.RewardButtonExperimentConsoleModel;
import org.xper.allen.nafc.experiment.RewardButtonExperimentRunner;
import org.xper.allen.nafc.experiment.RewardButtonExperimentRunnerClient;
import org.xper.classic.JuiceController;
import org.xper.classic.TrialEventListener;
import org.xper.classic.TrialExperimentMessageHandler;
import org.xper.classic.vo.SlideTrialExperimentState;
import org.xper.config.AcqConfig;
import org.xper.config.BaseConfig;
import org.xper.config.ClassicConfig;
import org.xper.console.ExperimentMessageReceiver;
import org.xper.console.IConsolePlugin;
import org.xper.drawing.Coordinates2D;
import org.xper.drawing.RGBColor;
import org.xper.drawing.object.BlankScreen;
import org.xper.experiment.TaskDataSource;
import org.xper.experiment.listener.ExperimentEventListener;
import org.xper.experiment.listener.MessageDispatcherController;
import org.xper.experiment.mock.NullTaskDoneCache;
import org.xper.eye.listener.EyeDeviceMessageListener;
import org.xper.eye.mapping.MappingAlgorithm;
import org.xper.eye.vo.EyeDeviceReading;
import org.xper.eye.vo.EyeWindow;
import org.xper.fixcal.FixCalEventListener;
import org.xper.fixcal.FixCalMessageDispatcher;
import org.xper.fixtrain.console.FixTrainClient;
import org.xper.fixtrain.console.FixTrainConsolePlugin;
import org.xper.fixtrain.drawing.FixTrainDrawable;
import org.xper.fixtrain.drawing.FixTrainFixationPoint;
import org.xper.fixtrain.drawing.FixTrainRandImage;
import org.xper.juice.Juice;
import org.xper.juice.mock.NullDynamicJuice;

import java.util.*;

@Configuration(defaultLazy= Lazy.TRUE)
@SystemPropertiesValueSource
@AnnotationDrivenConfig
@Import(ClassicConfig.class)
public class FixTrainConfig {
    @Autowired
    ClassicConfig classicConfig;
    @Autowired
    AcqConfig acqConfig;
    @Autowired
    BaseConfig baseConfig;


    @ExternalValue("fixtrain.image_directory")
    public String imageDirectory;

    @ExternalValue("fixtrain.default_size")
    public double defaultSize;

    @ExternalValue("fixtrain.calibration_degree")
    public double calibrationDegree;

    @ExternalValue("fixtrain.juice")
    public boolean juiceEnabled;

    /** write the calibration fitted during the session to SystemVar when the experiment is stopped */
    @ExternalValue("fixtrain.save_calibration")
    public boolean saveCalibration;

    @Bean
    /*
     * Note: fixTrainObjectMap is not shared between console and experiment. They will have asynchronous
     * states
     *
     * To change which object is the default, change the order of the map (first = default)
     */
    public Map<String, FixTrainDrawable<?>> fixTrainObjectMap() {
        Map<String, FixTrainDrawable<?>> map = new LinkedHashMap<>();
        map.put(FixTrainRandImage.class.getName(), defaultRandImage());
        map.put(FixTrainFixationPoint.class.getName(), defaultFixationPoint());
        return map;
    }

    @Bean
    public FixTrainRandImage defaultRandImage() {
        return new FixTrainRandImage(imageDirectory, new Coordinates2D(defaultSize, defaultSize));
    }

    @Bean
    public FixTrainFixationPoint defaultFixationPoint() {
        double size = defaultSize;
        RGBColor color = classicConfig.xperFixationPointColor();
        boolean solid = true;

        return new FixTrainFixationPoint(size, color, solid);
    }

    @Bean
    public SlideTrialExperimentState experimentState () {
        SlideTrialExperimentState state = new SlideTrialExperimentState ();
        state.setLocalTimeUtil(baseConfig.localTimeUtil());
        state.setTrialEventListeners(trialEventListeners());
        state.setSlideEventListeners(classicConfig.slideEventListeners());
        state.setEyeController(classicConfig.eyeController());
        state.setExperimentEventListeners(experimentEventListeners());
        state.setTaskDataSource(taskDataSource());
        state.setTaskDoneCache(taskDoneCache());
        state.setGlobalTimeClient(acqConfig.timeClient());
        state.setDrawingController(classicConfig.drawingController());
        state.setInterTrialInterval(classicConfig.xperInterTrialInterval());
        state.setTimeBeforeFixationPointOn(classicConfig.xperTimeBeforeFixationPointOn());
        state.setTimeAllowedForInitialEyeIn(classicConfig.xperTimeAllowedForInitialEyeIn());
        state.setRequiredEyeInHoldTime(classicConfig.xperRequiredEyeInHoldTime());
        // total required fixation time = slides per trial x slide length (+ inter slide intervals),
        // read from SystemVar so it can be lengthened from cFixTrain as the monkey improves
        state.setSlidePerTrial(classicConfig.xperSlidePerTrial());
        state.setSlideLength(classicConfig.xperSlideLength());
        state.setInterSlideInterval(classicConfig.xperInterSlideInterval());
        state.setDoEmptyTask(xperDoEmptyTask());
        state.setSleepWhileWait(true);
        state.setPause(classicConfig.xperExperimentInitialPause());
        state.setDelayAfterTrialComplete(classicConfig.xperDelayAfterTrialComplete());
        return state;
    }

    @Bean
    public FixTrainScene taskScene(){
        FixTrainScene scene = new FixTrainScene();
        scene.setRenderer(classicConfig.experimentGLRenderer());
        scene.setFixation(classicConfig.experimentFixationPoint());
        scene.setBlankScreen(new BlankScreen());
        scene.setMarker(classicConfig.screenMarker());
        scene.setFixTrainObjectMap(fixTrainObjectMap());
        scene.setEyeMonitor(classicConfig.eyeMonitor());
        scene.setFixCalEventListeners(fixCalEventListeners());
        scene.setCalibrationDegree(calibrationDegree);
        scene.setDeviceDbVariableMap(classicConfig.xperEyeDeviceParameterIdDbVariableMap());
        scene.setEyeZeroDbVariableMap(classicConfig.xperEyeZeroIdDbVariableMap());
        scene.setDbUtil(baseConfig.dbUtil());
        scene.setSaveCalibration(saveCalibration);
        return scene;
    }

    /**
     * The scene needs the eye readings to compute the calibration.
     */
    @Bean(scope = DefaultScopes.PROTOTYPE)
    public List<EyeDeviceMessageListener> eyeDeviceMessageListeners () {
        List<EyeDeviceMessageListener> listeners = new LinkedList<EyeDeviceMessageListener>();
        listeners.add(taskScene());
        listeners.add(messageDispatcher());
        return listeners;
    }

    @Bean(scope = DefaultScopes.PROTOTYPE)
    public List<ExperimentEventListener> experimentEventListeners () {
        List<ExperimentEventListener> listeners =  new LinkedList<ExperimentEventListener>();
        listeners.add(taskScene());
        listeners.add(messageDispatcher());
        listeners.add(messageDispatcherController());
        listeners.add(classicConfig.experimentCpuBinder());
        listeners.add(taskDataSourceController());
        return listeners;
    }

    @Bean
    public FixTrainTaskDataSourceController taskDataSourceController(){
        FixTrainTaskDataSourceController controller = new FixTrainTaskDataSourceController();
        controller.setTaskDataSource((FixTrainTaskDataSource) taskDataSource());
        return controller;
    }

    @Bean
    public TaskDataSource taskDataSource() {
        FixTrainTaskDataSource taskDataSource = new FixTrainTaskDataSource();
        taskDataSource.setHost(classicConfig.experimentHost);
        taskDataSource.setFixTrainObjectMap(fixTrainObjectMap());
        taskDataSource.setCalibrationDegree(calibrationDegree);
        return taskDataSource;
    }


    @Bean(scope = DefaultScopes.PROTOTYPE)
    public List<TrialEventListener> trialEventListeners () {
        List<TrialEventListener> listeners = new LinkedList<TrialEventListener>();
        listeners.add(taskScene());
        listeners.add(classicConfig.eyeMonitorController());
        listeners.add(classicConfig.trialEventLogger());
        listeners.add(classicConfig.experimentProfiler());
        listeners.add(messageDispatcher());
        listeners.add(juiceController());
        listeners.add(classicConfig.trialSyncController());
        listeners.add(classicConfig.jvmManager());
        if (!acqConfig.acqDriverName.equalsIgnoreCase(acqConfig.DAQ_NONE)) {
            listeners.add(classicConfig.dynamicJuiceUpdater());
        }
        return listeners;
    }

    @Bean
    public TrialEventListener juiceController() {
        JuiceController controller = new JuiceController();
        if (acqConfig.acqDriverName.equalsIgnoreCase(acqConfig.DAQ_NONE)) {
            controller.setJuice(new NullDynamicJuice());
        }
        else if (!juiceEnabled){
            controller.setJuice(new NullDynamicJuice());
        }
        else {
            controller.setJuice(classicConfig.xperDynamicJuice());
        }
        return controller;
    }

    @Bean
    public TrialExperimentMessageHandler messageHandler () {
        FixTrainMessageHandler messageHandler = new FixTrainMessageHandler();
        HashMap<String, EyeDeviceReading> eyeDeviceReading = new HashMap<String, EyeDeviceReading>();
        eyeDeviceReading.put(classicConfig.xperLeftIscanId(), classicConfig.zeroEyeDeviceReading());
        eyeDeviceReading.put(classicConfig.xperRightIscanId(), classicConfig.zeroEyeDeviceReading());
        messageHandler.setEyeDeviceReading(eyeDeviceReading);
        messageHandler.setEyeWindow(new EyeWindow(classicConfig.xperEyeWindowCenter(), classicConfig.xperEyeWindowAlgorithmInitialWindowSize()));
        HashMap<String, Coordinates2D> eyeZero = new HashMap<String, Coordinates2D>();
        eyeZero.put(classicConfig.xperLeftIscanId(), classicConfig.xperLeftIscanEyeZero());
        eyeZero.put(classicConfig.xperRightIscanId(), classicConfig.xperRightIscanEyeZero());
        messageHandler.setEyeZero(eyeZero);
        return messageHandler;
    }

    @Bean
    public List<FixCalEventListener> fixCalEventListeners() {
        List<FixCalEventListener> listeners = new ArrayList<>();
        listeners.add(messageDispatcher());
        return listeners;
    }

    @Bean
    public MessageDispatcherController messageDispatcherController() {
        MessageDispatcherController controller = new MessageDispatcherController();
        controller.setMessageDispatcher(messageDispatcher());
        return controller;
    }

    @Bean
    public FixCalMessageDispatcher messageDispatcher() {
        FixTrainMessageDispatcher dispatcher = new FixTrainMessageDispatcher();
        dispatcher.setHost(classicConfig.experimentHost);
        dispatcher.setDbUtil(baseConfig.dbUtil());
        dispatcher.setFixTrainObjectMap(fixTrainObjectMap());
        return dispatcher;
    }

    /*
     * Console with the manual reward button (same as cCal's RewardButtonFixCalConfig),
     * plus the fixation training plugin.
     */
    @Bean
    public RewardButtonExperimentConsole experimentConsole () {
        RewardButtonExperimentConsole console = new RewardButtonExperimentConsole();

        console.setPaused(classicConfig.xperExperimentInitialPause());
        console.setConsoleRenderer(classicConfig.consoleRenderer());
        console.setMonkeyScreenDimension(classicConfig.monkeyWindow().getScreenDimension());
        console.setModel(experimentConsoleModel());
        console.setCanvasScaleFactor(3);

        ExperimentMessageReceiver receiver = classicConfig.messageReceiver();
        // register itself to avoid circular reference
        receiver.addMessageReceiverEventListener(console);

        List<IConsolePlugin> plugins = new LinkedList<>();
        plugins.add(fixTrainConsolePlugin());
        console.setConsolePlugins(plugins);
        return console;
    }

    @Bean
    public RewardButtonExperimentConsoleModel experimentConsoleModel () {
        RewardButtonExperimentConsoleModel model = new RewardButtonExperimentConsoleModel();
        model.setMessageReceiver(classicConfig.messageReceiver());
        model.setLocalTimeUtil(baseConfig.localTimeUtil());

        HashMap<String, MappingAlgorithm> eyeMappingAlgorithm = new HashMap<String, MappingAlgorithm>();
        eyeMappingAlgorithm.put(classicConfig.xperLeftIscanId(), classicConfig.leftIscanMappingAlgorithm());
        eyeMappingAlgorithm.put(classicConfig.xperRightIscanId(), classicConfig.rightIscanMappingAlgorithm());
        model.setEyeMappingAlgorithm(eyeMappingAlgorithm);

        model.setExperimentRunnerClient(experimentRunnerClient());
        model.setChannelMap(classicConfig.iscanChannelMap());
        model.setMessageHandler(messageHandler());

        if (classicConfig.consoleEyeSimulation || acqConfig.acqDriverName.equalsIgnoreCase(acqConfig.DAQ_NONE)) {
            // socket sampling server for eye simulation
            SocketSamplingDeviceServer server = new SocketSamplingDeviceServer();
            server.setHost(classicConfig.consoleHost);
            server.setSamplingDevice(model);
            HashMap<Integer, Double> data = new HashMap<Integer, Double>();
            data.put(classicConfig.xperLeftIscanXChannel(), new Double(0));
            data.put(classicConfig.xperLeftIscanYChannel(), new Double(0));
            data.put(classicConfig.xperRightIscanXChannel(), new Double(0));
            data.put(classicConfig.xperRightIscanYChannel(), new Double(0));
            server.setCurrentChannelData(data);

            model.setSamplingServer(server);
        }
        return model;
    }

    @Bean
    public RewardButtonExperimentRunner experimentRunner () {
        RewardButtonExperimentRunner runner = new RewardButtonExperimentRunner();
        runner.setHost(classicConfig.experimentHost);
        runner.setExperiment(classicConfig.experiment());
        runner.setJuice(manualRewardJuice());
        runner.setDbUtil(baseConfig.dbUtil());
        runner.setTimeUtil(baseConfig.localTimeUtil());
        return runner;
    }

    /** Juice for the console's reward button. Works even when fixtrain.juice=false. */
    @Bean
    public Juice manualRewardJuice() {
        if (acqConfig.acqDriverName.equalsIgnoreCase(acqConfig.DAQ_NONE)) {
            return new NullDynamicJuice();
        }
        return classicConfig.xperDynamicJuice();
    }

    @Bean
    public RewardButtonExperimentRunnerClient experimentRunnerClient() {
        return new RewardButtonExperimentRunnerClient(classicConfig.experimentHost);
    }

    @Bean
    public FixTrainConsolePlugin fixTrainConsolePlugin(){
        FixTrainConsolePlugin plugin = new FixTrainConsolePlugin();
        plugin.setClient(fixTrainClient());
        plugin.setFixTrainObjectMap(fixTrainObjectMap());
        plugin.setCalibrationDegree(calibrationDegree);
        plugin.setMAX_CALIBRATION_DEGREE(30);
        return plugin;
    }

    @Bean
    public FixTrainClient fixTrainClient(){
        FixTrainClient client = new FixTrainClient();
        client.setHost(classicConfig.experimentHost);
        return client;
    }

    @Bean
    public NullTaskDoneCache taskDoneCache() {
        return new NullTaskDoneCache();
    }


    @Bean(scope = DefaultScopes.PROTOTYPE)
    public Boolean xperFixationOnWithStimuli() {
        return true;
    }

    @Bean
    public Boolean xperDoEmptyTask() {
        return true;
    }

    @Bean
    public Boolean xperRightIscanEyeZeroUpdateEnabled () {
        return false;
    }

    @Bean
    public Boolean xperLeftIscanEyeZeroUpdateEnabled () {
        return false;
    }

}
