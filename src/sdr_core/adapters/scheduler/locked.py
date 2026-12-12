"""Run a command unless a previous run still holds the lock: `locked.py LOCKFILE -- ARGV...`.

Standalone and stdlib-only: schedulers run it as `python -I locked.py`, outside the package.
A busy lock exits 0 without running, so an overlapping run is silent. Otherwise the exit code is
the command's. The lock goes away with the process, even when it is killed.
"""

import os
import subprocess
import sys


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
    if len(args) < 3 or args[1] != "--":
        print("usage: locked.py LOCKFILE -- ARGV...", file=sys.stderr)
        return 2
    lockfile = os.path.abspath(args[0])
    os.makedirs(os.path.dirname(lockfile), exist_ok=True)
    with open(lockfile, "a+b") as handle:
        if not _try_lock(handle):
            return 0
        # On POSIX the child inherits the locked descriptor: the lock lasts while the command
        # runs, even if this wrapper is killed first.
        inherit = () if os.name == "nt" else (handle.fileno(),)
        return subprocess.run(args[2:], check=False, pass_fds=inherit).returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
