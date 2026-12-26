#!/usr/bin/env python3
"""Discover installed iOS runtimes and run prebuilt tests on compatible Simulators."""

import argparse
import codecs
import json
import os
import selectors
import signal
import subprocess
import time
import traceback
from pathlib import Path


def version_components(version):
    return tuple((list(map(int, version.split("."))) + [0, 0])[:3])


def supported_runtimes(runtimes):
    selected = {}
    for runtime in runtimes:
        if not runtime["identifier"].startswith("com.apple.CoreSimulator.SimRuntime.iOS-"):
            continue
        if not runtime.get("isAvailable", False):
            continue
        version = version_components(runtime["version"])
        if version < (18, 4, 0):
            continue
        selected[runtime["identifier"]] = runtime
    return sorted(selected.values(), key=lambda runtime: version_components(runtime["version"]))


def test_matrix(runtimes):
    if not runtimes:
        raise ValueError("No available iOS 18.4 or later runtime is installed.")
    # supported_runtimes returns versions in ascending order.
    latest = {version_components(runtime["version"])[0]: runtime for runtime in runtimes}
    return {"include": [
        {"runtime": runtime["identifier"], "version": runtime["version"]}
        for runtime in latest.values()
    ]}


def remaining_time(deadline):
    return None if deadline is None else max(0, deadline - time.monotonic())


def simctl(*arguments, deadline=None):
    command = ["xcrun", "simctl", *arguments]
    if arguments[:1] == ("create",) and os.environ.get("XCODE_RUNNER_SIMULATOR_TEMPLATES"):
        command = ["/Applications/XcodeHomeRunner.app/Contents/Helpers/xcode-runner",
                   "pool", "create-simulator", *arguments[1:]]
    return subprocess.check_output(command, text=True, timeout=remaining_time(deadline))


def append_environment(values):
    with Path(os.environ["GITHUB_ENV"]).open("a") as stream:
        for name, value in values.items():
            stream.write(f"{name}={value}\n")


def resolve_device(runtime_id, *, deadline=None):
    runtimes = supported_runtimes(json.loads(simctl("list", "runtimes", "--json", deadline=deadline))["runtimes"])
    runtime = next((runtime for runtime in runtimes if runtime["identifier"] == runtime_id), None)
    if runtime is None:
        raise ValueError(f"Requested runtime is unavailable: {runtime_id}")
    device_type = next(device_type for device_type in runtime["supportedDeviceTypes"]
                       if device_type["productFamily"] == "iPhone")
    udid = simctl("create", "UIHostingMenu CI", device_type["identifier"], runtime_id, deadline=deadline).strip()
    values = {
        "DESTINATION": f"platform=iOS Simulator,id={udid}",
        "RESOLVED_IOS_VERSION": runtime["version"],
        "SIMULATOR_UDID": udid,
    }
    print(f"iOS {runtime['version']}: {udid}")
    return values


def run_logged(command, log_path, *, deadline=None):
    timeout = remaining_time(deadline)
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    output = None
    log_errors = []
    try:
        try:
            output = log_path.open("wb")
        except OSError as error:
            log_errors.append(error)
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            while True:
                remaining = remaining_time(deadline)
                if remaining == 0 or not selector.select(remaining):
                    raise subprocess.TimeoutExpired(command, timeout)
                chunk = os.read(process.stdout.fileno(), 65_536)
                if not chunk:
                    break
                if output is not None:
                    try:
                        output.write(chunk)
                        output.flush()
                    except OSError as error:
                        log_errors.append(error)
                        try:
                            output.close()
                        except OSError as close_error:
                            log_errors.append(close_error)
                        output = None
                print(decoder.decode(chunk), end="", flush=True)
        status = process.wait(timeout=remaining_time(deadline))
    except BaseException:
        if process.returncode is None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        process.wait()
        raise
    finally:
        process.stdout.close()
        if output is not None:
            try:
                output.close()
            except OSError as error:
                log_errors.append(error)
        print(decoder.decode(b"", final=True), end="", flush=True)
        for error in log_errors:
            print(f"::warning::Could not save {log_path}: {error}; command output is in the job log.", flush=True)
    if status:
        raise subprocess.CalledProcessError(status, command)


