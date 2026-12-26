import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from contextlib import redirect_stdout
from unittest.mock import patch


spec = importlib.util.spec_from_file_location(
    "runtime_matrix", Path(__file__).resolve().parents[1] / "ios-runtime-matrix.py"
)
matrix = importlib.util.module_from_spec(spec)
spec.loader.exec_module(matrix)


def runtime(version, *, available=True, platform="iOS", identifier=None):
    return {
        "version": version,
        "identifier": identifier or f"com.apple.CoreSimulator.SimRuntime.{platform}-{version.replace('.', '-')}",
        "isAvailable": available,
    }


class RuntimeMatrixTests(unittest.TestCase):
    def test_only_the_latest_available_version_of_each_supported_major_is_selected(self):
        installed = [runtime(version) for version in (
            "27.2", "18.6", "26.4.1", "18.0", "26.2", "27.0", "26.0", "27.10",
            "26.0.1", "26.1", "26.0.2", "26.1.1", "18.3.2", "18.4", "18.4.1",
        )]
        installed.append(runtime("27.11", available=False))
        jobs = matrix.test_matrix(matrix.supported_runtimes(installed))["include"]
        self.assertEqual(
            [job["version"] for job in jobs],
            ["18.6", "26.4.1", "27.10"],
        )

    def test_unavailable_runtimes_other_platforms_and_older_versions_are_excluded(self):
        installed = [
            runtime("17.5"), runtime("18.4"), runtime("27.2", available=False),
            runtime("26.0", platform="tvOS"), runtime("28.0"),
        ]
        self.assertEqual(matrix.supported_runtimes(installed), [installed[1], installed[4]])

    def test_duplicate_builds_produce_one_job_per_runtime_identifier(self):
        installed = [dict(runtime("27.0"), buildversion=build) for build in ("beta", "release")]
        jobs = matrix.test_matrix(matrix.supported_runtimes(installed))["include"]
        self.assertEqual(jobs, [{"runtime": installed[0]["identifier"], "version": "27.0"}])

    def test_runtime_identifier_is_preserved_when_version_contains_a_patch(self):
        installed = runtime("18.4.1", identifier="com.apple.CoreSimulator.SimRuntime.iOS-18-4")
        jobs = matrix.test_matrix(matrix.supported_runtimes([installed]))["include"]
        self.assertEqual(jobs, [{"runtime": installed["identifier"], "version": "18.4.1"}])

    def test_no_supported_runtime_fails_instead_of_skipping_all_tests(self):
        with self.assertRaisesRegex(ValueError, "No available iOS"):
            matrix.test_matrix([])

    def test_discovery_exports_the_dynamic_matrix(self):
        installed = [runtime("18.6"), runtime("26.5"), runtime("27.2")]
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output"
            with patch.dict(os.environ, {"GITHUB_OUTPUT": str(output)}), \
                    patch("sys.argv", ["ios-runtime-matrix.py", "discover"]), \
                    patch.object(matrix, "simctl", return_value=json.dumps({"runtimes": installed})):
                matrix.main()
            key, value = output.read_text().strip().split("=", 1)
        self.assertEqual(key, "matrix")
        self.assertEqual(json.loads(value), matrix.test_matrix(installed))

    def test_simulator_creation_uses_runner_templates_only_when_offered(self):
        for templates in (None, "", "/prepared/templates.json"):
            with self.subTest(templates=templates), patch.dict(os.environ):
                if templates is None:
                    os.environ.pop("XCODE_RUNNER_SIMULATOR_TEMPLATES", None)
                else:
                    os.environ["XCODE_RUNNER_SIMULATOR_TEMPLATES"] = templates
                with patch.object(matrix, "remaining_time", return_value=12), \
                        patch.object(matrix.subprocess, "check_output", return_value="fresh-udid\n") as run:
                    self.assertEqual(matrix.simctl("create", "CI", "exact-phone", "exact-runtime", deadline=42),
                                     "fresh-udid\n")
                prefix = (["/Applications/XcodeHomeRunner.app/Contents/Helpers/xcode-runner", "pool", "create-simulator"]
                          if templates else ["xcrun", "simctl", "create"])
                run.assert_called_once_with(prefix + ["CI", "exact-phone", "exact-runtime"],
                                            text=True, timeout=12)

    def test_resolution_creates_a_phone_for_the_exact_runtime(self):
        installed = runtime("18.4.1", identifier="com.apple.CoreSimulator.SimRuntime.iOS-18-4")
        installed["supportedDeviceTypes"] = [
            {"identifier": "tablet", "productFamily": "iPad"},
            {"identifier": "phone", "productFamily": "iPhone"},
        ]
        with tempfile.TemporaryDirectory() as directory:
            environment = Path(directory) / "environment"
            with patch.dict(os.environ, {"GITHUB_ENV": str(environment)}), \
                    patch.object(matrix, "simctl", side_effect=[
                        json.dumps({"runtimes": [installed]}), "fresh-udid\n"
                    ]) as simctl:
                with patch("sys.argv", ["ios-runtime-matrix.py", "resolve", "--runtime", installed["identifier"]]):
                    matrix.main()
            values = dict(line.split("=", 1) for line in environment.read_text().splitlines())
        self.assertEqual(simctl.call_args_list[-1].args,
                         ("create", "UIHostingMenu CI", "phone", installed["identifier"]))
        self.assertEqual(values, {
            "DESTINATION": "platform=iOS Simulator,id=fresh-udid",
            "RESOLVED_IOS_VERSION": "18.4.1",
            "SIMULATOR_UDID": "fresh-udid",
        })

    def test_resolution_does_not_substitute_a_different_runtime(self):
        with patch.object(matrix, "simctl", return_value=json.dumps({
            "runtimes": [runtime("26.5"), runtime("27.2", available=False)]
        })) as simctl:
            with self.assertRaisesRegex(ValueError, "Requested runtime is unavailable"):
                matrix.resolve_device("com.apple.CoreSimulator.SimRuntime.iOS-27-2")
        simctl.assert_called_once_with("list", "runtimes", "--json", deadline=None)


