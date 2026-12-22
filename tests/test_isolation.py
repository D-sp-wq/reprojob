"""What a job inherits, how reprojob runs Git, and what the work tree snapshot records."""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from reprojob import run as run_mod
from reprojob.config import ConfigError, config_from_dict
from tests._helpers import git, make_repo, toy_job

PRINT_ENV = (
    "import os\n"
    "print('secret=' + str(os.environ.get('REPROJOB_TEST_SECRET')))\n"
    "print('path=' + str('PATH' in os.environ))\n"
)


def run_quiet(*args: object, **kwargs: object) -> int:
    with contextlib.redirect_stdout(io.StringIO()):
        return run_mod.run(*args, **kwargs)  # type: ignore[arg-type]


class JobEnvironmentTest(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_only_allow_listed_and_named_variables_are_inherited(self) -> None:
        base = {
            "PATH": "/bin",
            "LC_ALL": "C",
            "GH_TOKEN": "t1",
            "KAGGLE_API_TOKEN": "t2",
            "MY_TOKEN": "t3",
        }
        env = run_mod.job_environment({"env": {"X": "1"}}, base)
        self.assertEqual(env["PATH"], "/bin")
        self.assertEqual(env["LC_ALL"], "C")
        self.assertEqual(env["X"], "1")
        self.assertEqual(env["PYTHONDONTWRITEBYTECODE"], "1")
        for name in ("GH_TOKEN", "KAGGLE_API_TOKEN", "MY_TOKEN"):
            self.assertNotIn(name, env)
        env = run_mod.job_environment({"env": {}, "pass_env": ["MY_TOKEN", "UNSET"]}, base)
        self.assertEqual(env["MY_TOKEN"], "t3")
        self.assertNotIn("UNSET", env)
        self.assertNotIn("GH_TOKEN", env)

    def test_run_passes_a_secret_only_when_the_job_names_it(self) -> None:
        jobs = {
            "plain": toy_job(command=["{python}", "-c", PRINT_ENV]),
            "named": toy_job(
                command=["{python}", "-c", PRINT_ENV], pass_env=["REPROJOB_TEST_SECRET"]
            ),
        }
        for spec in jobs.values():
            spec.pop("expect_stdout")
        root = make_repo(self.tmp, jobs)
        with mock.patch.dict(os.environ, {"REPROJOB_TEST_SECRET": "s3cret"}):
            self.assertEqual(run_quiet("plain", root, self.tmp / "o1"), 0)
            self.assertEqual(run_quiet("named", root, self.tmp / "o2"), 0)
        out1 = (self.tmp / "o1" / "stdout.txt").read_text(encoding="utf-8")
        out2 = (self.tmp / "o2" / "stdout.txt").read_text(encoding="utf-8")
        self.assertIn("secret=None", out1)
        self.assertIn("path=True", out1)
        self.assertIn("secret=s3cret", out2)
        manifest = json.loads((self.tmp / "o2" / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["job_spec"]["pass_env"], ["REPROJOB_TEST_SECRET"])
        self.assertNotIn("s3cret", json.dumps(manifest))

    def test_pass_env_must_be_a_list_of_names(self) -> None:
        for bad in ("TOKEN", ["1BAD"], ["A-B"], [""], [3]):
            with self.subTest(bad=bad), self.assertRaisesRegex(run_mod.JobError, "pass_env"):
                run_mod.parse_job_bytes("toy", json.dumps(toy_job(pass_env=bad)).encode())


class GitConfigTest(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_git_env_ignores_system_and_global_config_unless_asked(self) -> None:
        env = run_mod.git_env({"PATH": "/bin"})
        self.assertEqual(env["GIT_CONFIG_NOSYSTEM"], "1")
        self.assertEqual(env["GIT_CONFIG_GLOBAL"], os.devnull)
        self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
        env = run_mod.git_env({"PATH": "/bin", "REPROJOB_GIT_CONFIG": "inherit"})
        self.assertNotIn("GIT_CONFIG_NOSYSTEM", env)
        self.assertNotIn("GIT_CONFIG_GLOBAL", env)

    def test_global_git_config_is_ignored_unless_inherit_is_set(self) -> None:
        root = make_repo(self.tmp, {"toy": toy_job()})
        (root / "toy" / "untracked.txt").write_text("new\n", encoding="utf-8")
        global_cfg = self.tmp / "global-gitconfig"
        global_cfg.write_text("[status]\n\tshowUntrackedFiles = no\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(global_cfg)}):
            # Plain Git honours the global setting and hides the untracked file.
            self.assertEqual(git(root, "status", "--porcelain", "--", "toy").strip(), "")
            self.assertTrue(run_mod.git_dirty(root, ["toy"]))
            with mock.patch.dict(os.environ, {"REPROJOB_GIT_CONFIG": "inherit"}):
                self.assertFalse(run_mod.git_dirty(root, ["toy"]))

    def test_every_git_call_turns_off_fsmonitor_and_ext(self) -> None:
        opts = " ".join(run_mod.GIT_SAFE_OPTIONS)
        self.assertIn("core.fsmonitor=false", opts)
        self.assertIn("protocol.ext.allow=never", opts)

    def test_bundle_info_does_not_override_a_git_checkout(self) -> None:
        root = make_repo(self.tmp, {"toy": toy_job()})
        head = git(root, "rev-parse", "HEAD").strip()
        (root / "BUNDLE_INFO.json").write_text(
            json.dumps({"git_commit": "b" * 40}), encoding="utf-8"
        )
        (root / "toy" / "sub" / "input.txt").write_text("edited\n", encoding="utf-8")
        self.assertEqual(run_mod.git_commit(root), head)
        self.assertTrue(run_mod.git_dirty(root, ["toy"]))

    def test_data_refs_must_be_full_safe_ref_names(self) -> None:
        good = config_from_dict({"data": {"refs": {"d": "refs/tags/data-v1"}}})
        self.assertEqual(good.data.refs, {"d": "refs/tags/data-v1"})
        for bad in (
            "main",
            "refs/heads/../x",
            "refs/heads/a:refs/heads/b",
            "+refs/heads/a",
            "refs/heads/a.lock",
            "refs//heads",
            "refs/heads/.hidden",
            "refs/heads/a b",
        ):
            with self.subTest(ref=bad), self.assertRaisesRegex(ConfigError, "invalid Git ref"):
                config_from_dict({"data": {"refs": {"d": bad}}})


class SnapshotTest(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_file_replaced_by_directory_is_recorded_as_removed(self) -> None:
        script = (
            "from pathlib import Path\n"
            "path = Path('input.txt')\n"
            "path.unlink()\n"
            "path.mkdir()\n"
        )
        spec = toy_job(command=["{python}", "-c", script])
        spec.pop("expect_stdout")
        root = make_repo(self.tmp, {"toy": spec})
        out = self.tmp / "out"
        self.assertEqual(run_quiet("toy", root, out), 0)
        manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        self.assertIn("toy/sub/input.txt", manifest["removed_inputs"])
        self.assertIn("toy/sub/input.txt", manifest["result_directories"])

    def test_manifest_records_created_and_removed_empty_directories(self) -> None:
        script = (
            "from pathlib import Path\n"
            "Path('old').rmdir()\n"
            "Path('new/child').mkdir(parents=True)\n"
            "Path('__pycache__').mkdir(exist_ok=True)\n"
            "Path('chunks/hidden').mkdir(parents=True)\n"
        )
        spec = toy_job(command=["{python}", "-c", script])
        spec.pop("expect_stdout")
        root = make_repo(self.tmp, {"toy": spec})
        (root / "toy/sub/old").mkdir()
        out = self.tmp / "out"
        self.assertEqual(run_quiet("toy", root, out), 0)
        manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        self.assertIn("toy/sub/old", manifest["removed_inputs"])
        self.assertEqual(
            manifest["result_directories"], ["toy/sub/chunks", "toy/sub/new", "toy/sub/new/child"]
        )
        self.assertEqual(manifest["results"], [])
        self.assertNotIn("toy/sub/old", manifest["inputs"]["digests"])

    @unittest.skipIf(os.name == "nt", "symlinks and execute bits")
    def test_symlinks_are_recorded_not_followed_and_mode_changes_count(self) -> None:
        outside = self.tmp / "outside.txt"
        outside.write_text("not for results\n", encoding="utf-8")
        script = (
            "import os, pathlib\n"
            f"os.symlink({str(outside)!r}, 'leak.txt')\n"
            "os.symlink('..', 'up')\n"
            "p = pathlib.Path('input.txt'); p.chmod(p.stat().st_mode | 0o111)\n"
        )
        spec = toy_job(command=["{python}", "-c", script])
        spec.pop("expect_stdout")
        root = make_repo(self.tmp, {"toy": spec})
        out = self.tmp / "out"
        self.assertEqual(run_quiet("toy", root, out), 0)
        manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        links = {e["path"]: e for e in manifest["result_symlinks"]}
        self.assertEqual(links["toy/sub/leak.txt"]["target"], str(outside))
        self.assertEqual(links["toy/sub/leak.txt"]["status"], "new")
        self.assertEqual(links["toy/sub/up"]["target"], "..")
        paths = {r["path"]: r for r in manifest["results"]}
        self.assertNotIn("toy/sub/leak.txt", paths)
        self.assertFalse((out / "results" / "toy" / "sub" / "leak.txt").exists())
        self.assertEqual(paths["toy/sub/input.txt"]["status"], "changed")

    @unittest.skipIf(os.name == "nt", "symlinks")
    def test_snapshot_lists_symlinked_files_and_directories(self) -> None:
        tree = self.tmp / "t"
        (tree / "d").mkdir(parents=True)
        (tree / "d" / "f.txt").write_text("x", encoding="utf-8")
        (tree / "lf").symlink_to("d/f.txt")
        (tree / "ld").symlink_to("d", target_is_directory=True)
        snap = run_mod.snapshot(tree)
        self.assertEqual(snap["lf"], "symlink:d/f.txt")
        self.assertEqual(snap["ld"], "symlink:d")
        self.assertNotIn("ld/f.txt", snap)
        self.assertEqual(len(snap["d/f.txt"]), 64)


if __name__ == "__main__":
    unittest.main()
