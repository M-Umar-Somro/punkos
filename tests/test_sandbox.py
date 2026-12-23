import os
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
                    self.assertIn("requires the Docker backend", result.error)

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
        self.assertIn("Docker is required", result.error)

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
