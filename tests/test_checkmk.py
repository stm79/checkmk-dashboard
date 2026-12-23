"""
Tests for checkmk.py – unit tests that do not require a live Checkmk instance.
All HTTP calls are intercepted with a mock httpx2 transport.
"""

import importlib
import json
import os
import sys
import pytest
import httpx2

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

@pytest.fixture
def anyio_backend():
    return "asyncio"


def _reload_checkmk(**env_overrides):
    """(Re-)import checkmk with the given environment variables set."""
    for key, value in env_overrides.items():
        os.environ[key] = value
    # Remove the cached module so its module-level os.getenv calls run again
    sys.modules.pop("checkmk", None)
    import checkmk as mod
    return mod


# ---------------------------------------------------------------------------
# validate_config
# ---------------------------------------------------------------------------

class TestValidateConfig:
    def test_raises_when_all_missing(self):
        mod = _reload_checkmk(CMK_URL="", CMK_USER="", CMK_SECRET="")
        with pytest.raises(RuntimeError, match="CMK_URL"):
            mod.validate_config()

    def test_raises_when_some_missing(self):
        mod = _reload_checkmk(CMK_URL="https://checkmk.example.com", CMK_USER="", CMK_SECRET="")
        with pytest.raises(RuntimeError, match="CMK_USER"):
            mod.validate_config()

    def test_no_raise_when_all_present(self):
        mod = _reload_checkmk(
            CMK_URL="https://checkmk.example.com",
            CMK_USER="automation",
            CMK_SECRET="secret",
        )
        mod.validate_config()  # should not raise


# ---------------------------------------------------------------------------
# _find_ticket
# ---------------------------------------------------------------------------

class TestFindTicket:
    @pytest.mark.parametrize("comment, expected", [
        ("INC0012345 – disk full", "INC0012345"),
        ("inc9999 problem acknowledged", "INC9999"),
        ("INC-1234", "INC-1234"),
        ("https://helpdesk.example.com/browse/INC-1234", "INC-1234"),
        ("See ticket INC-1234 for more information", "INC-1234"),
        ("Server-1 down, INC-1234", "INC-1234"),
    ])
    def test_ticket_found(self, comment, expected):
        mod = _reload_checkmk(TICKET_PATTERN="INC")
        assert mod._find_ticket(comment) == expected

    @pytest.mark.parametrize("comment", [
        "no ticket here",
        "acked since monday, waiting for vendor",
        "incorrect threshold, fixing",
        "INCIDENT 42 reported by phone",
        "XINC-1234",
        "INC-",
    ])
    def test_no_ticket(self, comment):
        mod = _reload_checkmk(TICKET_PATTERN="INC")
        assert mod._find_ticket(comment) is None

    def test_custom_pattern(self):
        mod = _reload_checkmk(TICKET_PATTERN="KT1")
        assert mod._find_ticket("https://x.atlassian.net/browse/KT1-5542") == "KT1-5542"
        assert mod._find_ticket("INC001 ignored") is None


# ---------------------------------------------------------------------------
# get_problems – mocked HTTP responses
# ---------------------------------------------------------------------------

