from datetime import UTC, datetime

import pytest

from nix_apify.transforms import TRANSFORMS, TransformError, apply

NOW = datetime(2026, 12, 11, 0, 0, tzinfo=UTC)


def test_registry_exact():
    """TRANSFORMS is the ONE registry of pipeline transforms; the two call forms are separate."""
    from nix_apify.transforms import CALLS

    assert set(TRANSFORMS) == {
        "int", "float", "bool", "iso8601", "relative_ago", "minutes_to_s",
        "list", "lower", "first", "str",
    }  # fmt: skip
    assert CALLS == ("coalesce", "concat", "const", "each")
    for call in CALLS:  # a bare call name is never a pipeline step
        with pytest.raises(TransformError):
            apply(f"a|{call}", {"a": 1})
    for head_only in ("coalesce(b)", "concat(b)", "const(1)"):  # they head a spec; only each() follows a pipe
        with pytest.raises(TransformError):
            apply(f"a|{head_only}", {"a": 1})


def test_call_then_spaced_pipe():
    assert apply("coalesce(a, b) |lower", {"b": "X"}) == "x"
    assert apply("coalesce(a, b)  | lower", {"b": "X"}) == "x"
    assert apply("const(Q) |lower", {}) == "q"


def test_int_float():
    assert TRANSFORMS["int"]("12") == 12
    assert TRANSFORMS["int"](12.0) == 12
    assert TRANSFORMS["float"]("1.5") == 1.5
    with pytest.raises(TransformError):
        TRANSFORMS["int"]("abc")


@pytest.mark.parametrize(
    "v,out",
    [(True, True), ("Yes", True), ("TRUE", True), ("1", True), (1, True),
     (False, False), ("no", False), ("false", False), ("0", False), (0, False)],
)  # fmt: skip
def test_bool(v, out):
    assert TRANSFORMS["bool"](v) is out


def test_bool_rejects_garbage():
    with pytest.raises(TransformError):
        TRANSFORMS["bool"]("maybe")
    with pytest.raises(TransformError):
        TRANSFORMS["bool"](2)


def test_iso8601_roundtrip_and_tz():
    assert TRANSFORMS["iso8601"]("2026-12-01T10:00:00Z") == "2026-12-01T10:00:00Z"
    assert TRANSFORMS["iso8601"]("2026-12-01T12:00:00+02:00") == "2026-12-01T10:00:00Z"
    assert TRANSFORMS["iso8601"]("2026-12-01") == "2026-12-01T00:00:00Z"
    with pytest.raises(TransformError):
        TRANSFORMS["iso8601"]("not a date")


def test_relative_ago():
    f = TRANSFORMS["relative_ago"]
    assert f("3 days ago", now=NOW) == "2026-12-08T00:00:00Z"
    assert f("an hour ago", now=NOW) == "2026-12-10T23:00:00Z"
    assert f("a day ago", now=NOW) == "2026-12-10T00:00:00Z"
    assert f("2 weeks ago", now=NOW) == "2026-11-27T00:00:00Z"
    assert f("30 seconds ago", now=NOW) == "2026-12-10T23:59:30Z"
    assert f("yesterday", now=NOW) == "2026-12-10T00:00:00Z"
    with pytest.raises(TransformError):
        f("someday", now=NOW)


def test_relative_ago_never_reads_the_clock():
    """No base, no answer: the wall clock is never a fallback."""
    with pytest.raises(TransformError):
        TRANSFORMS["relative_ago"]("1 day ago")
    with pytest.raises(TransformError):
        apply("t|relative_ago", {"t": "1 day ago"})


def test_relative_ago_is_based_on_the_run():
    from nix_apify.transforms import RunContext

    ctx = RunContext(run_id="wdgRun1", observed_at="2026-12-11T00:00:00Z", slug="widget-finder")
    assert apply("t|relative_ago", {"t": "1 day ago"}, ctx) == "2026-12-10T00:00:00Z"
    assert apply("coalesce(iso|iso8601, t|relative_ago)", {"t": "2 hours ago"}, ctx) == "2026-12-10T22:00:00Z"


def test_minutes_to_s():
    assert TRANSFORMS["minutes_to_s"]("12") == 720
    assert TRANSFORMS["minutes_to_s"](1.5) == 90


def test_list_lower_first():
    assert TRANSFORMS["list"]("a") == ["a"]
    assert TRANSFORMS["list"](["a"]) == ["a"]
    assert TRANSFORMS["lower"]("AbC") == "abc"
    assert TRANSFORMS["first"](["x", "y"]) == "x"
    assert TRANSFORMS["first"]([]) is None


