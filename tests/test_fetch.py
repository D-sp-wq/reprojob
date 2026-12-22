"""Tests for reprojob.fetch (configurable Git data refs and stale-file cleanup)."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from reprojob import fetch as fetch_mod
from reprojob import run as run_mod
from reprojob.config import ConfigError
from tests._helpers import as_lock_match, git, make_repo, toy_job


class FetchDataTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(run_mod._rmtree_force, self.tmp)
        patcher = as_lock_match(True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_windows_lock_failure_reports_lock_path(self) -> None:
        msvcrt = mock.Mock()
        msvcrt.locking.side_effect = OSError("lock busy")
        with (
            mock.patch.dict(sys.modules, {"msvcrt": msvcrt}),
            mock.patch.object(run_mod.os, "name", "nt"),
            self.assertRaises(run_mod.JobError) as caught,
            run_mod.data_lock(self.tmp, shared=False),
        ):
            self.fail("entered the locked section")
        self.assertIn(str(self.tmp / ".reprojob-fetch.lock"), str(caught.exception))
        self.assertIn("another", str(caught.exception))
        self.assertIsInstance(caught.exception.__cause__, OSError)

    def test_fetch_requires_tarfile_data_filter(self) -> None:
        """Reject runtimes without a data filter before starting the archive process."""
        dst = self.tmp / "data" / "sample"
        with (
            mock.patch.object(fetch_mod.tarfile, "data_filter", None, create=True),
            mock.patch.object(subprocess, "Popen", side_effect=AssertionError("unexpected git archive")),
            self.assertRaisesRegex(run_mod.JobError, "3.11.4"),
        ):
            fetch_mod._extract_archive_atomically(self.tmp, dst.parent, "sample", "a" * 40, dst)
        self.assertFalse(dst.parent.exists())

    def _remote_with_data(self, branch: str = "sample-data") -> tuple[Path, str]:
        remote = self.tmp / f"remote-{branch}"
        remote.mkdir()
        git(remote, "init", "-q")
        (remote / "data").mkdir()
        (remote / "data" / "x.csv").write_text("1,2\n", encoding="utf-8")
        git(remote, "add", "-A")
        git(remote, "commit", "-q", "-m", "initial data")
        git(remote, "branch", "-M", branch)
        return remote, git(remote, "rev-parse", "HEAD").strip()

    def test_only_configured_branches_are_accepted(self) -> None:
        cfg_toml = '[data]\nallowed_branches = ["sample-data"]\n'
        root = make_repo(
            self.tmp,
            {
                "bad": toy_job(data_branches=["main"]),
                "ok": toy_job(data_branches=["sample-data"]),
            },
            config_toml=cfg_toml,
        )
        cfg = run_mod.load_config(root)
        with self.assertRaises(run_mod.JobError):
            run_mod.load_job("bad", root / "jobs", config=cfg)
        spec, _ = run_mod.load_job("ok", root / "jobs", config=cfg)
        self.assertEqual(spec["data_branches"], ["sample-data"])
        with self.assertRaises(run_mod.JobError):  # never fetched: run refuses
            run_mod.run("ok", root, self.tmp / "out")

    def test_fetch_mount_and_manifest(self) -> None:
        script = (
            'import pathlib; print(pathlib.Path("../../data-in/sample-data/data/x.csv")'
            ".read_text())"
        )
        job = toy_job(data_branches=["sample-data"], command=["{python}", "-c", script])
        del job["expect_stdout"]
        cfg_toml = '[data]\nallowed_branches = ["sample-data"]\n'
        root = make_repo(self.tmp, {"d": job}, config_toml=cfg_toml)
        remote, commit = self._remote_with_data("sample-data")
        git(root, "remote", "add", "origin", str(remote))

        got = fetch_mod.fetch("d", root)
        self.assertEqual(got, {"sample-data": commit})
        out = self.tmp / "out"
        self.assertEqual(run_mod.run("d", root, out), 0)
        m = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(m["data_branches"], {"sample-data": commit})
        self.assertEqual((out / "stdout.txt").read_text(encoding="utf-8").strip(), "1,2")
        self.assertEqual(m["results"], [])

    def test_fetched_files_are_read_only(self) -> None:
        """Fetched data loses its write bits so a job cannot change it by accident."""
        job = toy_job(data_branches=["sample-data"])
        del job["expect_stdout"]
        cfg_toml = '[data]\nallowed_branches = ["sample-data"]\n'
        root = make_repo(self.tmp, {"d": job}, config_toml=cfg_toml)
        remote, _ = self._remote_with_data("sample-data")
        git(root, "remote", "add", "origin", str(remote))
        fetch_mod.fetch("d", root)
        dst = root / "data-in" / "sample-data"
        read_only = [dst / "data" / "x.csv", dst / ".reprojob-commit"]
        if os.name != "nt":
            read_only += [dst, dst / "data"]
        for path in read_only:
            self.assertEqual(path.stat().st_mode & 0o222, 0, path)
        # A second fetch can still replace the read-only tree.
        fetch_mod.fetch("d", root)
        self.assertEqual([p.name for p in dst.parent.glob(".sample-data-*")], [])
        self.assertEqual((dst / "data" / "x.csv").read_text(encoding="utf-8"), "1,2\n")

    _TOUCH_DATA = (
        "import json, os, pathlib\n"
        'data = pathlib.Path("../../data-in/sample-data")\n'
        "def attempt(action):\n"
        "    try:\n"
        "        action()\n"
        "    except PermissionError:\n"
        '        return "refused"\n'
        '    return "done"\n'
        'pathlib.Path("own.csv").write_text("own")\n'
        "print(json.dumps({\n"
        '    "overwrite": attempt(lambda: (data / "data/x.csv").write_text("9")),\n'
        '    "create": attempt(lambda: (data / "data/new.csv").write_text("9")),\n'
        '    "create at the top": attempt(lambda: (data / "new.csv").write_text("9")),\n'
        '    "replace": attempt(lambda: os.replace("own.csv", data / "data/x.csv")),\n'
        '    "delete": attempt(lambda: os.unlink(data / "data/x.csv")),\n'
        '    "rename": attempt(lambda: (data / "data").rename(data / "moved")),\n'
        "}))\n"
    )

    @unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "root ignores permission bits")
    def test_a_job_cannot_change_mounted_data(self) -> None:
        """Through the default mount every kind of change is refused and the data stays as fetched."""
        root = self._fetched_job(
            toy_job(data_branches=["sample-data"], command=["{python}", "-c", self._TOUCH_DATA])
        )
        out = self.tmp / "out"
        self.assertEqual(run_mod.run("d", root, out, data_mode="symlink"), 0)
        got = json.loads((out / "stdout.txt").read_text(encoding="utf-8"))
        self.assertEqual(set(got.values()), {"refused"}, got)
        data = root / "data-in" / "sample-data" / "data"
        self.assertEqual([p.name for p in data.iterdir()], ["x.csv"])

    def test_a_copy_mount_stays_writable(self) -> None:
        """A job may write into its private copy, and the shared data does not change."""
        root = self._fetched_job(
            toy_job(data_branches=["sample-data"], command=["{python}", "-c", self._TOUCH_DATA])
        )
        out = self.tmp / "out"
        self.assertEqual(run_mod.run("d", root, out, data_mode="copy"), 0)
        got = json.loads((out / "stdout.txt").read_text(encoding="utf-8"))
        self.assertEqual(set(got.values()), {"done"}, got)
        self.assertFalse((out / "work").exists())
        data = root / "data-in" / "sample-data" / "data"
        self.assertEqual((data / "x.csv").read_text(encoding="utf-8"), "1,2\n")

    def test_a_failed_fetch_leaves_the_old_data_and_no_temporary_folders(self) -> None:
        """Read-only folders do not get in the way of undoing a failed swap."""
        root = self._fetched_job(toy_job(data_branches=["sample-data"]))
        data_root = root / "data-in"
        before = sorted(p.name for p in data_root.iterdir())
        with (
            mock.patch.object(fetch_mod.os, "replace", side_effect=OSError("disk full")),
            self.assertRaisesRegex(OSError, "disk full"),
        ):
            fetch_mod.fetch("d", root)
        self.assertEqual(sorted(p.name for p in data_root.iterdir()), before)
        text = (data_root / "sample-data" / "data" / "x.csv").read_text(encoding="utf-8")
        self.assertEqual(text, "1,2\n")

    def _remote_with_sums(self, sums: str) -> tuple[Path, Path]:
        """A project whose sample-data branch carries ``SHA256SUMS`` with the given text."""
        job = toy_job(data_branches=["sample-data"])
        del job["expect_stdout"]
        cfg_toml = '[data]\nallowed_branches = ["sample-data"]\n'
        root = make_repo(self.tmp, {"d": job}, config_toml=cfg_toml)
        remote, _ = self._remote_with_data("sample-data")
        (remote / "SHA256SUMS").write_text(sums, encoding="utf-8")
        git(remote, "add", "-A")
        git(remote, "commit", "-q", "-m", "sums")
        git(root, "remote", "add", "origin", str(remote))
        return root, remote

    def test_fetch_checks_sha256sums_when_the_branch_has_one(self) -> None:
        """A data branch with SHA256SUMS is fetched only when every listed file matches."""
        good = hashlib.sha256(b"1,2\n").hexdigest()
        root, _ = self._remote_with_sums(f"{good}  ./data/x.csv\n")
        self.assertIn("sample-data", fetch_mod.fetch("d", root))

    def test_fetch_refuses_data_that_does_not_match_its_sha256sums(self) -> None:
        """A wrong digest, a missing listed file or a bad line stops the fetch, data untouched."""
        wrong = "0" * 64
        good = hashlib.sha256(b"1,2\n").hexdigest()
        cases = {
            "differs": f"{wrong}  data/x.csv\n",
            "missing": f"{good}  data/x.csv\n{good}  data/gone.csv\n",
            "not '<sha256>": "not a checksum line\n",
            "bad path": f"{good}  ../x.csv\n",
        }
        for i, (needle, sums) in enumerate(cases.items()):
            with self.subTest(needle):
                self.tmp = Path(tempfile.mkdtemp())
                self.addCleanup(run_mod._rmtree_force, self.tmp)
                root, _ = self._remote_with_sums(sums)
                with self.assertRaisesRegex(run_mod.JobError, needle):
                    fetch_mod.fetch("d", root)
                self.assertFalse((root / "data-in" / "sample-data").exists(), i)

    def _fetched_job(self, job: dict) -> Path:  # type: ignore[type-arg]
        job.pop("expect_stdout", None)
        cfg_toml = '[data]\nallowed_branches = ["sample-data"]\n'
        root = make_repo(self.tmp, {"d": job}, config_toml=cfg_toml)
        remote, _ = self._remote_with_data("sample-data")
        git(root, "remote", "add", "origin", str(remote))
        fetch_mod.fetch("d", root)
        return root

    def test_changed_data_after_a_run_keeps_the_manifest(self) -> None:
        """A run whose data no longer matches its inventory still writes manifest.json."""
        script = (
            "import os, pathlib\n"
            'p = pathlib.Path("../../data-in/sample-data/data/x.csv").resolve()\n'
            "os.chmod(p, 0o644)\n"
            'p.write_text("changed\\n")\n'
        )
        root = self._fetched_job(
            toy_job(data_branches=["sample-data"], command=["{python}", "-c", script])
        )
        out = self.tmp / "out"
        with self.assertRaisesRegex(run_mod.JobError, "manifest kept"):
            run_mod.run("d", root, out, data_mode="symlink")
        m = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(m["exit_code"], 0)
        self.assertIn("do not match", m["post_run_error"])
        self.assertFalse((out / "work").exists())

    def test_expect_sha256_can_name_a_file_in_mounted_data(self) -> None:
        """expect_sha256 checks a file under a data mount, which the snapshot leaves out."""
        rel = "data-in/sample-data/data/x.csv"
        digest = hashlib.sha256(b"1,2\n").hexdigest()
        root = self._fetched_job(
            toy_job(data_branches=["sample-data"], expect_sha256={rel: digest})
        )
        out = self.tmp / "out"
        self.assertEqual(run_mod.run("d", root, out), 0)
        m = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(m["expected_sha256"][rel], {"expected": digest, "got": digest, "ok": True})

    @unittest.skipIf(os.name == "nt", "runs take no data lock on Windows")
    def test_a_run_holds_the_data_lock_so_fetch_waits(self) -> None:
        """While a job runs, the fetch lock cannot be taken exclusively."""
        lock_path = self.tmp / "data-root-lock"
        script = (
            "import fcntl, os\n"
            "fd = os.open(os.environ['LOCK_PATH'], os.O_RDWR)\n"
            "try:\n"
            "    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
            "    print('free')\n"
            "except BlockingIOError:\n"
            "    print('held')\n"
        )
        root = self._fetched_job(
            toy_job(
                data_branches=["sample-data"],
                command=["{python}", "-c", script],
                env={"LOCK_PATH": str(lock_path)},
            )
        )
        lock_path.unlink(missing_ok=True)
        os.symlink(root / "data-in" / ".reprojob-fetch.lock", lock_path)
        out = self.tmp / "out"
        self.assertEqual(run_mod.run("d", root, out), 0)
        self.assertEqual((out / "stdout.txt").read_text(encoding="utf-8").strip(), "held")

    def test_fetch_removes_stale_files_on_refetch(self) -> None:
        """Re-fetching a data branch removes deleted and renamed files."""
        job = toy_job(data_branches=["sample-data"])
        del job["expect_stdout"]
        cfg_toml = '[data]\nallowed_branches = ["sample-data"]\n'
        root = make_repo(self.tmp, {"d": job}, config_toml=cfg_toml)

        remote = self.tmp / "remote-stale"
        remote.mkdir()
        git(remote, "init", "-q")
        (remote / "old.csv").write_text("old\n", encoding="utf-8")
        git(remote, "add", "-A")
        git(remote, "commit", "-q", "-m", "v1 with old.csv")
        git(remote, "branch", "-M", "sample-data")
        git(root, "remote", "add", "origin", str(remote))

        fetch_mod.fetch("d", root)
        dst = root / "data-in" / "sample-data"
        self.assertEqual(sorted(p.name for p in dst.iterdir()), [".reprojob-commit", "old.csv"])

        # Delete old.csv and add new.csv on the remote data branch
        (remote / "old.csv").unlink()
        (remote / "new.csv").write_text("new\n", encoding="utf-8")
        git(remote, "add", "-A")
        git(remote, "commit", "-q", "-m", "v2 replace old.csv with new.csv")
        commit_v2 = git(remote, "rev-parse", "HEAD").strip()

        got = fetch_mod.fetch("d", root)
        self.assertEqual(got, {"sample-data": commit_v2})
        self.assertEqual(sorted(p.name for p in dst.iterdir()), [".reprojob-commit", "new.csv"])
        self.assertFalse((dst / "old.csv").exists())

    def test_fetch_configurable_refs_and_ref_prefix(self) -> None:
        """Verify custom remote ref mapping (e.g. tags) and custom local ref_prefix."""
        job = toy_job(data_branches=["release-v1"])
        del job["expect_stdout"]
        cfg_toml = (
            "[data]\n"
            'ref_prefix = "refs/custom-data"\n'
            'remote = "upstream"\n'
            "[data.refs]\n"
            'release-v1 = "refs/tags/data-v1"\n'
        )
        root = make_repo(self.tmp, {"d": job}, config_toml=cfg_toml)
        remote, commit = self._remote_with_data("main")
        git(remote, "tag", "data-v1")
        git(root, "remote", "add", "upstream", str(remote))

        got = fetch_mod.fetch("d", root)
        self.assertEqual(got, {"release-v1": commit})
        resolved = git(root, "rev-parse", "refs/custom-data/release-v1").strip()
        self.assertEqual(resolved, commit)
        self.assertTrue((root / "data-in" / "release-v1" / "data" / "x.csv").is_file())

    def test_remote_option_injection_rejected(self) -> None:
        """Leading '-' in remote is rejected in config and fetch CLI."""
        job = toy_job(data_branches=["b1"])
        del job["expect_stdout"]
        cfg_toml = '[data]\nallowed_branches = ["b1"]\n'
        root = make_repo(self.tmp, {"d": job}, config_toml=cfg_toml)
        marker = self.tmp / "pwned"
        rc = fetch_mod.main(
            ["d", "--root", str(root), f"--remote=--upload-pack=touch {marker}"]
        )
        self.assertEqual(rc, 2)
        self.assertFalse(marker.exists())

        (root / "reprojob.toml").write_text(
            f'[data]\nallowed_branches = ["b1"]\nremote = "--upload-pack=touch {marker}"\n',
            encoding="utf-8",
        )
        with self.assertRaises(ConfigError):
            run_mod.load_config(root)
        self.assertEqual(fetch_mod.main(["d", "--root", str(root)]), 2)
        self.assertFalse(marker.exists())

    def test_fetch_rejects_external_symlink_cleanly(self) -> None:
        """External symlink in data branch fails with JobError / exit 2."""
        job = toy_job(data_branches=["b1"])
        del job["expect_stdout"]
        cfg_toml = '[data]\nallowed_branches = ["b1"]\n'
        root = make_repo(self.tmp, {"d": job}, config_toml=cfg_toml)

        remote = self.tmp / "remote-sym"
        remote.mkdir()
        git(remote, "init", "-q")
        (remote / "leak").symlink_to("/etc/passwd")
        git(remote, "add", "-A")
        git(remote, "commit", "-q", "-m", "symlink")
        git(remote, "branch", "-M", "b1")
        git(root, "remote", "add", "origin", str(remote))

        with self.assertRaises(run_mod.JobError):
            fetch_mod.fetch("d", root)
        res = subprocess.run(
            [sys.executable, "-m", "reprojob", "fetch", "d", "--root", str(root)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 2)
        self.assertNotIn("Traceback", res.stderr)

    def test_git_env_drops_caller_git_config_by_default(self) -> None:
        """Without REPROJOB_GIT_CONFIG=inherit, caller GIT_CONFIG_* never reaches reprojob's Git."""
        with mock.patch.dict(
            os.environ,
            {
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "core.sshCommand",
                "GIT_CONFIG_VALUE_0": "false",
                "GIT_CONFIG_PARAMETERS": "'core.pager'='false'",
            },
            clear=False,
        ):
            os.environ.pop("REPROJOB_GIT_CONFIG", None)
            env = fetch_mod._git_env("tok123")
            plain = run_mod.git_env()
        self.assertEqual(env["GIT_CONFIG_COUNT"], "1")
        self.assertEqual(env["GIT_CONFIG_KEY_0"], "http.https://github.com/.extraheader")
        self.assertNotIn("GIT_CONFIG_PARAMETERS", env)
        for key in ("GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0", "GIT_CONFIG_PARAMETERS"):
            self.assertNotIn(key, plain)

    def test_git_env_preserves_existing_git_config(self) -> None:
        """With inherit, _git_env appends token config instead of overwriting GIT_CONFIG_*."""
        with mock.patch.dict(
            os.environ,
            {
                "REPROJOB_GIT_CONFIG": "inherit",
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "safe.directory",
                "GIT_CONFIG_VALUE_0": "*",
            },
            clear=False,
        ):
            env = fetch_mod._git_env("tok123")
        self.assertEqual(env["GIT_CONFIG_COUNT"], "2")
        self.assertEqual(env["GIT_CONFIG_KEY_0"], "safe.directory")
        self.assertEqual(env["GIT_CONFIG_VALUE_0"], "*")
        self.assertEqual(env["GIT_CONFIG_KEY_1"], "http.https://github.com/.extraheader")
        self.assertIn("AUTHORIZATION: basic ", env["GIT_CONFIG_VALUE_1"])

    def test_fetch_archives_resolved_commit_sha_not_ref(self) -> None:
        """Fetch passes the resolved 40-hex commit SHA to git archive and writes inventory."""
        job = toy_job(data_branches=["sample-data"])
        del job["expect_stdout"]
        cfg_toml = '[data]\nallowed_branches = ["sample-data"]\n'
        root = make_repo(self.tmp, {"d": job}, config_toml=cfg_toml)
        remote, commit = self._remote_with_data("sample-data")
        git(root, "remote", "add", "origin", str(remote))

        archive_cmds: list[list[str]] = []
        real_popen = subprocess.Popen

        def spy_popen(cmd: list[str], *args: object, **kwargs: object) -> subprocess.Popen[bytes]:
            if "archive" in cmd:
                archive_cmds.append(list(cmd))
            return real_popen(cmd, *args, **kwargs)  # type: ignore[arg-type]

        with mock.patch("reprojob.fetch.subprocess.Popen", side_effect=spy_popen):
            got = fetch_mod.fetch("d", root)

        self.assertEqual(got, {"sample-data": commit})
        self.assertEqual(len(archive_cmds), 1)
        self.assertEqual(archive_cmds[0][-1], commit)
        inv_path = run_mod.data_inventory_path(root / "data-in", "sample-data")
        self.assertTrue(inv_path.is_file())
        inv = json.loads(inv_path.read_text(encoding="utf-8"))
        self.assertEqual(inv["commit"], commit)
        self.assertIn("data/x.csv", inv["files"])


    def test_inventory_failure_rolls_back_fetch(self) -> None:
        """Restore the previous snapshot, or leave the first fetch uninstalled."""
        real_replace = os.replace
        for first_fetch in (True, False):
            with self.subTest(first_fetch=first_fetch):
                work = self.tmp / str(first_fetch)
                branch = f"sample-{int(first_fetch)}"
                root = make_repo(
                    work, {"d": toy_job(data_branches=[branch])},
                    config_toml=f'[data]\nallowed_branches = ["{branch}"]\n',
                )
                remote, old_sha = self._remote_with_data(branch)
                git(root, "remote", "add", "origin", str(remote))
                data_root = root / "data-in"
                dst = data_root / branch
                inv = run_mod.data_inventory_path(data_root, branch)
                old_inv = None
                if not first_fetch:
                    fetch_mod.fetch("d", root)
                    old_inv = inv.read_bytes()
                    (remote / "data" / "x.csv").write_text("3,4\n", encoding="utf-8")
                    git(remote, "commit", "-qam", "next snapshot")

                def fail_inventory(src: Path, dest: Path, inventory: Path = inv) -> None:
                    if dest == inventory:
                        raise PermissionError("injected inventory failure")
                    real_replace(src, dest)

                with (
                    mock.patch.object(fetch_mod.os, "replace", side_effect=fail_inventory),
                    self.assertRaisesRegex(PermissionError, "injected inventory failure"),
                ):
                    fetch_mod.fetch("d", root)

                self.assertEqual(list(data_root.glob(f".{branch}-*")), [])
                if first_fetch:
                    self.assertFalse(dst.exists())
                    self.assertFalse(inv.exists())
                else:
                    self.assertEqual((dst / "data" / "x.csv").read_text(encoding="utf-8"), "1,2\n")
                    self.assertEqual(inv.read_bytes(), old_inv)
                    run_mod.verify_data_inventory(data_root, branch, old_sha)

    def _fake_git(self, script_body: str, name: str = "case") -> Path:
        """Install a fake ``git`` first on PATH and return a prepared repo root."""
        work = self.tmp / name
        work.mkdir(parents=True, exist_ok=True)
        root = make_repo(
            work,
            {"d": toy_job(data_branches=["b1"])},
            config_toml='[data]\nallowed_branches = ["b1"]\n',
        )
        bin_dir = work / "fake-bin"
        bin_dir.mkdir(exist_ok=True)
        fake = bin_dir / "git"
        fake.write_text("#!/bin/sh\n" + script_body, encoding="utf-8")
        fake.chmod(0o755)
        patcher = mock.patch.dict(
            os.environ, {"PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        return root

    @unittest.skipIf(os.name == "nt", "fake git shell script is POSIX-only")
    def test_fetch_error_includes_git_stderr(self) -> None:
        """A failing git fetch reports git's own stderr, not just the exit code."""
        root = self._fake_git(
            'echo "fatal: could not read from remote repository" >&2\nexit 128\n'
        )
        with self.assertRaisesRegex(
            run_mod.JobError, "git fetch failed \\(exit 128\\): fatal: could not read"
        ):
            fetch_mod.fetch("d", root)

    @unittest.skipIf(os.name == "nt", "fake git shell script is POSIX-only")
    def test_fetch_times_out_with_clear_error(self) -> None:
        """A hung git fetch is killed at the timeout with a clear message."""
        root = self._fake_git("exec sleep 30\n")
        with (
            mock.patch.object(fetch_mod, "GIT_FETCH_TIMEOUT_SECONDS", 0.2),
            self.assertRaisesRegex(run_mod.JobError, "git fetch timed out after 0.2 seconds"),
        ):
            fetch_mod.fetch("d", root)

    @unittest.skipIf(os.name == "nt", "fake git shell script is POSIX-only")
    def test_rev_parse_error_and_timeout(self) -> None:
        """rev-parse failures keep git's stderr and rev-parse can time out."""
        root = self._fake_git(
            'case "$*" in *rev-parse*) echo "fatal: bad ref" >&2; exit 128;; *) exit 0;; esac\n'
        )
        with self.assertRaisesRegex(
            run_mod.JobError, "git rev-parse failed \\(exit 128\\): fatal: bad ref"
        ):
            fetch_mod.fetch("d", root)

        root = self._fake_git(
            'case "$*" in *rev-parse*) exec sleep 30;; *) exit 0;; esac\n', name="case2"
        )
        with (
            mock.patch.object(fetch_mod, "GIT_REV_PARSE_TIMEOUT_SECONDS", 0.2),
            self.assertRaisesRegex(
                run_mod.JobError, "git rev-parse timed out after 0.2 seconds"
            ),
        ):
            fetch_mod.fetch("d", root)

    @unittest.skipIf(os.name == "nt", "fake git shell script is POSIX-only")
    def test_archive_times_out_with_clear_error(self) -> None:
        """A hung git archive is killed at the timeout with a clear message."""
        sha = "a" * 40
        root = self._fake_git(
            'case "$*" in *rev-parse*) echo "' + sha + '";; *archive*) exec sleep 30;; *) exit 0;; esac\n'
        )
        with (
            mock.patch.object(fetch_mod, "GIT_ARCHIVE_TIMEOUT_SECONDS", 0.2),
            self.assertRaisesRegex(
                run_mod.JobError, "git archive timed out after 0.2 seconds"
            ),
        ):
            fetch_mod.fetch("d", root)


if __name__ == "__main__":
    unittest.main()