MOCK_SERVICES = [
    # Critical, unacknowledged
    {
        "extensions": {
            "host_name": "server01",
            "description": "CPU load",
            "state": 2,
            "plugin_output": "CRIT - load 95%",
            "acknowledged": 0,
            "comments_with_extra_info": [],
            "last_state_change": "2024-01-01T00:00:00Z",
        }
    },
    # Warning, unacknowledged
    {
        "extensions": {
            "host_name": "server02",
            "description": "Disk /var",
            "state": 1,
            "plugin_output": "WARN - 85% used",
            "acknowledged": 0,
            "comments_with_extra_info": [],
            "last_state_change": "2024-01-01T01:00:00Z",
        }
    },
    # Critical but acknowledged with ticket
    {
        "extensions": {
            "host_name": "server03",
            "description": "Memory",
            "state": 2,
            "plugin_output": "CRIT - memory 99%",
            "acknowledged": 1,
            "comments_with_extra_info": [[1, "user", "INC0099 – investigating", 4, 1704067200]],
            "last_state_change": "2024-01-01T02:00:00Z",
        }
    },
    # Acknowledged but without a ticket → should fall into warning bucket
    {
        "extensions": {
            "host_name": "server04",
            "description": "Network",
            "state": 1,
            "plugin_output": "WARN - packet loss",
            "acknowledged": 1,
            "comments_with_extra_info": [[2, "user", "checking", 4, 1704070800]],
            "last_state_change": "2024-01-01T03:00:00Z",
        }
    },
    # Acknowledged; the ticket is only in a plain user comment → stays critical
    {
        "extensions": {
            "host_name": "server05",
            "description": "Backup",
            "state": 2,
            "plugin_output": "CRIT - last backup failed",
            "acknowledged": 1,
            "comments_with_extra_info": [
                [3, "user", "INC-777 planned maintenance last week", 1, 1704000000],
                [4, "user", "looking into it", 4, 1704074400],
            ],
            "last_state_change": "2024-01-01T04:00:00Z",
        }
    },
]


class MockTransport(httpx2.AsyncBaseTransport):
    """Returns a canned JSON response for service requests, and no hosts."""

    def __init__(self, payload: dict, status_code: int = 200):
        self._payload = payload
        self._status_code = status_code

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        payload = {"value": []} if "/host/" in request.url.path else self._payload
        return httpx2.Response(
            self._status_code,
            headers={"Content-Type": "application/json"},
            content=json.dumps(payload).encode(),
        )


@pytest.mark.anyio
async def test_get_problems_categorises_services(monkeypatch):
    mod = _reload_checkmk(
        CMK_URL="http://mock-checkmk.example.com/site",
        CMK_USER="automation",
        CMK_SECRET="dummy",
        CMK_SITE="",
        TICKET_PATTERN="INC",
    )

    transport = MockTransport({"value": MOCK_SERVICES})
    async with httpx2.AsyncClient(transport=transport) as client:
        result = await mod.get_problems(client)

    assert {c["host"] for c in result["critical"]} == {"server01", "server05"}

    assert len(result["warning"]) == 2  # server02 + server04 (ack without ticket)
    warning_hosts = {w["host"] for w in result["warning"]}
    assert "server02" in warning_hosts
    assert "server04" in warning_hosts

    assert len(result["acknowledged"]) == 1
    assert result["acknowledged"][0]["host"] == "server03"
    assert result["acknowledged"][0]["ticket"] == "INC0099"

    # Acknowledgement comments can hold internal notes; they must not reach the browser.
    for bucket in result.values():
        for item in bucket:
            assert "ack_comment" not in item
            assert "investigating" not in str(item)


@pytest.mark.anyio
async def test_get_problems_raises_on_http_error(monkeypatch):
    mod = _reload_checkmk(
        CMK_URL="http://mock-checkmk.example.com/site",
        CMK_USER="automation",
        CMK_SECRET="dummy",
        CMK_SITE="",
    )

    transport = MockTransport({}, status_code=503)
    async with httpx2.AsyncClient(transport=transport) as client:
        with pytest.raises(httpx2.HTTPStatusError):
            await mod.get_problems(client)


# ---------------------------------------------------------------------------
# Host tag / label filtering
# ---------------------------------------------------------------------------

_FILTER_VARS = ("CMK_TAGS_INCLUDE", "CMK_TAGS_EXCLUDE", "CMK_LABELS_INCLUDE", "CMK_LABELS_EXCLUDE")


def _svc(host, tags=None, host_labels=None, labels=None, state=2, name="svc"):
    return {"extensions": {
        "host_name": host, "description": name, "state": state,
        "plugin_output": "", "acknowledged": 0, "comments_with_extra_info": [],
        "last_state_change": "", "host_tags": tags or {},
        "host_labels": host_labels or {}, "labels": labels or {},
    }}


