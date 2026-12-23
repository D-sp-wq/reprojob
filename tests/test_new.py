"""Tests for ``reprojob new``: a job file written from a command line."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from reprojob import cli, new
from reprojob import run as run_mod
from tests._helpers import git


class NewTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(run_mod._rmtree_force, self.tmp)
        self.root = self.tmp / "repo"
        (self.root / "src").mkdir(parents=True)
        (self.root / "data").mkdir(parents=True)
        (self.root / "src" / "train.py").write_text(
            "import pathlib, sys\n"
            "pathlib.Path('done.txt').write_text('done\\n')\n"
            "print('trained seed', sys.argv[1])\n",
            encoding="utf-8",
        )
        (self.root / "data" / "train.csv").write_text("x\n", encoding="utf-8")
        git(self.root, "init", "-q")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "fixture")

    def _new(self, *args: str) -> tuple[int, str]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(["new", "--root", str(self.root), *args])
        return rc, buf.getvalue()

    def test_example_end_to_end_new_then_run(self) -> None:
        rc, out = self._new(
            "train",
            "--path",
            "src",
            "--path",
            "data/train.csv",
            "--timeout",
            "30",
            "--",
            "python",
            "src/train.py",
            "--seed",
            "7",
        )
        self.assertEqual(rc, 0)
        self.assertIn("Wrote jobs/train.json", out)
        self.assertIn("reprojob run train", out)
        spec = json.loads((self.root / "jobs" / "train.json").read_text())
        self.assertEqual(
            spec,
            {
                "description": "train: python train.py --seed 7",
                "paths": ["src", "data/train.csv"],
                "workdir": "src",
                "command": ["{python}", "train.py", "--seed", "7"],
                "timeout_minutes": 30,
            },
        )
        # The written file loads with `reprojob run` and executes end to end.
        rc = cli.main(["run", "train", "--root", str(self.root), "--out", str(self.tmp / "out")])
        self.assertEqual(rc, 0)
        self.assertTrue((self.tmp / "out" / "manifest.json").is_file())

    def test_file_order_is_stable_and_file_ends_with_newline(self) -> None:
        rc, out = self._new("a", "--", "python", "src/train.py")
        self.assertEqual(rc, 0)
        self.assertIn("found in the command", out)
        raw = (self.root / "jobs" / "a.json").read_text()
        self.assertTrue(raw.endswith("\n"))
        self.assertEqual(
            list(json.loads(raw)),
            ["description", "paths", "workdir", "command", "timeout_minutes"],
        )
        self.assertEqual(json.loads(raw)["paths"], ["src"])
        self.assertEqual(json.loads(raw)["command"], ["{python}", "train.py"])

    def test_command_without_usable_path_stops(self) -> None:
        # `trainer.py` does not exist in the repository, so nothing can be inferred.
        rc = cli.main(
            ["new", "x", "--root", str(self.root), "--", "python", "trainer.py", "--mode", "fast"]
        )
        self.assertEqual(rc, 2)

    def test_existing_job_file_is_never_overwritten(self) -> None:
        rc, _ = self._new("dup", "--path", "src", "--", "python", "src/train.py")
        self.assertEqual(rc, 0)
        target = self.root / "jobs" / "dup.json"
        target.write_text("{}", encoding="utf-8")
        rc = cli.main(
            ["new", "dup", "--root", str(self.root), "--path", "src", "--", "python", "src/train.py"]
        )
        self.assertEqual(rc, 2)
        self.assertEqual(target.read_text(), "{}")

    def test_path_outside_the_repository_is_refused(self) -> None:
        rc = cli.main(
            ["new", "x", "--path", "../outside", "--", "python", "src/train.py"]
        )
        self.assertEqual(rc, 2)

    def test_symlink_path_is_refused(self) -> None:
        real = self.root / "src" / "real.py"
        real.write_text("print('x')\n", encoding="utf-8")
        link = self.root / "src" / "link.py"
        link.symlink_to(real)
        rc = cli.main(
            ["new", "x", "--root", str(self.root), "--path", "src/link.py", "--", "python", "src/train.py"]
        )
        self.assertEqual(rc, 2)

    def test_bad_job_name_is_refused(self) -> None:
        rc = cli.main(
            ["new", "Bad_Name", "--root", str(self.root), "--path", "src", "--", "python", "src/train.py"]
        )
        self.assertEqual(rc, 2)

    def test_print_writes_stdout_and_no_file(self) -> None:
        rc, out = self._new(
            "p", "--print", "--path", "src", "--", "python", "src/train.py"
        )
        self.assertEqual(rc, 0)
        self.assertFalse((self.root / "jobs" / "p.json").exists())
        self.assertTrue(out.endswith("\n"))
        self.assertEqual(json.loads(out)["command"], ["{python}", "train.py"])

    def test_missing_command_is_refused(self) -> None:
        rc = cli.main(["new", "x", "--root", str(self.root), "--path", "src"])
        self.assertEqual(rc, 2)

    def test_build_spec_rejects_empty_command(self) -> None:
        from reprojob.run import JobError

        with self.assertRaises(JobError):
            new.build_spec(
                "x", [], root=self.root, paths=["src"], workdir=None, timeout=1, description=None
            )


if __name__ == "__main__":
    unittest.main()
