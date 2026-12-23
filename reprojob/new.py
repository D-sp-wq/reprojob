"""Write a job file from a command line: ``reprojob new <job> [options] -- <command>``.

Everything after ``--`` becomes the job's ``command``; a leading ``python`` (or
``python3``, ``python3.12`` and so on) becomes ``{python}``. The result goes
through the same validation as ``reprojob run`` before it is written, and an
existing job file is never overwritten.
"""

from __future__ import annotations

import argparse
import json
import shlex
import sys
from pathlib import Path
from typing import Any

from reprojob.config import ConfigError, load_config
from reprojob.run import (
    PYTHON_NAME,
    JobError,
    parse_job_bytes,
    resolve_jobs_dir,
)

# Canonical key order of a written job file (the five required keys).
_KEY_ORDER = ("description", "paths", "workdir", "command", "timeout_minutes")

DEFAULT_TIMEOUT_MINUTES = 30


def _split_at_ddash(argv: list[str]) -> tuple[list[str], list[str]]:
    """Split ``argv`` at the first standalone ``--`` into (options, command)."""
    if "--" in argv:
        i = argv.index("--")
        return argv[:i], argv[i + 1 :]
    return argv, []


def _default_workdir(paths: list[str], root: Path) -> str:
    """Pick a workdir that lies inside one of the paths.

    The first path that is a directory wins; otherwise the first path itself.
    """
    for rel in paths:
        if (root / rel).is_dir():
            return rel
    return paths[0]


def _script_word(root: Path, command: list[str]) -> str | None:
    """Return the first command word that is an existing file of the repository."""
    for word in command:
        if PYTHON_NAME.fullmatch(word):
            continue
        rel = Path(word).as_posix()
        if rel.startswith(("..", "/", "~")):
            continue
        if _is_repo_file(root, rel):
            return rel
    return None


def build_spec(
    name: str,
    command: list[str],
    *,
    root: Path,
    paths: list[str] | None,
    workdir: str | None,
    timeout: int,
    description: str | None,
) -> tuple[dict[str, Any], str | None]:
    """Build a validated job specification from a command line.

    Returns ``(spec, note)`` where ``note`` is a human-readable line about an
    automatically chosen path, or ``None``.
    """
    if not command or not all(isinstance(w, str) and w for w in command):
        raise JobError("a non-empty command after '--' is needed")
    expanded = [
        "{python}" if PYTHON_NAME.fullmatch(w) else w for w in command
    ]
    note: str | None = None
    if paths:
        for rel in paths:
            if (root / rel).is_symlink():
                raise JobError(f"path {rel!r} is a symlink; reprojob copies real files only")
        used_paths = list(paths)
        script = _script_word(root, expanded)
    else:
        script = _script_word(root, expanded)
        if script is None:
            raise JobError(
                "no command word is a file of the repository; pass --path "
                "(repeatable) with the files or directories the job reads"
            )
        if "/" not in script:
            raise JobError(
                f"{script!r} sits in the repository root; reprojob jobs run inside a "
                "copied input path — move the script into a subdirectory, or pass "
                "--path and --workdir that cover it"
            )
        used_paths = [Path(script).parent.as_posix()]
        note = (
            f"path {script!r} was found in the command and its directory is used; "
            "check it is what the job reads"
        )
        script = None  # the parent directory now carries the file
    if workdir is None:
        workdir, expanded = _default_workdir(used_paths, root, script, expanded)
    else:
        expanded = _strip_workdir_prefix(expanded, workdir)
    if description is None:
        shown = ["python" if w == "{python}" else w for w in expanded]
        description = f"{name}: {shlex.join(shown)}"
    spec: dict[str, Any] = {
        "description": description,
        "paths": used_paths,
        "workdir": workdir,
        "command": expanded,
        "timeout_minutes": timeout,
    }
    # The same validation that `reprojob run` applies when it loads the job.
    parse_job_bytes(name, json.dumps(spec).encode(), source="<reprojob new>")
    return spec, note


def _is_repo_file(root: Path, rel: str) -> bool:
    """True when ``rel`` is an existing, non-symlink file inside ``root``."""
    p = root / rel
    try:
        return p.is_file() and not p.is_symlink()
    except OSError:
        return False