FILTER_SERVICES = [
    _svc("prod-ber", tags={"criticality": "prod", "location": "berlin", "snmp_ds": "no-snmp"},
         host_labels={"team": "net"}),
    _svc("prod-ham", tags={"criticality": "prod", "location": "hamburg", "snmp": "snmp"},
         host_labels={"team": "sys"}, labels={"customer": "acme"}),
    _svc("test-ber", tags={"criticality": "test", "location": "berlin"},
         host_labels={"team": "net", "cmk/os_family": "linux"}),
    _svc("legacy",   tags=[["criticality", "prod"]]),  # list-of-pairs form
]


@pytest.fixture
def filtered(monkeypatch):
    """Return a coroutine factory: run get_problems with the given filter env."""
    async def run(**filters):
        for var in _FILTER_VARS:
            monkeypatch.setenv(var, filters.get(var, ""))
        mod = _reload_checkmk(CMK_URL="http://mock", CMK_USER="u", CMK_SECRET="s", CMK_SITE="")
        transport = MockTransport({"value": FILTER_SERVICES})
        async with httpx2.AsyncClient(transport=transport) as client:
            result = await mod.get_problems(client)
        return {i["host"] for bucket in result.values() for i in bucket}
    yield run
    sys.modules.pop("checkmk", None)


@pytest.mark.anyio
@pytest.mark.parametrize("env, expected", [
    ({}, {"prod-ber", "prod-ham", "test-ber", "legacy"}),
    ({"CMK_TAGS_INCLUDE": "criticality:prod"}, {"prod-ber", "prod-ham", "legacy"}),
    ({"CMK_TAGS_INCLUDE": "criticality:prod, location:berlin"}, {"prod-ber"}),
    ({"CMK_TAGS_INCLUDE": "location:berlin|location:hamburg"}, {"prod-ber", "prod-ham", "test-ber"}),
    ({"CMK_TAGS_INCLUDE": "location:*"}, {"prod-ber", "prod-ham", "test-ber"}),
    ({"CMK_TAGS_INCLUDE": "location:ber*"}, {"prod-ber", "test-ber"}),
    ({"CMK_TAGS_INCLUDE": "ham*"}, {"prod-ham"}),
    ({"CMK_LABELS_INCLUDE": "cmk/*"}, {"test-ber"}),
    ({"CMK_TAGS_INCLUDE": "location:ber"}, set()),           # no "*" = exact
    ({"CMK_TAGS_INCLUDE": "snmp"}, {"prod-ham"}),            # bare = tag id
    ({"CMK_TAGS_INCLUDE": "prod", "CMK_TAGS_EXCLUDE": "berlin"}, {"prod-ham", "legacy"}),
    ({"CMK_TAGS_EXCLUDE": "criticality:test,snmp"}, {"prod-ber", "legacy"}),
    ({"CMK_LABELS_INCLUDE": "team:net"}, {"prod-ber", "test-ber"}),
    ({"CMK_LABELS_INCLUDE": "customer"}, {"prod-ham"}),     # bare = label key, service label
    ({"CMK_LABELS_INCLUDE": "cmk/os_family:linux"}, {"test-ber"}),
    ({"CMK_LABELS_EXCLUDE": "team"}, {"legacy"}),
    ({"CMK_TAGS_INCLUDE": "criticality:prod", "CMK_LABELS_EXCLUDE": "team:sys"}, {"prod-ber", "legacy"}),
])
async def test_filters(filtered, env, expected):
    assert await filtered(**env) == expected


@pytest.mark.parametrize("raw", ["criticality:", ":prod", "a|", "a:b|:c"])
def test_invalid_filter_raises(monkeypatch, raw):
    monkeypatch.setenv("CMK_TAGS_INCLUDE", raw)
    sys.modules.pop("checkmk", None)
    with pytest.raises(RuntimeError, match="CMK_TAGS_INCLUDE"):
        import checkmk  # noqa: F401
    sys.modules.pop("checkmk", None)


# ---------------------------------------------------------------------------
# Custom tiles
# ---------------------------------------------------------------------------

