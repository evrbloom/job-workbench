"""Process-local, fail-closed boundary for the synthetic offline entry point.

Activate before importing app.main. This is a regression guard for trusted code,
not an operating-system sandbox for hostile Python/native extensions.
"""

from __future__ import annotations

import os
import sys
import sysconfig
from pathlib import Path

_run_dir: Path | None = None
_database: Path | None = None


def require_database_path(value: str | Path | None = None) -> Path:
    if _database is None or _run_dir is None:
        raise RuntimeError("Use python -I scripts/offline_check.py; isolation is required")
    candidate = Path(value) if value is not None else _database
    if not candidate.is_absolute() or candidate.resolve() != _database:
        raise PermissionError("Only the fresh synthetic database is allowed")
    if candidate.is_symlink() or _run_dir.is_symlink():
        raise PermissionError("Symlink database paths are forbidden")
    return _database


def activate(run_dir: Path) -> Path:
    """Accept an empty directory created exclusively by this invocation."""
    global _run_dir, _database
    if _run_dir is not None or "app.main" in sys.modules:
        raise RuntimeError("Isolation must be activated once, before app.main import")
    project = Path(__file__).resolve().parents[2]
    runs = project / ".offline-runs"
    run_dir = run_dir.resolve()
    if runs.is_symlink() or not run_dir.is_relative_to(runs.resolve()):
        raise PermissionError("Run output must be inside the project .offline-runs directory")
    if not run_dir.is_dir() or any(run_dir.iterdir()):
        raise PermissionError("Run directory must be new and empty")
    _run_dir = run_dir
    _database = run_dir / "synthetic.sqlite3"
    # Clear every inherited application setting, including future additions.
    for key in list(os.environ):
        if key.startswith("JOB_HUNTER_") or key in {
            "DATABASE_URL",
            "PYTHONPATH",
            "PYTHONHOME",
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "ALL_PROXY",
            "http_proxy",
            "https_proxy",
            "all_proxy",
        }:
            del os.environ[key]
    os.environ.update(
        {
            "JOB_HUNTER_DB_PATH": str(_database),
            "JOB_HUNTER_LOG_FILE": str(run_dir / "offline.log"),
            "JOB_HUNTER_LOG_LEVEL": "WARNING",
            "JOB_HUNTER_DEV_RECORD": "0",
            "JOB_HUNTER_CAPTURE_DIR": str(run_dir / "disabled-captures"),
            "TMPDIR": str(run_dir),
        }
    )
    sys.dont_write_bytecode = True
    # Only interpreter libraries and third-party package directories may be
    # borrowed. No source application/config/data directory is on this list.
    libraries = {Path(sys.base_prefix).resolve()}
    for key in ("stdlib", "platstdlib", "purelib", "platlib"):
        libraries.add(Path(sysconfig.get_path(key)).resolve())
    readable = [
        project / "backend/app",
        project / "backend/config",
        project / "tests",
        project / "scripts",
        project / "docs/decisions.md",
        run_dir,
        *libraries,
        Path("/usr/share/zoneinfo"),
        Path("/var/db/timezone").resolve(),
        Path("/etc/localtime").resolve(),
        Path("/dev/null"),
        Path("/dev/urandom"),
    ]

    def check_path(value: object, *, write: bool = False) -> None:
        if isinstance(value, int):
            return
        path = Path(os.fsdecode(value)).resolve()
        roots = [run_dir] if write else readable
        if not any(path == root or path.is_relative_to(root) for root in roots):
            raise PermissionError("Offline file access outside approved roots")

    def audit(event: str, args: tuple) -> None:
        if event in {
            "socket.connect",
            "socket.bind",
            "socket.getaddrinfo",
            "socket.gethostbyname",
            "socket.gethostbyaddr",
            "socket.sendto",
            "socket.sendmsg",
            "subprocess.Popen",
            "os.system",
            "os.exec",
            "os.posix_spawn",
            "os.fork",
            "pty.spawn",
        }:
            raise PermissionError(f"Offline operation forbidden: {event}")
        if event == "open":
            mode, flags = args[1], args[2]
            write = (isinstance(mode, str) and any(c in mode for c in "wax+")) or (
                isinstance(flags, int)
                and bool(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND))
            )
            check_path(args[0], write=write)
        elif event == "sqlite3.connect":
            require_database_path(args[0])
        elif event in {"os.listdir", "os.scandir"}:
            check_path(args[0] if args[0] is not None else os.getcwd())
        elif event in {"os.remove", "os.rmdir", "os.mkdir", "os.chmod", "os.truncate"}:
            check_path(args[0], write=True)
        elif event in {"os.rename", "os.link", "os.symlink"}:
            check_path(args[0], write=True)
            check_path(args[1], write=True)

    sys.addaudithook(audit)
    return _database
