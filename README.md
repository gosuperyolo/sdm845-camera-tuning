# sdm845-camera-tuning

Turns the camera tuning files of the OnePlus 6 (SDM845) into tuning files for libcamera (IPA `vfe170`, version 1 of its
format).

    python3 camera-tuning.py <folder with the original files> <output folder>

The first folder is searched with everything below it for these files of OxygenOS 11, vendor build 2111252325:

| camera | original file | output |
|---|---|---|
| IMX519 | `com.qti.tuned.semco_imx519.bin` | `imx519-model.yaml` |
| IMX376K | `com.qti.tuned.semco_imx376k.bin` | `imx376-model.yaml` |
| IMX371 | `com.qti.tuned.oflim_imx371.bin` | `imx371-model.yaml` |

They are on the vendor partition of the phone, in `lib/camera`. They are only read. Files with another content are
refused. An output file that is up to date is not touched, and after an error the old one stays.

The exit code is 0 when all three are there, 1 when one could not be made, and 2 for wrong arguments.

The original files belong to the manufacturer and are not part of this repository. What the script makes of them is for
the phone they come from.

Python 3, no further modules. MIT license, see `LICENSE`.