def _host(name, ok, tags=None, labels=None):
    return {"extensions": {"name": name, "num_services_ok": ok,
                           "tags": tags or {}, "labels": labels or {}}}


@pytest.fixture
def run_tiles(monkeypatch):
    ok_queries = []

    async def run(services, hosts, host_status=200, problem_hosts=(), problem_host_status=200, **env):
        for var in _FILTER_VARS:
            monkeypatch.setenv(var, "")
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        mod = _reload_checkmk(CMK_URL="http://mock", CMK_USER="u", CMK_SECRET="s", CMK_SITE="")

        def handler(request):
            if "/host/" in request.url.path and "query" in request.url.params:
                return httpx2.Response(problem_host_status, json={"value": list(problem_hosts)})
            if "/host/" in request.url.path:
                return httpx2.Response(host_status, json={"value": hosts})
            query = json.loads(request.url.params["query"])
            if query["op"] == "and":  # OK services of all service tiles
                ok_queries.append(query["expr"])
                wanted = [s for s in services if s["extensions"]["state"] == 0]
            else:
                wanted = [s for s in services if s["extensions"]["state"] > 0]
            return httpx2.Response(200, json={"value": wanted})

        async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as client:
            return await mod.get_problems(client)
    run.ok_queries = ok_queries
    yield run
    sys.modules.pop("checkmk", None)


VM, LX = {"env": "vmware", "city": "a"}, {"env": "linux", "city": "b"}
TILE_SERVICES = [_svc("esx1", VM), _svc("esx1", VM, state=1), _svc("esx2", VM, state=3), _svc("lx1", LX)]
TILE_HOSTS = [_host("esx1", 10, VM), _host("esx2", 5, VM), _host("lx1", 7, LX, {"os": "linux"})]


@pytest.mark.anyio
async def test_tiles_count_and_order(run_tiles):
    result = await run_tiles(
        TILE_SERVICES, TILE_HOSTS,
        TILE_10_NAME="Linux", TILE_10_TAGS="env:linux",
        TILE_2_NAME="VMware", TILE_2_TAGS="env:vmware",
        TILE_3_NAME="", TILE_3_TAGS="",  # empty entries are skipped
    )
    assert result["tiles"] == [
        {"name": "VMware", "critical": 1, "warning": 2, "ok": 15},
        {"name": "Linux", "critical": 1, "warning": 0, "ok": 7},
    ]


@pytest.mark.anyio
async def test_tiles_respect_global_filter(run_tiles):
    result = await run_tiles(TILE_SERVICES, TILE_HOSTS, CMK_TAGS_INCLUDE="city:b",
                             TILE_1_NAME="All", TILE_1_TAGS="env:*")
    assert result["tiles"] == [{"name": "All", "critical": 1, "warning": 0, "ok": 7}]


@pytest.mark.anyio
async def test_tiles_by_host_label(run_tiles):
    result = await run_tiles([_svc("lx1", LX, {"os": "linux"})], TILE_HOSTS,
                             TILE_1_NAME="Linux", TILE_1_LABELS="os:linux")
    assert result["tiles"] == [{"name": "Linux", "critical": 1, "warning": 0, "ok": 7}]


@pytest.mark.anyio
@pytest.mark.parametrize("env, expected", [
    ({"TILE_1_HOSTS": "esx1"}, (1, 1, 10)),
    ({"TILE_1_HOSTS": "ESX2, lx1"}, (1, 1, 12)),
    ({"TILE_1_HOSTS": "esx*"}, (1, 2, 15)),
    ({"TILE_1_HOSTS": "esx"}, (0, 0, 0)),
    ({"TILE_1_HOSTS": "esx1,lx1", "TILE_1_TAGS": "env:vm*"}, (1, 1, 10)),
])
async def test_tiles_by_host_name(run_tiles, env, expected):
    tile, = (await run_tiles(TILE_SERVICES, TILE_HOSTS, TILE_1_NAME="T", **env))["tiles"]
    assert (tile["critical"], tile["warning"], tile["ok"]) == expected


