"""Fetch a compute job's read-only Git data branches or refs into ``<data_dir>/<branch>/``.

Each fetched directory is populated by streaming ``git archive`` into a sibling temporary
directory and atomically swapping it into place, ensuring stale files from previous fetches
never survive. The resolved commit SHA is recorded in ``<data_dir>/<branch>/.reprojob-commit``.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import json
import os
import re
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
from pathlib import Path

from reprojob.config import ConfigError, ReprojobConfig, load_config
from reprojob.run import (
    COMMIT_MARKER,
    GIT_SAFE_OPTIONS,
    JobError,
    _rmtree_force,
    compute_data_inventory,
    data_inventory_path,
    data_lock,
    git_env,
    load_job,
    resolve_jobs_dir,
    safe_relpath,
    sha256_file,
    validate_branch_name,
)

_COMMIT_HEX = re.compile(r"^[0-9a-f]{40}$")

# Bounds for every git subprocess in this module, so a hung remote or a
# wedged local git cannot block `reprojob fetch` forever. Module-level so
# tests can shrink them.
GIT_FETCH_TIMEOUT_SECONDS = 300.0
GIT_ARCHIVE_TIMEOUT_SECONDS = 300.0
GIT_REV_PARSE_TIMEOUT_SECONDS = 60.0


def _git_failure(action: str, result: subprocess.CompletedProcess[str]) -> JobError:
    """Build the error for a failed git call, carrying git's own stderr."""
    detail = result.stderr.strip() or result.stdout.strip()
    message = f"git {action} failed (exit {result.returncode})"
    if detail:
        message = f"{message}: {detail}"
    return JobError(message)
_SUM_LINE = re.compile(r"^([0-9a-f]{64}) [ *](\S.*)$")
# Allowlist for values placed on a git command line: no leading dash, no
# whitespace or shell/control characters, no option-like tokens.
_GIT_ARG = re.compile(r"^[A-Za-z0-9/._~][A-Za-z0-9._\-/:@~+\\]*$")
_GIT_REF = re.compile(r"^refs/[A-Za-z0-9][A-Za-z0-9._\-/]*$")


def _git_env(token: str | None) -> dict[str, str]:
    env = git_env()
    if token:
        raw_count = env.get("GIT_CONFIG_COUNT", "0").strip()
        try:
            count = int(raw_count) if raw_count else 0
        except ValueError as exc:
            raise JobError(f"invalid GIT_CONFIG_COUNT {raw_count!r}") from exc
        if count < 0:
            raise JobError(f"invalid GIT_CONFIG_COUNT {raw_count!r}")
        cred = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env["GIT_CONFIG_COUNT"] = str(count + 1)
        env[f"GIT_CONFIG_KEY_{count}"] = "http.https://github.com/.extraheader"
        env[f"GIT_CONFIG_VALUE_{count}"] = f"AUTHORIZATION: basic {cred}"
    return env


def _fetch_lock(data_root: Path) -> contextlib.AbstractContextManager[None]:
    """Hold the data root's exclusive update lock; runs hold it shared while they read data."""
    return data_lock(data_root, shared=False)


def _check_sha256sums(tree: Path, branch: str) -> int:
    """Check a fetched tree against its top-level ``SHA256SUMS``, if it has one.

    Every listed file must exist inside ``tree`` as a regular file with the listed SHA-256.
    Files the list does not name are allowed. Returns the number of files checked (0 when
    there is no ``SHA256SUMS``) and raises :class:`JobError` naming every problem found.
    """
    sums = tree / "SHA256SUMS"
    if sums.is_symlink():
        raise JobError(f"data branch {branch!r}: SHA256SUMS is a symlink")
    if not sums.is_file():
        return 0
    try:
        text = sums.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise JobError(f"data branch {branch!r}: cannot read SHA256SUMS: {exc}") from exc
    problems: list[str] = []
    seen: set[str] = set()
    for lineno, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        m = _SUM_LINE.match(line.rstrip("\r"))
        if not m:
            problems.append(f"SHA256SUMS:{lineno}: not '<sha256>  <path>'")
            continue
        digest, raw_rel = m.group(1), m.group(2)
        rel = raw_rel[2:] if raw_rel.startswith("./") else raw_rel
        try:
            rel = safe_relpath(rel, "SHA256SUMS path")
        except JobError:
            problems.append(f"SHA256SUMS:{lineno}: bad path {raw_rel!r}")
            continue
        if rel in seen:
            problems.append(f"SHA256SUMS:{lineno}: repeated path {raw_rel!r}")
            continue
        seen.add(rel)
        path = tree / rel
        if path.is_symlink() or not path.is_file():
            problems.append(f"listed but missing: {rel}")
        elif sha256_file(path) != digest:
            problems.append(f"SHA-256 differs: {rel}")
    if problems:
        raise JobError(
            f"data branch {branch!r} does not match its SHA256SUMS:\n  " + "\n  ".join(problems)
        )
    return len(seen)


