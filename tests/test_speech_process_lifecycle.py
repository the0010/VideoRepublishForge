"""Synthetic Windows process trees; never load a speech model or component."""

import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from subforge_app.windows_job import WindowsPidJob
from whisper_transcribe.temp_cleanup import pid_is_alive


pytestmark = [pytest.mark.serial, pytest.mark.skipif(sys.platform != "win32", reason="Windows speech process ownership")]


def test_gated_supervisor_descendants_are_owned_after_parent_exit(tmp_path):
    gate, pid_file = tmp_path / "start.flag", tmp_path / "child.pid"
    script = """
from pathlib import Path
import subprocess, sys, time
gate, pid_file = map(Path, sys.argv[1:])
while not gate.exists():
    time.sleep(.01)
child = subprocess.Popen([sys.executable, '-I', '-S', '-c', 'import time; time.sleep(120)'],
                         creationflags=subprocess.CREATE_NO_WINDOW)
pid_file.write_text(str(child.pid), encoding='ascii')
"""
    process = subprocess.Popen([sys.executable, "-I", "-S", "-c", script, str(gate), str(pid_file)],
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               creationflags=subprocess.CREATE_NO_WINDOW)
    owner = None
    try:
        assert not pid_file.exists()
        owner = WindowsPidJob(process.pid)
        gate.touch()
        process.wait(timeout=10)
        child_pid = int(pid_file.read_text(encoding="ascii"))
        assert pid_is_alive(child_pid)
        owner.terminate_and_wait()
        assert not pid_is_alive(child_pid)
        assert owner.handle is None
    finally:
        if owner is not None:
            owner.terminate_and_wait()
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)
