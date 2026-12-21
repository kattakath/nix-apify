import json

import pytest
from stub_api import fixture

from nix_apify.api import ApifyApi, api_base_from_env, input_schema_of
from nix_apify.errors import EXIT_FAILURE, EXIT_PRICING, EXIT_USAGE, HarnessError

TOKEN = "tok-secret-123"


def make(stub, sleeps=None):
    return ApifyApi(TOKEN, stub.base, sleep=(sleeps.append if sleeps is not None else lambda s: None))


def test_actor_unwraps_and_quotes_path(stub_api):
    stub_api.register("GET", "/acts/example-owner~widget-finder", fixture("actor.json"))
    data = make(stub_api).actor("example-owner/widget-finder")
    assert data["id"] == "wdgAct0000000001"
    rec = stub_api.requests[0]
    assert rec.headers["authorization"] == f"Bearer {TOKEN}"
    assert "token" not in rec.query


def test_build_and_input_schema_helper(stub_api):
    stub_api.register("GET", "/actor-builds/wdgBuild00000001", fixture("build.json"))
    build = make(stub_api).build("wdgBuild00000001")
    assert input_schema_of(build)["required"] == ["query"]
    legacy = {"inputSchema": '{"type": "object"}', "actorDefinition": None}
    assert input_schema_of(legacy) == {"type": "object"}
    with pytest.raises(HarnessError):
        input_schema_of({})


def test_start_run_sends_build_and_cap(stub_api):
    stub_api.register("POST", "/acts/example-owner~widget-finder/runs", fixture("run.json"), status=201)
    run = make(stub_api).start_run("example-owner/widget-finder", {"query": "widgets"}, "1.2.3", 0.5)
    assert run["id"] == "wdgRun000000001"
    rec = stub_api.requests[0]
    assert rec.query == {"build": "1.2.3", "maxTotalChargeUsd": "0.5"}
    assert rec.body == {"query": "widgets"}
    assert rec.headers["content-type"] == "application/json"


def test_get_run_clamps_wait(stub_api):
    stub_api.register("GET", "/actor-runs/wdgRun000000001", fixture("run.json"))
    api = make(stub_api)
    api.get_run("wdgRun000000001", wait_s=500)
    api.get_run("wdgRun000000001", wait_s=10)
    assert [r.query["waitForFinish"] for r in stub_api.requests] == ["60", "10"]


def test_token_never_in_url_or_error(stub_api):
    stub_api.register("GET", "/acts/example-owner~widget-finder", fixture("error_401.json"), status=401)
    with pytest.raises(HarnessError) as ei:
        make(stub_api).actor("example-owner/widget-finder")
    assert ei.value.code == EXIT_FAILURE
    assert "401" in ei.value.msg and "user-or-token-not-found" in ei.value.msg
    assert TOKEN not in ei.value.msg
    assert all(TOKEN not in json.dumps({"q": r.query, "p": r.path}) for r in stub_api.requests)


def test_dataset_items_pages(stub_api):
    items = fixture("dataset_items.json")

    def page(rec):
        off, lim = int(rec.query["offset"]), int(rec.query["limit"])
        return items[off : off + lim]

    stub_api.register("GET", "/datasets/wdgDataset00001/items", page)
    got = list(make(stub_api).iter_dataset_items("wdgDataset00001", page_size=2))
    assert got == items
    calls = stub_api.calls("GET", "/datasets/wdgDataset00001/items")
    assert [c.query["offset"] for c in calls] == ["0", "2", "4", "6"]
    assert calls[0].query["clean"] == "true" and calls[0].query["format"] == "json"


def test_retry_429_then_200(stub_api):
    path = "/actor-runs/wdgRun000000001"
    stub_api.register("GET", path, {"error": {"type": "rate-limit-exceeded", "message": "slow"}}, status=429)
    stub_api.register("GET", path, fixture("run.json"))
    sleeps = []
    assert make(stub_api, sleeps).get_run("wdgRun000000001")["status"] == "SUCCEEDED"
    assert len(stub_api.requests) == 2 and len(sleeps) == 1


def test_four_503s_raise(stub_api):
    stub_api.register("GET", "/actor-runs/r1", {"error": {"type": "boom", "message": "x"}}, status=503)
    sleeps = []
    with pytest.raises(HarnessError) as ei:
        make(stub_api, sleeps).get_run("r1")
    assert ei.value.code == EXIT_FAILURE and "503" in ei.value.msg
    assert len(stub_api.requests) == 4 and sleeps == [0.5, 1.0, 2.0]


def test_non_retryable_not_retried(stub_api):
    stub_api.register(
        "GET", "/actor-runs/r1", {"error": {"type": "record-not-found", "message": "x"}}, status=404
    )
    with pytest.raises(HarnessError):
        make(stub_api).get_run("r1")
    assert len(stub_api.requests) == 1


def test_api_base_from_env():
    assert api_base_from_env({}) == "https://api.apify.com/v2"
    for ok in ("http://127.0.0.1:5000/v2", "http://localhost:1/v2", "http://[::1]:9/v2"):
        assert api_base_from_env({"NIX_APIFY_API_BASE": ok}) == ok
    with pytest.raises(HarnessError) as ei:
        api_base_from_env({"NIX_APIFY_API_BASE": "https://evil.example.invalid/v2"})
    assert ei.value.code == EXIT_USAGE
    assert "NIX_APIFY_API_BASE" in ei.value.msg and "evil" not in ei.value.msg