def _make_read_only(tree: Path) -> None:
    """Clear the write bits on every regular file and directory under ``tree``, and on ``tree``.

    Jobs see fetched data through their data mount; a read-only tree makes an accidental write,
    delete, create or rename fail instead of changing the shared copy. A process running as root
    ignores these bits, and Windows ignores them on directories, so those are left alone there.
    """
    for dirpath, _dirnames, filenames in os.walk(tree, topdown=False):
        names = filenames if os.name == "nt" else [*filenames, "."]
        for name in names:
            path = Path(dirpath, name)
            st = os.lstat(path)
            if stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode):
                os.chmod(path, stat.S_IMODE(st.st_mode) & ~0o222)


def _extract_archive_atomically(
    root: Path,
    data_root: Path,
    branch: str,
    commit: str,
    dst: Path,
) -> None:
    """Stream ``git archive`` for ``commit`` into staging, write inventory, and swap into ``dst``."""
    if not callable(getattr(tarfile, "data_filter", None)):
        raise JobError("fetch requires tarfile extraction filters (Python 3.11.4 or newer)")
    if not _COMMIT_HEX.fullmatch(commit):
        raise JobError(f"archive commit is not a 40-hex commit SHA: {commit!r}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{dst.name}-tmp-", dir=dst.parent))
    tmp_inv: Path | None = None
    try:
        proc = subprocess.Popen(
            ["git", *GIT_SAFE_OPTIONS, "-C", str(root), "archive", "--format=tar", commit],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=git_env(),
        )
        assert proc.stdout is not None
        archive_timeout = GIT_ARCHIVE_TIMEOUT_SECONDS
        timed_out = threading.Event()

        def _kill_on_timeout() -> None:
            timed_out.set()
            proc.kill()

        timer = threading.Timer(archive_timeout, _kill_on_timeout)
        timer.daemon = True
        timer.start()
        tar_err: BaseException | None = None
        try:
            try:
                with tarfile.open(fileobj=proc.stdout, mode="r|") as tf:
                    tf.extractall(staging, filter="data")
            except (tarfile.TarError, OSError) as exc:
                tar_err = exc
                proc.kill()
            finally:
                proc.stdout.close()
            stderr_bytes = proc.stderr.read() if proc.stderr is not None else b""
            if proc.stderr is not None:
                proc.stderr.close()
            rc = proc.wait()
        finally:
            timer.cancel()
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        if timed_out.is_set():
            raise JobError(f"git archive timed out after {archive_timeout:g} seconds")
        if tar_err is not None:
            if rc != 0 and stderr_bytes:
                raise subprocess.CalledProcessError(
                    rc, proc.args, stderr=stderr_bytes.decode(errors="replace")
                ) from tar_err
            raise JobError(
                f"unsafe or invalid data archive for {commit}: {tar_err}"
            ) from tar_err
        if rc != 0:
            raise subprocess.CalledProcessError(
                rc, proc.args, stderr=stderr_bytes.decode(errors="replace")
            )
        _check_sha256sums(staging, branch)
        (staging / COMMIT_MARKER).write_text(commit + "\n", encoding="utf-8")
        _make_read_only(staging)
        inv = compute_data_inventory(staging, branch, commit)
        inv_path = data_inventory_path(data_root, branch)
        if inv_path.parent.is_symlink() or inv_path.is_symlink():
            raise JobError(f"unsafe symlink at data inventory path for {branch!r}")
        inv_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_inv_name = tempfile.mkstemp(prefix=f".{inv_path.stem}-", dir=inv_path.parent)
        tmp_inv = Path(tmp_inv_name)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(inv, indent=1, sort_keys=True) + "\n")

        backup: Path | None = None
        if dst.exists() or dst.is_symlink():
            backup = Path(tempfile.mkdtemp(prefix=f".{dst.name}-old-", dir=dst.parent))
            backup.rmdir()
            dst.rename(backup)
        try:
            staging.rename(dst)
            try:
                os.replace(tmp_inv, inv_path)
            except OSError:
                # A failed atomic replacement leaves the old inventory in place.
                dst.rename(staging)
                raise
            tmp_inv = None
        except OSError:
            if backup is not None:
                backup.rename(dst)
            raise
        if backup is not None:
            if backup.is_dir() and not backup.is_symlink():
                with contextlib.suppress(OSError):
                    _rmtree_force(backup)
            else:
                backup.unlink()
    except BaseException:
        if tmp_inv is not None:
            tmp_inv.unlink(missing_ok=True)
        if staging.exists():
            with contextlib.suppress(OSError):
                _rmtree_force(staging)
        raise


