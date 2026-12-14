import argparse
import fcntl
import os
import sys
import time
from pathlib import Path

import httpx

from .api import BASE, Failure, Management
from .controller import State, enroll, reconcile
from .history import History


def run() -> None:
    parser = argparse.ArgumentParser(description="Reconcile CLIProxy Codex priorities")
    parser.add_argument(
        "mode",
        choices=(
            "enroll",
            "plan",
            "observe",
            "apply",
            "restore",
            "resume-probes",
            "status",
            "history",
            "doctor",
            "explain",
        ),
        nargs="?",
        default="plan",
    )
    parser.add_argument("--baseline", type=int)
    args = parser.parse_args()
    if (args.mode == "enroll") != (args.baseline is not None):
        parser.error("--baseline is required only for enroll")
    os.umask(0o077)
    directory = Path(
        os.environ.get("STATE_DIRECTORY", Path.home() / ".local/state/cliproxy-priority")
    )
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / "state.json"
    history = History(directory / "history.sqlite3")
    with (directory / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        key_path = (
            Path(os.environ.get("CREDENTIALS_DIRECTORY", Path.home() / ".config/cliproxy-priority"))
            / "management-key"
        )
        if key_path.stat().st_mode & 0o077:
            raise Failure("management key permissions too broad")
        token = key_path.read_text().strip()
        if not token or not token.isprintable() or not token.isascii():
            raise Failure("invalid management key")
        with httpx.Client(
            base_url=BASE,
            timeout=httpx.Timeout(10, connect=2),
            trust_env=False,
            follow_redirects=False,
            headers={"Authorization": "Bearer " + token},
        ) as client:
            api = Management(client)
            if args.mode == "explain":
                args.mode = "plan"
            if args.mode == "status":
                state = State.load(path)
                for key, entry in state.entries.items():
                    print(key[:8], "last=" + str(entry.last), "cached=" + str(bool(entry.cached)))
                return
            if args.mode == "history":
                for row in history.recent():
                    print(*row)
                return
            if args.mode == "doctor":
                accounts = api.accounts()
                print("credentials", len(accounts), "managed", len(State.load(path).entries))
                print("fresh", sum(bool(a.quota) for a in accounts.values()))
                return
            if args.mode == "enroll":
                if path.exists():
                    raise Failure("already enrolled")
                state = enroll(api.accounts(), args.baseline)
                state.save(path)
                print("enrolled", len(state.entries))
                return
            state = State.load(path)
            if args.mode == "resume-probes":
                state.probes_blocked = False
                state.save(path)
                return
            reconcile(api, state, lambda: state.save(path), int(time.time()), args.mode, history)
            history.close()


def main() -> int:
    try:
        run()
    except Failure as exc:
        print(exc, file=sys.stderr)
        return 1
    except Exception as exc:
        # Remote JSON, credential names and request headers must stay out of journald.
        print("reconciliation failed:", type(exc).__name__, file=sys.stderr)
        return 1
    return 0
