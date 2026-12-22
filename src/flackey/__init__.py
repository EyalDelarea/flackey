__version__ = "0.8.6"

import os

# numpy's OpenBLAS (every build but Apple's Accelerate one) must not start threads of its own. The lossless
# check does matrix products on several threads while others start ffmpeg, and on a Mac each start is a fork:
# OpenBLAS stops its threads before a fork, and a product running at that moment waits for them forever, so
# every check in the app hangs. The checks already run side by side, so one thread each is also enough.
# OpenBLAS reads this once, when numpy is first imported, so it has to be set before any flackey module is.
os.environ["OPENBLAS_NUM_THREADS"] = "1"
