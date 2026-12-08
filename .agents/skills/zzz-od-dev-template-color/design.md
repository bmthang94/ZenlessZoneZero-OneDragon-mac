# Template Color Sampling Design

A single screenshot can underrepresent changes caused by animation, lighting and background. This skill samples existing template areas over time and keeps detector design and template placement in their owning skills.

## Sampling decisions

- Check the foreground before capturing. The checked capture backends can return black frames or the desktop while the game is in the background. Black-frame detection alone would miss desktop images.
- Select pixels with `mask > 127`. A zero-filled masked image would count the excluded pixels as black. Sampling the full rectangle would include neighboring controls or background.
- Return RGB and HSV from the same samples. Fit OpenCV's circular hue by excluding the largest gap and covering the remaining arc. Linear minima and maxima would dramatically overstate a range that straddles hue zero. Fit saturation and value linearly.
- Report the full range of valid positive samples. Percentile trimming can discard genuine state appearances. Validate false positives independently using the state-absent area and similar controls.
- Default to five seconds. The original static-icon samples stabilized early. Animated states can require a longer observation window.
