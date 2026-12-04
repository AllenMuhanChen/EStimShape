package org.xper.fixtrain.drawing;

import org.xper.drawing.Context;
import org.xper.drawing.Coordinates2D;

import java.io.File;

public class FixTrainRandImage extends FixTrainDrawable<Coordinates2D> {

    private RandImageSpec randImageSpec = new RandImageSpec();

    /**
     * This computer's image directory (fixtrain.image_directory). Specs sent from the console carry
     * the console's directory, which may not exist on the experiment computer, so it is replaced by this.
     */
    private final File localDirectory;

    /** texture of the current image, reloaded only when the image changes */
    private TranslatableResizableImages images;
    private String loadedImgPath;

    public FixTrainRandImage(File directory, Coordinates2D defaultDimensions) {
        this.localDirectory = directory;
        this.randImageSpec.setDirectory(directory);
        this.randImageSpec.setDimensions(defaultDimensions);
        nextDrawable();
    }

    public FixTrainRandImage(String directoryPath, Coordinates2D defaultDimensions) {
        this(new File(directoryPath), defaultDimensions);
    }

    @Override
    public void draw(Context context) {
        String imgPath = randImageSpec.getCurrentImgPath();
        if (imgPath == null) {
            throw new IllegalStateException("FixTrain: no images (.png/.jpg/.jpeg/.bmp) found in "
                    + randImageSpec.getDirectory() + " (fixtrain.image_directory)");
        }
        if (!imgPath.equals(loadedImgPath)) {
            if (images != null) {
                images.cleanUpImage(0);
            }
            images = new TranslatableResizableImages(1);
            images.initTextures();
            images.loadTexture(imgPath, 0);
            loadedImgPath = imgPath;
        }
        images.draw(context, 0, fixationPosition, randImageSpec.getDimensions());
    }

    @Override
    public void setSpec(String spec) {
        this.randImageSpec = RandImageSpec.fromXml(spec);
        if (!localDirectory.equals(randImageSpec.getDirectory())) {
            this.randImageSpec.setDirectory(localDirectory);
            nextDrawable();
        }
    }

    @Override
    public void scaleSize(double scale) {
        this.randImageSpec.setDimensions(new Coordinates2D(randImageSpec.getDimensions().getX() * scale, randImageSpec.getDimensions().getY() * scale));
    }

    @Override
    public Coordinates2D getSize() {
        return randImageSpec.getDimensions();
    }

    @Override
    public void nextDrawable() {
        File randImage = RandImageFetcher.fetchRandImage(randImageSpec.getDirectory());
        // null if the directory is missing or has no images on this computer (e.g. the console's);
        // draw() fails loudly if that happens on the experiment computer
        this.randImageSpec.setCurrentImgPath(randImage == null ? null : randImage.getAbsolutePath());
    }

    @Override
    public String getSpec() {
        return randImageSpec.toXml();
    }


}