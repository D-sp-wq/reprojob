"""A job whose output log cannot be written still runs to its own end."""

from __future__ import annotations

import errno
import io
import json
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from reprojob import run as run_mod
from tests._helpers import make_repo, toy_job


class _FullDisk(io.RawIOBase):
    """A log file on a disk with room for ``room`` more bytes."""

    def __init__(self, room: int) -> None:
        self.room = room
        self.kept = bytearray()

    def writable(self) -> bool:
        return True

    def write(self, data) -> int:  # type: ignore[no-untyped-def, override]
        if self.room == 0:
            raise OSError(errno.ENOSPC, "No space left on device")
        part = bytes(data[: self.room])
        self.kept += part
        self.room -= len(part)
        return len(part)


class LogErrorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _run(self, name: str, code: str, full: dict[str, _FullDisk], **kwargs: object) -> dict:
        """Run ``code`` with the named logs on a full disk; return the manifest."""
        job = toy_job(command=["{python}", "-c", code])
        del job["expect_stdout"]
        root = make_repo(self.tmp / name, {"toy": job})
        real_open = run_mod._open_log

        def open_log(path: Path) -> object:
            path.touch()  # opening works on a full disk, only writing fails
            return full.get(path.name) or real_open(path)

        out = self.tmp / name / "out"
        with (
            mock.patch.object(run_mod, "_open_log", open_log),
            self.assertRaisesRegex(run_mod.JobError, "No space left on device"),
        ):
            run_mod.run("toy", root, out, timeout_seconds=20, **kwargs)
        manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        self.assertIn("stdout_sha256", manifest)  # the rest of the record is complete
        return manifest

    def test_job_finishes_with_its_own_exit_code(self) -> None:
        code = "import sys; sys.stdout.write('x' * 2_000_000); sys.stdout.flush(); sys.exit(5)"
        log = _FullDisk(room=100_000)
        started = time.monotonic()
        m = self._run("own-exit", code, {"stdout.txt": log})
        self.assertLess(time.monotonic() - started, 15)
        self.assertEqual(m["exit_code"], 5)
        self.assertFalse(m["timed_out"])
        self.assertFalse(m["output_truncated"])
        self.assertIn("writing the job's output failed", m["post_run_error"])
        self.assertEqual(len(log.kept), 100_000)

    def test_a_short_output_is_reported_too(self) -> None:
        """A few bytes used to wait in a buffer and fail only when the file was closed."""
        m = self._run("short", "print('hello')", {"stdout.txt": _FullDisk(room=0)})
        self.assertEqual(m["exit_code"], 0)
        self.assertIn("No space left on device", m["post_run_error"])

    def test_the_notes_reprojob_adds_can_fail_as_well(self) -> None:
        m = self._run(
            "notes", "print('x' * 1000)", {"stderr.txt": _FullDisk(room=0)}, max_log_bytes=10
        )
        self.assertEqual(m["exit_code"], 0)
        self.assertTrue(m["output_truncated"])
        self.assertIn("No space left on device", m["post_run_error"])

    def test_a_command_that_cannot_start_keeps_its_exit_code(self) -> None:
        out = self.tmp / "missing"
        out.mkdir()
        with mock.patch.object(run_mod, "_open_log", lambda path: _FullDisk(room=0)):
            result = run_mod._execute([str(self.tmp / "no-such")], self.tmp, {}, out, 5, 100)
        self.assertEqual(result[:3], (127, False, False))
        self.assertIn("No space left on device", result[3] or "")


if __name__ == "__main__":
    unittest.main()