@pytest.mark.anyio
async def test_acknowledged_problems_not_counted_in_tiles(run_tiles):
    svc = _svc("esx1", VM)
    svc["extensions"].update(acknowledged=1, comments_with_extra_info=[[1, "u", "INC-1", 4, 0]])
    result = await run_tiles([svc], TILE_HOSTS, TICKET_PATTERN="INC",
                             TILE_1_NAME="VMware", TILE_1_TAGS="env:vmware")
    assert len(result["acknowledged"]) == 1
    assert result["tiles"] == [{"name": "VMware", "critical": 0, "warning": 0, "ok": 15}]


@pytest.mark.anyio
async def test_failed_host_query_keeps_problems(run_tiles):
    result = await run_tiles(TILE_SERVICES, [], host_status=500,
                             TILE_1_NAME="VMware", TILE_1_TAGS="env:vmware")
    assert len(result["critical"]) == 2
    assert result["tiles"] == [{"name": "VMware", "critical": 1, "warning": 2, "ok": None}]


@pytest.mark.parametrize("env", [
    {"TILE_1_NAME": "VMware"},
    {"TILE_1_TAGS": "env:vmware"},
    {"TILE_1_HOSTS": "esx1"},
    {"TILE_1_NAME": "VMware", "TILE_1_TAGS": "env:"},
    {"TILE_1_IGNORE_EXCLUDE": "a:b"},
    {"TILE_1_NAME": "VMware", "TILE_1_TAGS": "env:vmware", "TILE_1_IGNORE_EXCLUDE": "typo:x"},
])
def test_invalid_tile_raises(monkeypatch, env):
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    sys.modules.pop("checkmk", None)
    with pytest.raises(RuntimeError, match="TILE_1_"):
        import checkmk  # noqa: F401
    sys.modules.pop("checkmk", None)


UPD = {"type": "updates"}
UPDATE_SERVICES = [
    _svc("win1", labels=UPD, state=1, name="Windows Updates"),
    _svc("win2", labels=UPD, state=0, name="Windows Updates"),
    _svc("lab1", labels={**UPD, "team": "lab"}, state=2, name="Windows Updates"),
    _svc("win1", state=2, name="CPU"),
    _svc("win2", state=0, name="CPU"),
]


@pytest.mark.anyio
@pytest.mark.parametrize("env, expected", [
    # Excluded globally, and the tile does not lift it
    ({"TILE_1_SERVICE_LABELS": "type:updates"}, (0, 0, 0)),
    # Only the named exclude is lifted: team:lab stays hidden
    ({"TILE_1_SERVICE_LABELS": "type:updates", "TILE_1_IGNORE_EXCLUDE": "type:updates"}, (0, 1, 1)),
    ({"TILE_1_SERVICES": "windows up*", "TILE_1_IGNORE_EXCLUDE": "type:updates"}, (0, 1, 1)),
    ({"TILE_1_SERVICES": "windows up*", "TILE_1_IGNORE_EXCLUDE": "type:updates, team:lab"}, (1, 1, 1)),
    ({"TILE_1_SERVICES": "cpu", "TILE_1_HOSTS": "win*"}, (1, 0, 1)),
])
@pytest.mark.parametrize("exclude", ["type:updates, team:lab", "type:updates|team:lab"])
async def test_tile_ignores_named_excludes(run_tiles, exclude, env, expected):
    result = await run_tiles(UPDATE_SERVICES, [], CMK_LABELS_EXCLUDE=exclude, TILE_1_NAME="T", **env)
    # The main lists never show the excluded services
    assert [(i["host"], i["service"]) for i in result["critical"]] == [("win1", "CPU")]
    assert result["warning"] == []
    tile, = result["tiles"]
    assert (tile["critical"], tile["warning"], tile["ok"]) == expected


