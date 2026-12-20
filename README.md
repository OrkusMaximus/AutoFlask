# autoFlask v2.0

PoE2 flask automation: reads HP/MP digits from the HUD via OCR and presses flask keys
(1/2) when a resource drops below threshold.

## How it works

- **Screen capture** (mss) of the primary monitor.
- **OCR** (tesseract 5.4.0, bundled): crop digit regions above the HP/MP orbs →
  grayscale → 4x cubic upscale → binarize → `--psm 7` digit whitelist → regex `X/Y`.
- **HUD presence check**: bright-pixel test in the digit region. During loading screens
  and location transitions the HUD is absent → no action is taken (anti-spam).
- **Confirmation**: a flask key is pressed only after N consecutive successful readings
  below threshold (default N=3), max 1 press/sec per flask.
- **Debug view** (checkbox): separate window showing what the OCR sees — the captured
  frame with region boxes, binarized crops, raw OCR text, parsed values.

## OCR regions

Calibrated on a real PoE2 HUD screenshot (2559x1439) and verified end-to-end with the
bundled tesseract: HP `461/461`, MP `440/464` read correctly. Regions are stored as
fractions of screen resolution, so they adapt to other resolutions.

An OCR prefix-garbage guard strips leading noise digits when the parsed current value
exceeds the maximum (e.g. `30461/461` → `461/461`).

## Startup self-diagnosis

On launch the app logs to `autoFlask.log` (next to the executable): bundle path,
TESSDATA_PREFIX resolution, tesseract.exe presence, and a tesseract self-test OCR call.
If OCR fails, the log shows exactly why.

## Build

Windows exe is built with PyInstaller (onefile, windowed) bundling:
- tesseract.exe + all its DLLs
- eng.traineddata (language model)

Note: PyInstaller places `eng.traineddata` in the bundle root; the app resolves
TESSDATA_PREFIX accordingly at runtime.

## Usage

1. Run `autoFlask.exe`.
2. Check the log shows `tesseract selftest: OK`.
3. Adjust thresholds / keys / confirm reads if needed.
4. Press START. Kill-switch: F8.

## Requirements (source run)

Python 3.12, opencv-python, numpy, mss, pillow, pytesseract, keyboard (Windows),
and Tesseract-OCR installed with `eng.traineddata`.