def test_apply_paths_and_chain():
    item = {"stats": {"views": "7"}, "tags": ["Q", "r"], "n": None}
    assert apply("stats.views|int", item) == 7
    assert apply("tags.0|lower", item) == "q"
    assert apply("tags|first|lower", item) == "q"
    assert apply("missing.path", item) is None
    assert apply("missing.path|int", item) is None  # transforms skipped on None
    assert apply("n|int", item) is None


def test_apply_coalesce_const():
    item = {"a": None, "b": "x", "c": "y"}
    assert apply("coalesce(a,b,c)", item) == "x"
    assert apply("coalesce(a,zz)", item) is None
    assert apply("const(5)", item) == 5
    assert apply("const(1.5)", item) == 1.5
    assert apply("const(true)", item) is True
    assert apply("const(hello)", item) == "hello"
    assert apply("coalesce(a,b)|lower", {"b": "X"}) == "x"


def test_apply_unknown_transform():
    with pytest.raises(TransformError):
        apply("a|nope", {"a": 1})


# ---- fix round 1: crash-proof transforms, spec parsing ----
def test_nonfinite_rejected():
    for bad in ("nan", "inf", "-inf", float("nan"), float("inf")):
        with pytest.raises(TransformError):
            TRANSFORMS["float"](bad)
        with pytest.raises(TransformError):
            TRANSFORMS["minutes_to_s"](bad)
        with pytest.raises(TransformError):
            TRANSFORMS["int"](bad)
    with pytest.raises(TransformError):
        apply("const(nan)", {})
    with pytest.raises(TransformError):
        apply("const(inf)", {})


def test_apply_never_leaks_raw_exceptions():
    from nix_apify.transforms import RunContext

    ctx = RunContext(run_id="r", observed_at="2026-12-11T00:00:00Z", slug="s")
    with pytest.raises(TransformError):
        apply("a|relative_ago", {"a": "99999999999 years ago"}, ctx)
    with pytest.raises(TransformError):
        apply("a|minutes_to_s", {"a": 1e308})
    with pytest.raises(TransformError):
        apply("a|iso8601", {"a": 1e30})
    with pytest.raises(TransformError):
        apply("a|lower", {"a": 5})


def test_const_with_pipe_inside_parens():
    assert apply("const(a|b)", {}) == "a|b"
    assert apply("const(a|b)|lower", {}) == "a|b"


def test_validate_spec():
    from nix_apify.transforms import validate_spec

    validate_spec("a.b|int|lower")
    validate_spec("coalesce(a,b)|first")
    validate_spec("const(5)")
    for bad in ("a|ini", "a|", "|int", "coalesce(a", "coalesce()", "const()", "const(nan)", "", "a|coalesce"):
        with pytest.raises(TransformError):
            validate_spec(bad)


def test_source_paths():
    from nix_apify.transforms import source_paths

    assert source_paths("a.b|int") == ["a.b"]
    assert source_paths("coalesce(a, b)|lower") == ["a", "b"]
    assert source_paths("const(x)") == []


# ---- str: numbers to a decimal string, never an exponent ----
@pytest.mark.parametrize(
    "v,out",
    [(3, "3"), (-4, "-4"), (2.5, "2.5"), (1e-7, "0.0000001"), (1e20, "100000000000000000000"),
     (3.0, "3"), (-0.0, "0"), (10**30, "1000000000000000000000000000000"), ("abc", "abc"), ("", ""),
     (True, "true"), (False, "false")],
)  # fmt: skip
def test_str(v, out):
    assert TRANSFORMS["str"](v) == out


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), [1], {"a": 1}])
def test_str_rejects(bad):
    with pytest.raises(TransformError):
        TRANSFORMS["str"](bad)


def test_str_in_a_pipeline():
    assert apply("n|str", {"n": 7}) == "7"
    assert apply("n|str", {"n": None}) is None
    assert apply("n|str", {}) is None


# ---- coalesce arms are full pipelines ----
def test_coalesce_arm_pipelines():
    spec = "coalesce(madeIso|iso8601, madeEpoch|iso8601)"
    assert apply(spec, {"madeIso": "2026-12-01T12:00:00+02:00"}) == "2026-12-01T10:00:00Z"
    assert apply(spec, {"madeEpoch": 0}) == "1970-01-01T00:00:00Z"
    assert apply(spec, {}) is None


def test_coalesce_arm_pipeline_then_outer_chain():
    assert apply("coalesce(a|first, b)|lower", {"a": ["X"], "b": "Y"}) == "x"
    assert apply("coalesce(a|first, b)|lower", {"a": [], "b": "Y"}) == "y"  # first of [] is null: next arm