@pytest.mark.anyio
async def test_ok_service_query(run_tiles):
    await run_tiles([], [], TILE_1_NAME="T", TILE_1_SERVICES="Windows Up*",
                    TILE_1_SERVICE_LABELS="type:updates|type:sec*|patch, x*",
                    TILE_2_NAME="U", TILE_2_SERVICE_LABELS="x*")
    (state, tiles), = run_tiles.ok_queries  # one request for all tiles
    assert state == {"op": "=", "left": "state", "right": "0"}
    first, second = tiles["expr"]
    assert first["expr"] == [
        {"op": "or", "expr": [{"op": "~~", "left": "description", "right": "^windows\\ up.*$"}]},
        {"op": "or", "expr": [
            {"op": "=", "left": "labels", "right": "'type' 'updates'"},
            {"op": "~", "left": "labels", "right": "'type' '^sec.*$'"},
            {"op": "~", "left": "labels", "right": "'patch' '.'"},
        ]},
    ]
    assert second["expr"] == [{"op": ">=", "left": "state", "right": "0"}]  # not expressible: match all


@pytest.mark.anyio
async def test_failed_host_query_does_not_blank_service_tiles(run_tiles):
    result = await run_tiles(UPDATE_SERVICES, [], host_status=500,
                             TILE_1_NAME="Hosts", TILE_1_HOSTS="win1",
                             TILE_2_NAME="CPU", TILE_2_SERVICES="CPU")
    assert [t["ok"] for t in result["tiles"]] == [None, 1]


# ---------------------------------------------------------------------------
# Hosts that are not UP
# ---------------------------------------------------------------------------

def _down(name, state=1, tags=None, labels=None, ack=None):
    return {"extensions": {
        "name": name, "state": state, "plugin_output": "no ping", "last_state_change": 0,
        "acknowledged": 1 if ack else 0,
        "comments_with_extra_info": [[1, "u", ack, 4, 0]] if ack else [],
        "tags": tags or {}, "labels": labels or {},
    }}


def _rows(result):
    return {k: [(i["host"], i["service"]) for i in result[k]] for k in ("critical", "warning", "acknowledged")}


@pytest.mark.anyio
async def test_problem_hosts_are_listed(run_tiles):
    result = await run_tiles(
        [_svc("lx1", LX)], [], TICKET_PATTERN="INC",
        problem_hosts=[_down("esx1"), _down("sw1", state=2), _down("esx2", ack="INC-7 secret"),
                       _down("esx3", ack="no ticket")],
    )
    assert _rows(result) == {
        "critical": [("esx1", "Host DOWN"), ("esx3", "Host DOWN"), ("lx1", "svc")],  # hosts first
        "warning": [("sw1", "Host UNREACHABLE")],
        "acknowledged": [("esx2", "Host DOWN")],
    }
    assert result["acknowledged"][0]["ticket"] == "INC-7"
    assert [i["is_host"] for i in result["critical"]] == [True, True, False]
    assert "secret" not in str(result)


@pytest.mark.anyio
async def test_problem_hosts_respect_filters(run_tiles):
    result = await run_tiles([], [], CMK_TAGS_INCLUDE="env:vmware", CMK_LABELS_EXCLUDE="team:lab",
                             problem_hosts=[_down("esx1", tags=VM), _down("lx1", tags=LX),
                                            _down("esx2", tags=VM, labels={"team": "lab"})])
    assert _rows(result)["critical"] == [("esx1", "Host DOWN")]


@pytest.mark.anyio
async def test_problem_hosts_in_tiles(run_tiles):
    result = await run_tiles(
        [], TILE_HOSTS, problem_hosts=[_down("esx1", tags=VM), _down("esx2", state=2, tags=VM)],
        TILE_1_NAME="VMware", TILE_1_TAGS="env:vmware",
        TILE_2_NAME="Services", TILE_2_TAGS="env:vmware", TILE_2_SERVICES="*",
    )
    assert [(t["critical"], t["warning"]) for t in result["tiles"]] == [(1, 1), (0, 0)]


@pytest.mark.anyio
async def test_failed_problem_host_query_is_an_error(run_tiles):
    with pytest.raises(httpx2.HTTPStatusError):
        await run_tiles([], [], problem_host_status=500)
