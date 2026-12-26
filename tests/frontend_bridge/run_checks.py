"""Targeted migration checks with the repository lane watchdog and cleanup.

Run C# build/tests separately after both Python lanes, never concurrently with
the serial lane. This entry deliberately does not run the full product suite.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from tests.run_tests import TIMEOUT_EXIT_CODE, _run_lane


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lane", choices=("parallel", "serial", "all"), default="all")
    options = parser.parse_args()
    lanes = (
        ("parallel", "not network and not serial", ["-n", "2"]),
        ("serial", "serial and not network", []),
    )
    for name, marker, extra in lanes:
        if options.lane not in {name, "all"}:
            continue
        command = [sys.executable, "-m", "pytest", "tests/frontend_bridge",
                   "tests/test_component_maintenance.py",
                   "tests/test_all.py::test_every_foreign_qt_binding_is_rejected_before_main_window_build",
                   "tests/test_all.py::test_python_version_floor_matches_the_datetime_utc_requirement",
                   "tests/test_all.py::test_require_python_version_rejects_interpreters_below_the_floor",
                   "tests/test_all.py::test_require_python_version_accepts_the_floor_and_above",
                   "tests/test_all.py::test_require_python_version_defaults_to_the_running_interpreter",
                   "tests/test_single_instance.py", "tests/test_windows_job.py",
                   "-q", "-m", marker, *extra]
        print(f"[{name}] targeted migration checks", flush=True)
        try:
            result = _run_lane(command, check=False, timeout=300)
        except subprocess.TimeoutExpired as error:
            print(f"lane={name} origin=lane-watchdog timeout=300s "
                  f"cleanup={getattr(error, 'cleanup_failure', None)}", file=sys.stderr)
            return TIMEOUT_EXIT_CODE
        if result.returncode:
            return result.returncode
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