def record_failure(context, error, log_path):
    message = f"{context}: {error}"
    print(f"::error::{message}", flush=True)
    try:
        log_path.write_text(traceback.format_exc())
    except OSError as log_error:
        message += f"; writing diagnostics failed: {log_error}"
        print(f"::error::{message}", flush=True)
    return message


def run_runtimes(matrix, derived_data, artifacts):
    manifest, = (Path(derived_data) / "Build" / "Products").glob("*.xctestrun")
    artifacts = Path(artifacts)
    artifacts.mkdir(parents=True, exist_ok=True)
    results = []
    for runtime in matrix["include"]:
        directory = artifacts / f"iOS-{runtime['version']}"
        result = {**runtime, "tests": "not run", "cleanup": "not needed", "error": None, "cleanup_error": None}
        device = None
        deadline = time.monotonic() + 20 * 60
        stage = "prepare diagnostics"
        print(f"::group::iOS {runtime['version']}", flush=True)
        try:
            directory.mkdir()
            stage = "create Simulator"
            device = resolve_device(runtime["runtime"], deadline=deadline)
            stage = "boot Simulator"
            run_logged(["xcrun", "simctl", "boot", device["SIMULATOR_UDID"]], directory / "boot.log", deadline=deadline)
            run_logged(["xcrun", "simctl", "bootstatus", device["SIMULATOR_UDID"], "-b"], directory / "bootstatus.log", deadline=deadline)
            stage = "run tests"
            result["tests"] = "failed"
            print(f"Testing iOS {runtime['version']} on {device['DESTINATION']}", flush=True)
            run_logged([
                "xcodebuild", "test-without-building", "-xctestrun", str(manifest),
                "-destination", device["DESTINATION"],
                "-enableCodeCoverage", "NO", "-parallel-testing-enabled", "NO",
                "-maximum-concurrent-test-simulator-destinations", "1", "-test-timeouts-enabled", "YES",
                "-default-test-execution-time-allowance", "180", "-maximum-test-execution-time-allowance", "300",
                "-resultBundlePath", str(directory / "tests.xcresult"),
            ], directory / "tests.log", deadline=deadline)
            result["tests"] = "passed"
        except Exception as error:
            result["error"] = record_failure(f"iOS {runtime['version']} {stage}", error, directory / "failure.log")
        finally:
            if device is not None:
                try:
                    run_logged(["xcrun", "simctl", "delete", device["SIMULATOR_UDID"]], directory / "delete.log",
                               deadline=time.monotonic() + 60)
                    result["cleanup"] = "passed"
                except Exception as error:
                    result["cleanup"] = "failed"
                    result["cleanup_error"] = record_failure(f"iOS {runtime['version']} cleanup", error,
                                                               directory / "cleanup-failure.log")
            results.append(result)
            print("::endgroup::", flush=True)
    (artifacts / "results.json").write_text(json.dumps(results, indent=2) + "\n")
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a") as output:
            output.write("| iOS | Tests | Cleanup | Failure |\n| --- | --- | --- | --- |\n")
            for result in results:
                errors = "; ".join(str(error) for error in (result["error"], result["cleanup_error"]) if error)
                output.write(f"| {result['version']} | {result['tests']} | {result['cleanup']} | {errors} |\n")
    return int(any(result["error"] or result["cleanup_error"] for result in results))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("discover")
    resolve = commands.add_parser("resolve")
    resolve.add_argument("--runtime", required=True)
    run = commands.add_parser("run")
    run.add_argument("--derived-data", required=True)
    run.add_argument("--artifacts", required=True)
    args = parser.parse_args()

    if args.command == "resolve":
        append_environment(resolve_device(args.runtime))
        return
    if args.command == "run":
        return run_runtimes(json.loads(os.environ["RUNTIME_MATRIX"]), args.derived_data, args.artifacts)
    runtimes = supported_runtimes(json.loads(simctl("list", "runtimes", "--json"))["runtimes"])
    matrix = test_matrix(runtimes)
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
        output.write(f"matrix={json.dumps(matrix)}\n")
    for job in matrix["include"]:
        print(f"iOS {job['version']}: {job['runtime']}")


if __name__ == "__main__":
    raise SystemExit(main())
