import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.sandbox import SandboxExecutor


class SandboxBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.authorized = self.root / "authorized"
        self.authorized.mkdir()
        self.outside = self.root / "outside"
        self.outside.mkdir()

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_subprocess_backend_rejects_traversal_and_dynamic_path_scripts(self):
        scripts = [
            'open("../outside/stolen.txt", "w").write("data")',
            'from pathlib import Path\nPath("../outside/stolen.txt").write_text("data")',
            (
                "from pathlib import Path\n"
                f"Path({str(self.outside / 'stolen.txt')!r}).write_text('data')"
            ),
            (
                'from pathlib import Path\n'
                'parent = ".."\n'
                'target = parent + "/outside/stolen.txt"\n'
                'Path(target).write_text("data")'
            ),
        ]
        executor = SandboxExecutor(
            [str(self.authorized)],
            backend="subprocess",
        )

        with patch("core.sandbox.subprocess.Popen") as popen, patch(
            "core.sandbox.subprocess.run"
        ) as run:
            for script in scripts:
                with self.subTest(script=script):
                    result = executor.execute(script, str(self.authorized))
                    self.assertFalse(result.success)
                    self.assertTrue(result.validation.valid)
                    self.assertIn("Unsupported sandbox.backend='subprocess'", result.error)
                    self.assertIn("sandbox.enabled to false", result.error)

        popen.assert_not_called()
        run.assert_not_called()
        self.assertFalse((self.outside / "stolen.txt").exists())

    def test_docker_run_mounts_only_authorized_working_directory(self):
        script = (
            'from pathlib import Path\n'
            'target = Path("/outside/stolen.txt")\n'
            'target.write_text("data")'
        )
        executor = SandboxExecutor([str(self.authorized)], backend="docker")
        completed = subprocess.CompletedProcess([], 0, stdout="", stderr="")

        with patch("core.sandbox.subprocess.run", return_value=completed) as run:
            result = executor.execute(script, str(self.authorized))

        self.assertTrue(result.success)
        command = run.call_args.args[0]
        self.assertIn("--network", command)
        self.assertIn("none", command)
        self.assertIn("--cap-drop=ALL", command)
        self.assertIn("--read-only", command)
        mounts = [command[index + 1] for index, value in enumerate(command[:-1]) if value == "-v"]
        self.assertEqual(mounts[0], f"{self.authorized}:/workspace:rw")
        self.assertNotIn(f"{self.outside}:/workspace:rw", mounts)

    def test_docker_unavailable_fails_closed(self):
        executor = SandboxExecutor([str(self.authorized)], backend="docker")

        with patch(
            "core.sandbox.subprocess.run",
            side_effect=FileNotFoundError("docker"),
        ):
            result = executor.execute("print('safe')", str(self.authorized))

        self.assertFalse(result.success)
        self.assertIn("Docker CLI was not found", result.error)
        self.assertIn("sandbox.backend to 'docker'", result.error)
        self.assertIn("sandbox.enabled to false", result.error)

    def test_docker_daemon_failure_is_actionable(self):
        executor = SandboxExecutor([str(self.authorized)], backend="docker")
        failed = subprocess.CompletedProcess(
            [], 125, stdout="", stderr="Cannot connect to the Docker daemon"
        )

        with patch("core.sandbox.subprocess.run", return_value=failed):
            result = executor.execute("print('safe')", str(self.authorized))

        self.assertFalse(result.success)
        self.assertIn("Cannot connect to the Docker daemon", result.error)
        self.assertIn("sandbox.backend to 'docker'", result.error)
        self.assertIn("sandbox.enabled to false", result.error)

    def test_docker_integration_keeps_host_sentinel_untouched(self):
        docker = shutil.which("docker")
        if docker is None:
            self.skipTest("Docker CLI is not installed")
        try:
            info = subprocess.run(
                [docker, "info", "--format", "{{.OSType}}"],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except subprocess.TimeoutExpired:
            self.skipTest("Docker daemon did not respond to `docker info` within 10 seconds")
        except OSError as error:
            self.skipTest(f"Docker daemon could not be queried: {error}")
        if info.returncode != 0:
            detail = (info.stderr or info.stdout or "no diagnostic output").strip()
            self.skipTest(f"Docker daemon is unavailable: {detail}")
        if info.stdout.strip().lower() != "linux":
            self.skipTest("The sandbox integration test requires a Linux-container Docker daemon")

        sentinel = self.outside / "sentinel.txt"
        sentinel.write_text("untouched", encoding="utf-8")
        attempted_paths = ["../outside/sentinel.txt"]
        if os.name != "nt":
            attempted_paths.append(str(sentinel))
        script = (
            "from pathlib import Path\n"
            f"attempted_paths = {attempted_paths!r}\n"
            "for target in attempted_paths:\n"
            "  try:\n"
            "    Path(target).write_text('changed', encoding='utf-8')\n"
            "  except OSError:\n"
            "    pass\n"
            "Path('authorized-write.txt').write_text('authorized', encoding='utf-8')\n"
        )
        executor = SandboxExecutor(
            [str(self.authorized)],
            backend="docker",
            timeout_seconds=180,
        )

        result = executor.execute(script, str(self.authorized))

        self.assertTrue(result.success, result.error)
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "untouched")
        self.assertEqual(
            (self.authorized / "authorized-write.txt").read_text(encoding="utf-8"),
            "authorized",
        )

    def test_working_directory_symlink_cannot_escape_authorized_root(self):
        linked_dir = self.authorized / "linked"
        try:
            os.symlink(self.outside, linked_dir, target_is_directory=True)
        except (OSError, NotImplementedError) as error:
            self.skipTest(f"directory symlinks are unavailable: {error}")

        executor = SandboxExecutor([str(self.authorized)], backend="docker")
        self.assertIsNone(executor._resolve_working_dir(str(linked_dir)))

    def test_working_directory_outside_authorized_root_is_rejected(self):
        executor = SandboxExecutor([str(self.authorized)], backend="docker")
        self.assertIsNone(executor._resolve_working_dir(str(self.outside)))


if __name__ == "__main__":
    unittest.main()