class RuntimeExecutionTests(unittest.TestCase):
    def run_pipeline(self, resolve=None, command=None):
        selected = {"include": [{"runtime": version, "version": version} for version in ("18.6", "26.5", "27.3")]}

        def device(runtime_id, **_):
            return {"DESTINATION": f"platform=iOS Simulator,id={runtime_id}",
                    "SIMULATOR_UDID": runtime_id, "RESOLVED_IOS_VERSION": runtime_id}

        with tempfile.TemporaryDirectory() as directory:
            derived_data = Path(directory) / "shared-products"
            products = derived_data / "Build" / "Products"
            products.mkdir(parents=True)
            (products / "HostedTests.xctestrun").write_text("{}")
            artifacts = Path(directory) / "artifacts"
            summary = Path(directory) / "summary"
            output = io.StringIO()
            with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary)}), redirect_stdout(output), \
                    patch.object(matrix, "resolve_device", side_effect=resolve or device), \
                    patch.object(matrix, "run_logged", side_effect=command) as commands:
                status = matrix.run_runtimes(selected, derived_data, artifacts)
            results = json.loads((artifacts / "results.json").read_text())
            logs = {str(path.relative_to(artifacts)): path.read_text() for path in artifacts.rglob("*.log")}
            return status, results, [call.args[0] for call in commands.call_args_list], output.getvalue(), summary.read_text(), logs

    def test_every_runtime_reuses_the_same_prebuilt_products(self):
        status, results, commands, _, summary, _ = self.run_pipeline()
        self.assertEqual(status, 0)
        self.assertEqual([result["tests"] for result in results], ["passed"] * 3)
        self.assertEqual([result["cleanup"] for result in results], ["passed"] * 3)
        tests = [command for command in commands if command[0] == "xcodebuild"]
        self.assertEqual(len(tests), 3)
        self.assertTrue(all(command[1] == "test-without-building" for command in tests))
        manifests = {command[command.index("-xctestrun") + 1] for command in tests}
        self.assertEqual(len(manifests), 1)
        self.assertTrue(next(iter(manifests)).endswith("shared-products/Build/Products/HostedTests.xctestrun"))
        self.assertTrue(all("-workspace" not in command and "-scheme" not in command for command in tests))
        for version in ("18.6", "26.5", "27.3"):
            self.assertIn(["xcrun", "simctl", "delete", version], commands)
            self.assertIn(f"| {version} | passed | passed |", summary)

    def test_failed_tests_are_logged_and_later_runtimes_still_run(self):
        def execute(command, *_args, **_kwargs):
            if command[0] == "xcodebuild" and "platform=iOS Simulator,id=18.6" in command:
                raise subprocess.CalledProcessError(65, command)

        status, results, commands, output, summary, logs = self.run_pipeline(command=execute)
        self.assertEqual(status, 1)
        self.assertEqual([result["tests"] for result in results], ["failed", "passed", "passed"])
        self.assertIn("iOS 18.6 run tests", output)
        self.assertIn("Testing iOS 27.3", output)
        self.assertIn("65", logs["iOS-18.6/failure.log"])
        self.assertIn("| 18.6 | failed | passed |", summary)
        self.assertEqual(len([command for command in commands if command[:3] == ["xcrun", "simctl", "delete"]]), 3)

    def test_unavailable_runtime_does_not_skip_other_runtimes(self):
        def resolve(runtime_id, **_):
            if runtime_id == "18.6":
                raise ValueError("Requested runtime is unavailable")
            return {"DESTINATION": f"platform=iOS Simulator,id={runtime_id}", "SIMULATOR_UDID": runtime_id}

        status, results, commands, _, _, logs = self.run_pipeline(resolve=resolve)
        self.assertEqual(status, 1)
        self.assertEqual([result["tests"] for result in results], ["not run", "passed", "passed"])
        self.assertEqual(results[0]["cleanup"], "not needed")
        self.assertIn("unavailable", logs["iOS-18.6/failure.log"])
        self.assertEqual(len([command for command in commands if command[0] == "xcodebuild"]), 2)

    def test_timeout_and_cleanup_failure_are_both_reported_and_later_runtimes_run(self):
        def execute(command, *_args, **_kwargs):
            if command[0] == "xcodebuild" and "platform=iOS Simulator,id=18.6" in command:
                raise subprocess.TimeoutExpired(command, 1200)
            if command == ["xcrun", "simctl", "delete", "18.6"]:
                raise subprocess.CalledProcessError(1, command)

        status, results, _, _, summary, logs = self.run_pipeline(command=execute)
        self.assertEqual(status, 1)
        self.assertEqual([result["tests"] for result in results], ["failed", "passed", "passed"])
        self.assertEqual(results[0]["cleanup"], "failed")
        self.assertIn("timed out", results[0]["error"])
        self.assertIsNotNone(results[0]["cleanup_error"])
        self.assertIn("| 27.3 | passed | passed |", summary)
        self.assertIn("TimeoutExpired", logs["iOS-18.6/failure.log"])
        self.assertIn("CalledProcessError", logs["iOS-18.6/cleanup-failure.log"])

    def test_cleanup_failure_preserves_successful_test_result(self):
        def execute(command, *_args, **_kwargs):
            if command == ["xcrun", "simctl", "delete", "18.6"]:
                raise subprocess.CalledProcessError(1, command)

        status, results, _, _, _, _ = self.run_pipeline(command=execute)
        self.assertEqual(status, 1)
        self.assertEqual([result["tests"] for result in results], ["passed"] * 3)
        self.assertIsNone(results[0]["error"])
        self.assertEqual(results[0]["cleanup"], "failed")
        self.assertEqual([result["cleanup"] for result in results[1:]], ["passed", "passed"])

    def test_process_failure_retains_stdout_and_stderr_in_diagnostics(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "command.log"
            output = io.StringIO()
            with redirect_stdout(output), self.assertRaises(subprocess.CalledProcessError) as failure:
                matrix.run_logged([sys.executable, "-c", "import sys; print('stdout'); print('stderr', file=sys.stderr); sys.exit(7)"], log)
            self.assertEqual(failure.exception.returncode, 7)
            self.assertIn("stdout", log.read_text())
            self.assertIn("stderr", log.read_text())
            self.assertEqual(output.getvalue(), log.read_text())

    def test_cleanup_runs_even_when_the_diagnostic_file_cannot_be_written(self):
        command = [sys.executable, "-c", "print('Deleted')"]
        output = io.StringIO()
        with redirect_stdout(output), \
                patch.object(matrix.subprocess, "Popen", wraps=subprocess.Popen) as run, \
                patch.object(Path, "open", side_effect=OSError("No space left on device")):
            matrix.run_logged(command, Path("delete.log"))
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0], command)
        self.assertIn("Deleted", output.getvalue())
        self.assertIn("No space left on device", output.getvalue())

    def test_invalid_utf8_does_not_fail_a_successful_command_or_change_its_raw_log(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "command.log"
            output = io.StringIO()
            with redirect_stdout(output):
                matrix.run_logged([sys.executable, "-c", "import os; os.write(1, bytes([255]))"], log)
            self.assertEqual(log.read_bytes(), b"\xff")
            self.assertEqual(output.getvalue(), "\ufffd")

    def test_truncated_utf8_in_a_timeout_does_not_override_the_original_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "command.log"
            output = io.StringIO()
            read = os.read
            received_output = False

            def receive(fd, size):
                nonlocal received_output
                data = read(fd, size)
                if data == b"\xe3":
                    received_output = True
                return data

            command = [sys.executable, "-c", "import os, signal; os.write(1, bytes([227])); signal.pause()"]
            with redirect_stdout(output), patch.object(matrix.os, "read", side_effect=receive), \
                    patch.object(matrix, "remaining_time", side_effect=lambda _: 0 if received_output else 60), \
                    self.assertRaises(subprocess.TimeoutExpired) as failure:
                matrix.run_logged(command, log, deadline=60)
            self.assertEqual(failure.exception.timeout, 60)
            self.assertEqual(log.read_bytes(), b"\xe3")
            self.assertEqual(output.getvalue(), "\ufffd")

    def test_output_is_visible_and_saved_before_the_command_finishes(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "command.log"
            visible = threading.Event()
            processes = []
            failures = []
            launch = subprocess.Popen

            class LiveOutput(io.StringIO):
                def write(self, text):
                    count = super().write(text)
                    if "ready" in text:
                        visible.set()
                    return count

            def start(command, **kwargs):
                process = launch(command, **kwargs)
                processes.append(process)
                return process

            def execute():
                try:
                    matrix.run_logged([
                        sys.executable, "-c", "import os, signal; os.write(1, b'ready\\n'); signal.pause()"
                    ], log, deadline=time.monotonic() + 30)
                except Exception as error:
                    failures.append(error)

            with redirect_stdout(LiveOutput()), patch.object(matrix.subprocess, "Popen", side_effect=start):
                worker = threading.Thread(target=execute, daemon=True)
                worker.start()
                try:
                    streamed = visible.wait(5)
                    running = bool(processes) and processes[0].poll() is None
                    saved = log.read_bytes() if streamed else b""
                finally:
                    if processes and processes[0].poll() is None:
                        processes[0].terminate()
                    worker.join(10)
                    if worker.is_alive() and processes:
                        processes[0].kill()
                        worker.join(5)
            self.assertFalse(worker.is_alive())
            self.assertTrue(streamed)
            self.assertTrue(running)
            self.assertIn(b"ready", saved)
            self.assertEqual(len(failures), 1)
            self.assertIsInstance(failures[0], subprocess.CalledProcessError)


if __name__ == "__main__":
    unittest.main()
