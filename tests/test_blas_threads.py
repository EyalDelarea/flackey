"""OpenBLAS threads and the forks that start ffmpeg deadlock each other on a Mac (src/flackey/__init__.py)."""

import os
import subprocess
import sys


def test_openblas_is_held_to_one_thread_before_numpy_loads():
    """In a new process, because numpy reads the setting once. An inherited value must not undo it."""
    code = ("import os, sys, flackey; assert 'numpy' not in sys.modules; import flackey.verify; "
            "assert 'numpy' in sys.modules; print(os.environ['OPENBLAS_NUM_THREADS'])")
    env = {**os.environ, "OPENBLAS_NUM_THREADS": "8", "PYTHONPATH": os.pathsep.join(sys.path)}
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=False)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "1"
