"""One reconciliation at a time. Persist intent before each management write."""

import json
import os
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

import httpx

from .api import Account, Failure, ForbiddenProbe, Management
from .history import History
from .policy import Quota, Window, priorities


@dataclass
class Entry:
    last: int
    pending: int | None = None
    cached: Quota | None = None
    retry_at: int = 0


@dataclass
class State:
    baseline: int
    entries: dict[str, Entry]
    probes_blocked: bool = False

    @classmethod
    def load(cls, path: Path) -> "State":
        raw = json.loads(path.read_bytes())
        if raw.pop("version") != 1:
            raise Failure("unsupported state version")
        entries = {}
        for key, item in raw.pop("entries").items():
            cached = item.pop("cached")
            q = (
                None
                if cached is None
                else Quota(
                    cached["observed"],
                    Window(**cached["short"]),
                    Window(**cached["weekly"]),
                    cached["blocked"],
                )
            )
            entries[key] = Entry(cached=q, **item)
        state = cls(entries=entries, **raw)
        if not entries or type(state.baseline) is not int or type(state.probes_blocked) is not bool:
            raise Failure("invalid state")
        for entry in entries.values():
            if type(entry.last) is not int or (
                entry.pending is not None and type(entry.pending) is not int
            ):
                raise Failure("invalid priority state")
        return state

    def save(self, path: Path) -> None:
        tmp = path.with_suffix(".tmp")
        with tmp.open("w") as f:
            json.dump({"version": 1, **asdict(self)}, f, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(path)
        fd = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def enroll(accounts: dict[str, Account], baseline: int) -> State:
    entries = {
        k: Entry(baseline) for k, a in accounts.items() if a.enabled and a.priority == baseline
    }
    if not entries:
        raise Failure("no matching accounts")
    return State(baseline, entries)


def reconcile(
    api: Management,
    state: State,
    save: Callable[[], None],
    now: int,
    mode: str,
    history: History | None = None,
) -> None:
    accounts = api.accounts()
    managed = {}
    problems = []
    for key, entry in state.entries.items():
        a = accounts.get(key)
        if not a or (not a.enabled and mode != "restore"):
            print(key[:8], "missing" if not a else "disabled")
            continue
        if a.priority not in (entry.last, entry.pending):
            problems.append(f"{key[:8]} manual override")
            continue
        entry.last = a.priority
        entry.pending = None
        managed[key] = a

    quotas: dict[str, Quota | None] = {}
    for key, a in managed.items():
        if mode == "restore":
            continue
        entry = state.entries[key]
        q = max(
            (v for v in (a.quota, entry.cached) if v and v.fresh(now)),
            key=lambda v: v.observed,
            default=None,
        )
        if (
            not q
            and mode in ("observe", "apply")
            and not a.unavailable
            and not state.probes_blocked
            and now >= entry.retry_at
        ):
            entry.retry_at = now + 900
            save()
            try:
                observed = api.probe(a, now)
                if not observed.fresh(now):
                    raise Failure("invalid usage window")
                q = observed
            except Failure as exc:
                if isinstance(exc, ForbiddenProbe):
                    state.probes_blocked = True
                    save()
                problems.append(f"{key[:8]} {exc}")
            except (httpx.HTTPError, ValueError, TypeError, KeyError, OverflowError) as exc:
                problems.append(f"{key[:8]} probe {type(exc).__name__}")
        if q:
            entry.retry_at = 0
        entry.cached = q
        quotas[key] = q
        if history:
            history.observation(now=now, key=key, priority=a.priority, quota=q)
    if mode != "restore" and state.probes_blocked:
        problems.append("chatgpt.com probes suspended after HTTP 403")
    targets = (
        priorities(quotas, now, state.baseline)
        if mode != "restore"
        else dict.fromkeys(managed, state.baseline)
    )
    if mode != "plan":
        save()
    # Promote the replacement before demoting the old winner.
    changes = 0

    def write_order(pair: tuple[str, int]) -> tuple[bool, int]:
        key, target = pair
        return (target <= managed[key].priority, -target)

    for key, target in sorted(targets.items(), key=write_order):
        a = managed[key]
        q = quotas.get(key)
        info = (
            f"weekly={q.weekly.used:g}% reset_in={(q.weekly.reset - now) // 60}m "
            f"short={q.short.used:g}% reset_in={(q.short.reset - now) // 60}m age={now - q.observed}s"
            if q
            else "no fresh quota"
        )
        print(key[:8], info, f"priority={a.priority}->{target}")
        if mode not in ("apply", "restore") or a.priority == target:
            continue
        current = api.accounts().get(key)
        if not current or (current.name, current.priority, current.enabled) != (
            a.name,
            a.priority,
            a.enabled,
        ):
            raise Failure("credential changed during reconciliation")
        entry = state.entries[key]
        entry.pending = target
        save()
        api.set_priority(a, target)
        updated = api.accounts().get(key)
        if not updated or updated.priority != target:
            raise Failure("priority readback mismatch")
        if history:
            history.change(now, key, a.priority, target)
        entry.last = target
        entry.pending = None
        save()
        changes += 1
    if history:
        history.commit()
    print(
        f"mode={mode} managed={len(managed)} fresh={sum(bool(q) for q in quotas.values())} changed={changes}"
    )
    if problems:
        raise Failure(", ".join(problems))