# --- fix round 1 ---------------------------------------------------------------------------
def test_token_stripped_and_never_in_exception(stub_api):
    stub_api.register("GET", "/actor-runs/r1", fixture("run.json"))
    ApifyApi("tok-SECRET\n", stub_api.base, sleep=lambda s: None).get_run("r1")
    assert stub_api.requests[0].headers["authorization"] == "Bearer tok-SECRET"
    for bad in ("tok-SECRET\x00x", "tok-SECRET\nmore", "  ", ""):
        with pytest.raises(HarnessError) as ei:
            ApifyApi(bad, stub_api.base)
        assert ei.value.code == EXIT_USAGE and "tok-SECRET" not in ei.value.msg


def test_post_503_not_retried(stub_api):
    path = "/acts/example-owner~widget-finder/runs"
    stub_api.register("POST", path, {"error": {"type": "boom", "message": "x"}}, status=503)
    sleeps = []
    with pytest.raises(HarnessError) as ei:
        make(stub_api, sleeps).start_run("example-owner/widget-finder", {}, "1.2.3", 0.5)
    assert ei.value.code == EXIT_FAILURE and "outcome unknown" in ei.value.msg
    assert len(stub_api.requests) == 1 and sleeps == []


def test_post_429_then_201_retried(stub_api):
    path = "/acts/example-owner~widget-finder/runs"
    stub_api.register("POST", path, {"error": {"type": "rate-limit-exceeded", "message": "x"}}, status=429)
    stub_api.register("POST", path, fixture("run.json"), status=201)
    run = make(stub_api).start_run("example-owner/widget-finder", {}, "1.2.3", 0.5)
    assert run["id"] == "wdgRun000000001" and len(stub_api.requests) == 2


def test_redirect_refused_and_not_followed(stub_api):
    from stub_api import StubApi

    other = StubApi().start()
    try:
        other.register("GET", "/actor-runs/r1", fixture("run.json"))
        stub_api.register(
            "GET", "/actor-runs/r1", {}, status=302, headers={"Location": other.base + "/actor-runs/r1"}
        )
        with pytest.raises(HarnessError) as ei:
            make(stub_api).get_run("r1")
        assert ei.value.code == EXIT_FAILURE and "302" in ei.value.msg
        assert other.requests == []
    finally:
        other.stop()


def test_iter_dataset_items_survives_short_middle_page(stub_api):
    sizes = iter([2, 1, 2, 0])
    n = [0]

    def page(rec):
        k = next(sizes)
        out = [{"id": f"w{n[0] + i}"} for i in range(k)]
        n[0] += k
        return out

    stub_api.register("GET", "/datasets/d1/items", page)
    got = list(make(stub_api).iter_dataset_items("d1", page_size=2))
    assert len(got) == 5
    assert [c.query["offset"] for c in stub_api.calls("GET", "/datasets/d1/items")] == ["0", "2", "4", "6"]


def test_api_base_rejects_bad_scheme_and_lookalikes():
    for bad in (
        "ftp://127.0.0.1/v2",
        "file://localhost/v2",
        "http://localhost:x/v2",
        "http://localhost.evil.example/v2",
        "http://127.0.0.1@evil.example/v2",
    ):
        with pytest.raises(HarnessError) as ei:
            api_base_from_env({"NIX_APIFY_API_BASE": bad})
        assert ei.value.code == EXIT_USAGE and "NIX_APIFY_API_BASE" in ei.value.msg


def test_me_read_once_per_client(stub_api):
    # issue #3: the token's user is read once per process (one client per CLI command), never from disk
    stub_api.register("GET", "/users/me", {"data": {"id": "u1"}})
    api = make(stub_api)
    assert api.me()["id"] == "u1" and api.me()["id"] == "u1"
    assert len(stub_api.calls("GET", "/users/me")) == 1


def test_me_failure_is_not_cached(stub_api):
    stub_api.register("GET", "/users/me", {"error": {"type": "x", "message": "no"}}, status=401)
    stub_api.register("GET", "/users/me", {"data": {"id": "u1"}})
    api = make(stub_api)
    with pytest.raises(HarnessError):
        api.me()
    assert api.me()["id"] == "u1"
    assert len(stub_api.calls("GET", "/users/me")) == 2


@pytest.mark.parametrize("status", [401, 403])
def test_me_unreadable_by_scope_exit_4(stub_api, status):
    # issue #4 (ruling 2026-12-21, A): the owner check stays fail-closed, but says the scope is the cause
    stub_api.register("GET", "/users/me", {"error": {"type": "x", "message": "no"}}, status=status)
    with pytest.raises(HarnessError) as ei:
        make(stub_api).me()
    assert ei.value.code == EXIT_PRICING
    assert ei.value.msg == "token cannot read /users/me (scope); the owner check needs it"
    assert TOKEN not in ei.value.msg


@pytest.mark.parametrize("status", [404, 500])
def test_me_other_failures_unchanged_exit_1(stub_api, status):
    stub_api.register("GET", "/users/me", {"error": {"type": "x", "message": "no"}}, status=status)
    with pytest.raises(HarnessError) as ei:
        make(stub_api).me()
    assert ei.value.code == EXIT_FAILURE


def test_me_cache_hands_out_copies(stub_api):
    stub_api.register("GET", "/users/me", {"data": {"id": "u1"}})
    api = make(stub_api)
    api.me()["id"] = "tampered"
    assert api.me()["id"] == "u1"