def fetch(
    job: str,
    root: Path,
    *,
    remote: str | None = None,
    config: ReprojobConfig | None = None,
    jobs_dir: Path | None = None,
) -> dict[str, str]:
    """Fetch all data branches declared by ``job`` into ``<root>/<data_dir>/<branch>/``.

    Returns a mapping of ``{branch: commit_sha}``. A job without ``data_branches`` does nothing
    and returns ``{}``.
    """
    cfg = config or load_config(root)
    directory = resolve_jobs_dir(root, cfg, jobs_dir)
    spec, _ = load_job(job, directory, config=cfg)
    if not spec["data_branches"]:
        return {}

    effective_remote = cfg.data.remote if remote is None else remote
    if (
        not isinstance(effective_remote, str)
        or not effective_remote.strip()
        or effective_remote.startswith("-")
        or not _GIT_ARG.fullmatch(effective_remote)
    ):
        raise JobError(f"invalid git remote {effective_remote!r}")
    data_dir = safe_relpath(cfg.data.dir, "data.dir")
    data_root = root / data_dir
    ref_prefix = cfg.data.ref_prefix.rstrip("/")
    if not ref_prefix.startswith("refs/"):
        raise JobError(f"data.ref_prefix must start with 'refs/': {cfg.data.ref_prefix!r}")
    token = os.environ.get("REPROJOB_GIT_TOKEN") or os.environ.get("GH_TOKEN")
    env = _git_env(token)

    out: dict[str, str] = {}
    with _fetch_lock(data_root):
        for branch in spec["data_branches"]:
            validate_branch_name(branch, "data_branches")
            remote_ref = cfg.data.refs.get(branch, f"refs/heads/{branch}")
            local_ref = f"{ref_prefix}/{branch}"
            if not _GIT_REF.fullmatch(remote_ref) or ".." in remote_ref:
                raise JobError(f"invalid remote ref {remote_ref!r}")
            if not _GIT_REF.fullmatch(local_ref) or ".." in local_ref:
                raise JobError(f"invalid local ref {local_ref!r}")
            try:
                fetched = subprocess.run(
                    [
                        "git",
                        *GIT_SAFE_OPTIONS,
                        "-C",
                        str(root),
                        "fetch",
                        "--quiet",
                        "--no-write-fetch-head",
                        "--depth",
                        "1",
                        "--",
                        effective_remote,
                        f"+{remote_ref}:{local_ref}",
                    ],
                    check=False,
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=GIT_FETCH_TIMEOUT_SECONDS,
                )
            except subprocess.TimeoutExpired as exc:
                raise JobError(
                    f"git fetch timed out after {GIT_FETCH_TIMEOUT_SECONDS:g} seconds"
                ) from exc
            if fetched.returncode != 0:
                raise _git_failure("fetch", fetched)
            try:
                resolved = subprocess.run(
                    [
                        "git",
                        *GIT_SAFE_OPTIONS,
                        "-C",
                        str(root),
                        "rev-parse",
                        f"{local_ref}^{{commit}}",
                    ],
                    check=False,
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=GIT_REV_PARSE_TIMEOUT_SECONDS,
                )
            except subprocess.TimeoutExpired as exc:
                raise JobError(
                    f"git rev-parse timed out after {GIT_REV_PARSE_TIMEOUT_SECONDS:g} seconds"
                ) from exc
            if resolved.returncode != 0:
                raise _git_failure("rev-parse", resolved)
            commit = resolved.stdout.strip()
            if not _COMMIT_HEX.fullmatch(commit):
                raise JobError(f"resolved ref {local_ref!r} is not a 40-hex commit SHA: {commit!r}")
            dst = data_root / branch
            _extract_archive_atomically(root, data_root, branch, commit, dst)
            out[branch] = commit
            print(f"{branch}: {commit}")
    return out


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for fetching a job's configured Git data branches."""
    ap = argparse.ArgumentParser(
        prog="reprojob fetch",
        description="Fetch a job's configured read-only Git data branches.",
    )
    ap.add_argument("job", help="job name (<jobs_dir>/<job>.json)")
    ap.add_argument(
        "--root",
        type=Path,
        default=Path.cwd(),
        help="repository root (default: current directory)",
    )
    ap.add_argument("--jobs-dir", type=Path, help="override jobs directory")
    ap.add_argument("--config", type=Path, help="path to reprojob config file")
    ap.add_argument("--remote", help="override git remote name (default from config: origin)")
    args = ap.parse_args(argv)

    root = args.root.resolve()
    try:
        cfg = load_config(root, args.config)
        fetch(args.job, root, remote=args.remote, config=cfg, jobs_dir=args.jobs_dir)
        return 0
    except (JobError, ConfigError, subprocess.CalledProcessError, OSError) as exc:
        print(f"reprojob fetch: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