def test_coalesce_nested_calls_keep_their_commas():
    assert apply("coalesce(a, coalesce(b, c)|lower, const(x,y))", {"c": "Q"}) == "q"
    assert apply("coalesce(a, coalesce(b, c), const(x,y))", {}) == "x,y"
    assert apply("coalesce(a, const(5)|str)", {}) == "5"


def test_coalesce_arm_transform_error_rejects_the_row():
    with pytest.raises(TransformError):
        apply("coalesce(a|int, b)", {"a": "not a number", "b": 1})


def test_coalesce_arms_validated_at_load():
    from nix_apify.transforms import validate_spec

    validate_spec("coalesce(a|int, b.c|lower|first)")
    validate_spec("coalesce(a, coalesce(b, c|int))|str")
    for bad in ("coalesce(a|nope, b)", "coalesce(a, b|)", "coalesce(a, )", "coalesce(a, coalesce(b)",
                "coalesce(a, b))", "coalesce(a, b)x", "coalesce(a, const())", "coalesce(a, b(c))"):  # fmt: skip
        with pytest.raises(TransformError):
            validate_spec(bad)


def test_coalesce_source_paths_cover_every_arm():
    from nix_apify.transforms import source_paths

    assert source_paths("coalesce(a|int, coalesce(b.c, const(z)), d|lower)") == ["a", "b.c", "d"]


# ---- run-context sources: @run.observed_at, @run.id, @actor.slug ----
def _ctx():
    from nix_apify.transforms import RunContext

    return RunContext(run_id="wdgRun000000001", observed_at="2026-12-11T12:01:00Z", slug="widget-finder")


def test_run_context_sources():
    item = {"@run": {"id": "from-the-row"}}  # a raw key never shadows the reserved name
    assert apply("@run.observed_at", item, _ctx()) == "2026-12-11T12:01:00Z"
    assert apply("@run.id", item, _ctx()) == "wdgRun000000001"
    assert apply("@actor.slug", item, _ctx()) == "widget-finder"
    assert apply("@actor.slug|lower|list", item, _ctx()) == ["widget-finder"]
    assert apply("coalesce(madeIso|iso8601, @run.observed_at)", {}, _ctx()) == "2026-12-11T12:01:00Z"
    assert apply("coalesce(madeIso|iso8601, @run.observed_at)", {"madeIso": "2026-01-01"}, _ctx()) == (
        "2026-01-01T00:00:00Z"
    )


def test_run_context_source_without_a_context_is_an_error():
    with pytest.raises(TransformError):
        apply("@run.id", {})


@pytest.mark.parametrize("bad", ["@run", "@run.nope", "@run.id.x", "@actor", "@actor.name", "@other.x", "@",
                                 "coalesce(a, @run.bogus)", "@run.id|nope"])  # fmt: skip
def test_reserved_at_names_refused(bad):
    from nix_apify.transforms import validate_spec

    with pytest.raises(TransformError):
        validate_spec(bad)


def test_run_context_sources_are_not_raw_paths():
    from nix_apify.transforms import source_paths

    assert source_paths("@run.observed_at|iso8601") == []
    assert source_paths("coalesce(a, @run.id, @actor.slug)") == ["a"]


@pytest.mark.parametrize(
    ("year", "text"),
    [(1, "0001"), (999, "0999"), (1000, "1000"), (2026, "2026")],
)
def test_iso8601_zero_pads_the_year(year, text):
    import re

    out = TRANSFORMS["iso8601"](f"{text}-01-02T03:04:05Z")
    assert out == f"{text}-01-02T03:04:05Z"
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", out)
    # epoch input goes through the same formatter
    assert TRANSFORMS["iso8601"](datetime(year, 1, 2, 3, 4, 5, tzinfo=UTC).timestamp()) == out


@pytest.mark.parametrize(("year", "text"), [(1, "0001"), (999, "0999"), (2026, "2026")])
def test_relative_ago_zero_pads_the_year(year, text):
    import re

    out = TRANSFORMS["relative_ago"]("30 seconds ago", now=datetime(year, 1, 2, 3, 4, 35, tzinfo=UTC))
    assert out == f"{text}-01-02T03:04:05Z"
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", out)


def test_no_year_via_strftime():
    """glibc does not zero-pad %Y below year 1000 (macOS does), so output would differ by platform.
    This guard is platform-independent: no source file may format a year through strftime."""
    from pathlib import Path

    import nix_apify

    offenders = [p.name for p in Path(nix_apify.__file__).parent.glob("*.py") if "%Y" in p.read_text()]
    assert offenders == []
