"""Run a command unless a previous run still holds the lock: `locked.py LOCKFILE -- ARGV...`.

Standalone and stdlib-only: schedulers run it as `python -I locked.py`, outside the package.
A busy lock exits 0 without running, so an overlapping run is silent. Otherwise the exit code is
the command's. The lock goes away with the process, even when it is killed.
"""

import base64
import json
import os
import subprocess
import sys


def encode_job(lock: str, log: str, argv: tuple[str, ...]) -> str:
    """Keep %VAR% and non-ASCII text out of Task Scheduler's argument processing."""
    data = json.dumps([lock, log, argv], ensure_ascii=False).encode("utf-8")
    return base64.b64encode(data).decode("ascii")


def decode_job(payload: str) -> tuple[str, str, list[str]]:
    lock, log, argv = json.loads(base64.b64decode(payload, validate=True))
    if (
        not isinstance(argv, list)
        or not argv
        or not all(isinstance(value, str) for value in (lock, log, *argv))
    ):
        raise ValueError("invalid scheduled job")
    return lock, log, argv


def _try_lock(handle) -> bool:
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def main(args: list[str]) -> int:
    log = None
    if len(args) == 2 and args[0] == "--job":
        lock, log, argv = decode_job(args[1])
    elif len(args) >= 3 and args[1] == "--":
        lock, argv = args[0], args[2:]
    else:
        print("usage: locked.py LOCKFILE -- ARGV...", file=sys.stderr)
        return 2
    lockfile = os.path.abspath(lock)
    os.makedirs(os.path.dirname(lockfile), exist_ok=True)
    with open(lockfile, "a+b") as handle:
        if not _try_lock(handle):
            return 0
        if log is not None:
            with open(log, "ab") as output:
                return subprocess.run(
                    argv, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT
                ).returncode
        # On POSIX the child inherits the locked descriptor: the lock lasts while the command
        # runs, even if this wrapper is killed first.
        inherit = () if os.name == "nt" else (handle.fileno(),)
        return subprocess.run(argv, check=False, pass_fds=inherit).returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
