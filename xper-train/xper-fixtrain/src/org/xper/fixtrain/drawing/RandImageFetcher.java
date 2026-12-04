package org.xper.fixtrain.drawing;

import java.io.File;
import java.util.Arrays;
import java.util.function.Predicate;

public class RandImageFetcher {

    /**
     * @return a random image (.png, .jpg, .jpeg, .bmp) from the directory, or null if the
     * directory doesn't exist or has no images.
     */
    public static File fetchRandImage(File directory) {
        if (directory == null) {
            return null;
        }
        File[] files = directory.listFiles();
        if (files == null) {
            return null;
        }

        //filter by images (jpeg, png, or bmp)
        File[] images = Arrays.stream(files).filter(new Predicate<File>() {
            @Override
            public boolean test(File f) {
                String name = f.getName().toLowerCase();
                return name.endsWith(".jpeg") ||
                        name.endsWith(".jpg") ||
                        name.endsWith(".png") ||
                        name.endsWith(".bmp");
            }
        }).toArray(File[]::new);
        if (images.length == 0) {
            return null;
        }

        //get random image
        return images[(int)(Math.random() * images.length)];
    }
}
