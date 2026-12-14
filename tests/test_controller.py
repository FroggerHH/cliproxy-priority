import json
from datetime import UTC, datetime

import httpx
import pytest

from cliproxy_priority.api import BASE, USAGE, Failure, Management
from cliproxy_priority.controller import State, enroll, reconcile

NOW = 1800000000


def row(name, days):
    return dict(
        provider="codex",
        runtime_only=False,
        disabled=False,
        unavailable=False,
        auth_index="index" + name,
        id_token={"chatgpt_account_id": "private-" + name},
        name=name + ".json",
        priority=-5,
        quota={
            "observed_at": datetime.fromtimestamp(NOW, UTC).isoformat(),
            "signals": {
                "X-Codex-Primary-Window-Minutes": "300",
                "X-Codex-Primary-Used-Percent": "30",
                "X-Codex-Primary-Reset-After-Seconds": "1200",
                "X-Codex-Secondary-Window-Minutes": "10080",
                "X-Codex-Secondary-Used-Percent": "55",
                "X-Codex-Secondary-Reset-At": str(NOW + days * 86400),
            },
        },
    )


class Server:
    def __init__(self):
        self.rows = [row("alice", 3), row("bob", 1)]
        self.patches = []
        self.probes = 0
        self.status = 200
        self.timeout = False
        self.reads = 0
        self.race = False

    def __call__(self, r):
        assert str(r.url).startswith(BASE)
        if r.method == "GET":
            self.reads += 1
            if self.race and self.reads == 3:
                self.rows[1]["priority"] = 42
            return httpx.Response(200, json={"files": self.rows})
        body = json.loads(r.content)
        if r.method == "PATCH":
            assert r.url.path.endswith("/credentials/fields")
            assert set(body) == {"name", "priority"}
            self.patches.append(body)
            target = next(a for a in self.rows if a["name"] == body["name"])
            if body["priority"] is None:
                target.pop("priority", None)
            else:
                target["priority"] = body["priority"]
            if self.timeout:
                raise httpx.ReadTimeout("secret")
            return httpx.Response(200, json={"status": "ok"})
        assert body["url"] == USAGE and body["header"]["Authorization"] == "Bearer $TOKEN$"
        self.probes += 1
        rate = {
            "primary_window": {
                "used_percent": 10,
                "reset_at": NOW + 300 * self.probes,
                "limit_window_seconds": 18000,
            },
            "secondary_window": {
                "used_percent": 40,
                "reset_at": NOW + 60000,
                "limit_window_seconds": 604800,
            },
        }
        return httpx.Response(
            200, json={"status_code": self.status, "body": json.dumps({"rate_limit": rate})}
        )


@pytest.fixture
def scenario(tmp_path):
    server = Server()
    path = tmp_path / "state.json"
    with httpx.Client(base_url=BASE, transport=httpx.MockTransport(server)) as client:
        api = Management(client)
        state = enroll(api.accounts(), -5)
        state.save(path)

        def run(mode="apply", now=NOW):
            current = State.load(path)
            reconcile(api, current, lambda: current.save(path), now, mode)

        yield server, run, path


def test_idempotent_and_restorable(scenario, capsys):
    server, run, path = scenario
    run("plan")
    assert not server.patches
    run()
    run()
    assert [r["priority"] for r in server.rows] == [-4, -3]
    assert len(server.patches) == 2 and not server.probes
    run("restore")
    assert [r["priority"] for r in server.rows] == [-5, -5]
    assert "alice" not in path.read_text() + capsys.readouterr().out


def test_private_probe_cache(scenario):
    server, run, _ = scenario
    server.rows[0]["quota"] = {}
    run("plan")
    assert server.probes == 0
    run("observe")
    assert server.probes == 1 and not server.patches
    run(now=NOW + 299)
    assert server.probes == 1 and len(server.patches) == 2


def test_forbidden_stops_all_probes_across_restarts(scenario):
    server, run, path = scenario
    for r in server.rows:
        r["quota"] = {}
    server.status = 403
    for now in [NOW, NOW + 3600]:
        with pytest.raises(Failure, match="suspended"):
            run(now=now)
    assert State.load(path).probes_blocked
    assert server.probes == 1 and not server.patches


def test_manual_priority_and_disabled_accounts(scenario):
    server, run, _ = scenario
    server.rows[0]["disabled"] = True
    server.rows[1]["priority"] = 55
    server.rows.append(row("new", 1))
    with pytest.raises(Failure, match="manual"):
        run()
    assert not server.patches


def test_write_lost_response(scenario):
    server, run, _ = scenario
    server.timeout = True
    with pytest.raises(httpx.ReadTimeout):
        run()
    server.timeout = False
    run()
    assert len(server.patches) == 2
    run("restore")
    assert all(r["priority"] == -5 for r in server.rows)


def test_race_before_write(scenario):
    server, run, _ = scenario
    server.race = True
    with pytest.raises(Failure, match="changed"):
        run()
    assert not server.patches


