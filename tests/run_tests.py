import os
import signal
import subprocess
import sys


USAGE = "Usage: python tests/run_tests.py [--network]"
LANE_TIMEOUTS = {"parallel": 20 * 60, "serial": 20 * 60, "network": 30 * 60}
TIMEOUT_EXIT_CODE = 124


def _terminate_process_tree(process) -> str | None:
    diagnostics = []

    def record_failure(operation, exc) -> None:
        diagnostics.append(f"{operation}: {exc}")

    def terminate_controller() -> None:
        try:
            process.kill()
        except Exception as exc:
            record_failure("controller kill failed", exc)
        try:
            process.wait()
        except Exception as exc:
            record_failure("controller wait failed", exc)

    if sys.platform == "win32":
        try:
            result = subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
            )
        except Exception as exc:
            record_failure("taskkill failed", exc)
            diagnostics.append("descendant cleanup could not be guaranteed")
            terminate_controller()
            return "; ".join(diagnostics)

        if result.returncode:
            detail = (result.stderr or "").strip()
            message = f"taskkill failed with exit code {result.returncode}"
            if detail:
                message += f": {detail}"
            diagnostics.append(message)
            diagnostics.append("descendant cleanup could not be guaranteed")
            terminate_controller()
            return "; ".join(diagnostics)

        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            diagnostics.append("taskkill completed but the controller remained alive")
            terminate_controller()
        except Exception as exc:
            record_failure("controller wait after taskkill failed", exc)
            terminate_controller()
        return "; ".join(diagnostics) or None

    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        try:
            process.wait()
        except Exception as exc:
            record_failure("controller wait failed", exc)
            terminate_controller()
        return "; ".join(diagnostics) or None
    except Exception as exc:
        record_failure("process-group SIGTERM failed", exc)
        diagnostics.append("descendant cleanup could not be guaranteed")
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except Exception as kill_exc:
            record_failure("process-group SIGKILL failed", kill_exc)
        terminate_controller()
        return "; ".join(diagnostics)

    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except Exception as exc:
            record_failure("process-group SIGKILL failed", exc)
            diagnostics.append("descendant cleanup could not be guaranteed")
            terminate_controller()
            return "; ".join(diagnostics)
        try:
            process.wait()
        except Exception as exc:
            record_failure("controller wait after SIGKILL failed", exc)
            terminate_controller()
    except Exception as exc:
        record_failure("controller wait after SIGTERM failed", exc)
        diagnostics.append("descendant cleanup could not be guaranteed")
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except Exception as kill_exc:
            record_failure("process-group SIGKILL failed", kill_exc)
        terminate_controller()
    return "; ".join(diagnostics) or None


def _run_lane(command, *, check, timeout):
    popen_args = {"start_new_session": True}
    if sys.platform == "win32":
        popen_args = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}

    process = subprocess.Popen(command, **popen_args)
    try:
        returncode = process.wait(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        cleanup_failure = _terminate_process_tree(process)
        exc.pid = process.pid
        exc.cleanup_failure = cleanup_failure
        raise

    result = subprocess.CompletedProcess(command, returncode)
    if check:
        result.check_returncode()
    return result


def main(argv=None, runner=_run_lane) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if any(arg in {"-h", "--help"} for arg in args):
        print(USAGE)
        print("Run local tests in parallel and serial lanes; add --network for network tests.")
        return 0

    unknown = [arg for arg in args if arg != "--network"]
    if unknown:
        print(f"Unknown argument: {unknown[0]}", file=sys.stderr)
        print(USAGE, file=sys.stderr)
        return 2

    lanes = [
        ("parallel", "not network and not serial", ["-n", "2"]),
        ("serial", "serial and not network", []),
    ]
    if "--network" in args:
        lanes.append(("network", "network", []))

    for name, marker, extra_args in lanes:
        command = [
            sys.executable,
            "-m",
            "pytest",
            "tests",
            "-q",
            "-m",
            marker,
            *extra_args,
        ]
        print(f"[{name}] {' '.join(command)}", flush=True)
        timeout = LANE_TIMEOUTS[name]
        try:
            result = runner(command, check=False, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            command_text = subprocess.list2cmdline(command)
            print(
                f"lane={name} timeout={timeout}s command={command_text} "
                "origin=lane-watchdog",
                file=sys.stderr,
                flush=True,
            )
            cleanup_failure = getattr(exc, "cleanup_failure", None)
            if cleanup_failure:
                print(f"cleanup failure: {cleanup_failure}", file=sys.stderr, flush=True)
            return TIMEOUT_EXIT_CODE
        if result.returncode:
            if result.returncode == TIMEOUT_EXIT_CODE:
                print(f"lane={name} origin=pytest exit_code=124", file=sys.stderr, flush=True)
            return result.returncode
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