def _strip_workdir_prefix(command: list[str], workdir: str) -> list[str]:
    """Make command words relative to ``workdir`` when they carry its prefix."""
    prefix = workdir.rstrip("/") + "/"
    return [w[len(prefix):] if w.startswith(prefix) else w for w in command]


def _default_workdir(
    paths: list[str],
    root: Path,
    script: str | None,
    command: list[str],
) -> tuple[str, list[str]]:
    """Pick a workdir that lies inside one of the paths.

    The parent directory of the command's script word wins when it lies inside
    a path (the command words then lose that prefix). Otherwise the first path
    that is a directory, and otherwise the first path itself.
    """
    if script is not None:
        parent = Path(script).parent.as_posix()
        if parent != ".":
            for rel in paths:
                p = rel.rstrip("/")
                if parent == p or parent.startswith(p + "/"):
                    return parent, _strip_workdir_prefix(command, parent)
    for rel in paths:
        if (root / rel).is_dir():
            return rel, _strip_workdir_prefix(command, rel)
    return paths[0], command


def _render(spec: dict[str, Any]) -> str:
    """Serialize ``spec`` with a stable key order and a trailing newline."""
    ordered = {k: spec[k] for k in _KEY_ORDER}
    for k in spec:
        if k not in ordered:
            ordered[k] = spec[k]
    return json.dumps(ordered, indent=2) + "\n"


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for ``reprojob new``."""
    raw = list(sys.argv[1:] if argv is None else argv)
    options, command = _split_at_ddash(raw)
    ap = argparse.ArgumentParser(
        prog="reprojob new",
        description="Write a job file from a command line (everything after '--').",
    )
    ap.add_argument("job", help="job name (lower-case letters, digits and '-')")
    ap.add_argument(
        "--path",
        action="append",
        default=[],
        metavar="PATH",
        help="repository-relative file or directory the job reads (repeatable)",
    )
    ap.add_argument(
        "--workdir",
        help="repository-relative working directory (default: chosen so it lies inside one of the paths)",
    )
    ap.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_TIMEOUT_MINUTES,
        metavar="MINUTES",
        help=f"timeout in minutes (default: {DEFAULT_TIMEOUT_MINUTES})",
    )
    ap.add_argument("--description", help="job description (default: the job name and the command)")
    ap.add_argument(
        "--print",
        dest="print_only",
        action="store_true",
        help="write the job file to standard output instead of the jobs directory",
    )
    ap.add_argument(
        "--root",
        type=Path,
        default=Path.cwd(),
        help="repository root (default: current directory)",
    )
    ap.add_argument("--jobs-dir", type=Path, help="override jobs directory")
    ap.add_argument("--config", type=Path, help="path to reprojob config file")
    args = ap.parse_args(options)

    root = args.root.resolve()
    try:
        if "--" not in raw:
            raise JobError("the command must follow '--': reprojob new <job> ... -- <command words>")
        cfg = None if args.print_only else load_config(root, args.config)
        spec, note = build_spec(
            args.job,
            command,
            root=root,
            paths=args.path or None,
            workdir=args.workdir,
            timeout=args.timeout,
            description=args.description,
        )
        text = _render(spec)
        if args.print_only:
            sys.stdout.write(text)
            return 0
        assert cfg is not None
        directory = resolve_jobs_dir(root, cfg, args.jobs_dir)
        if not directory.resolve().is_relative_to(root):
            raise JobError(f"jobs directory {directory} is outside the repository {root}")
        target = directory / f"{args.job}.json"
        if not target.resolve().is_relative_to(root):
            raise JobError(f"{target} is outside the repository {root}")
        if target.exists():
            raise JobError(
                f"{target} exists; reprojob never overwrites a job file, pass --print or another name"
            )
        directory.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        print(f"Wrote {target.relative_to(root)}")
        if note:
            print(note)
        print(f"Run it:  reprojob run {args.job}")
        return 0
    except (JobError, ConfigError) as exc:
        print(f"reprojob new: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