def test_reset_does_not_wait_for_failed_probe_cooldown(scenario):
    server, run, _ = scenario
    server.rows[0]["quota"] = {}
    run("observe")
    run("observe", NOW + 301)
    assert server.probes == 2


def test_newer_exhaustion_overrides_cached_observation(scenario):
    server, run, _ = scenario
    run()
    q = server.rows[1]["quota"]
    q["observed_at"] = datetime.fromtimestamp(NOW + 1, UTC).isoformat()
    q["signals"]["X-Codex-Primary-Used-Percent"] = "100"
    run(now=NOW + 1)
    assert [a["priority"] for a in server.rows] == [-4, -6]


def test_unavailable_never_probed(scenario):
    server, run, _ = scenario
    server.rows[0].update(quota={}, unavailable=True)
    run()
    assert server.probes == 0
    assert server.rows[0]["priority"] == -5


def test_probe_failure_backoff(scenario):
    server, run, _ = scenario
    server.rows[0].update(quota={})
    server.status = 429
    with pytest.raises(Failure, match="429"):
        run()
    run(now=NOW + 300)
    assert server.probes == 1


def test_incomplete_listing_fails_closed():
    def handler(request):
        return httpx.Response(200, json={"has_more": True, "files": [row("partial", 1)]})

    with (
        httpx.Client(base_url=BASE, transport=httpx.MockTransport(handler)) as client,
        pytest.raises(Failure, match="incomplete"),
    ):
        Management(client).accounts()


def test_exclude_non_codex_and_unmanaged(scenario):
    server, run, _ = scenario
    server.rows[0]["provider"] = "claude"
    server.rows[1]["runtime_only"] = True
    run()
    assert not server.patches


def test_substitute_account_not_modified(scenario):
    server, run, _ = scenario
    server.rows[0]["id_token"]["chatgpt_account_id"] = "different"
    run()
    assert server.rows[0]["priority"] == -5


def unranked(name="new"):
    item = row(name, 2)
    del item["priority"]
    return item


def test_discovery_history_and_restore(scenario, tmp_path):
    from contextlib import closing

    from cliproxy_priority.history import History

    server, run, path = scenario
    legacy = json.loads(path.read_text())
    legacy["version"] = 1
    for v in legacy["entries"].values():
        del v["originally_unset"], v["clearing"]
    path.write_text(json.dumps(legacy))
    server.rows.extend([unranked(), unranked("second")])
    run("plan")
    assert json.loads(path.read_text()) == legacy
    with (
        httpx.Client(base_url=BASE, transport=httpx.MockTransport(server)) as client,
        closing(History(tmp_path / "audit")) as h,
    ):
        state = State.load(path)
        reconcile(Management(client), state, lambda: state.save(path), NOW, "apply", h)
        assert len(state.entries) == 4
        assert {r[1] for r in h.recent() if r[-1]} == set(state.entries)
    assert [a["priority"] for a in server.rows] == [-4, -2, -3, -3]
    run()
    assert len(server.patches) == 4
    run("restore")
    run("restore")
    assert len(server.patches) == 8
    assert all("priority" not in a for a in server.rows[2:])
    assert all(a["priority"] == -5 for a in server.rows[:2])


@pytest.mark.parametrize(
    "fields",
    [
        {"disabled": True},
        {"runtime_only": True},
        {"source": "config"},
        {"provider": "claude"},
        {"priority": 0},
        {"priority": -5},
        {"priority": True},
        {"priority": "7"},
        {"id_token": {}},
        {"name": "virtual"},
    ],
)
def test_unmanaged_records(scenario, fields):
    server, run, path = scenario
    server.rows.append(unranked() | fields)
    run()
    assert len(State.load(path).entries) == 2
    assert server.rows[-1] == unranked() | fields


def test_enabled_later_and_manual_unset(scenario):
    server, run, path = scenario
    new = unranked()
    new["disabled"] = True
    server.rows.append(new)
    run()
    assert len(State.load(path).entries) == 2
    new["disabled"] = False
    run("observe")
    assert len(State.load(path).entries) == 3 and "priority" not in new
    run()
    del new["priority"]
    with pytest.raises(Failure, match="manual"):
        run()
    assert "priority" not in new


def test_recover_lost_clear_response(scenario):
    server, run, path = scenario
    server.rows.append(unranked())
    run()
    server.timeout = True
    with pytest.raises(httpx.ReadTimeout):
        run("restore")
    assert any(e.clearing for e in State.load(path).entries.values())
    server.timeout = False
    run("restore")
    assert "priority" not in server.rows[-1]
    assert not any(e.clearing for e in State.load(path).entries.values())


def test_initial_unset_and_manual_zero(scenario):
    server, run, path = scenario
    server.rows.append(unranked())
    run("observe")
    server.rows[-1]["priority"] = 0
    with pytest.raises(Failure, match="manual"):
        run()
    assert server.rows[-1]["priority"] == 0
