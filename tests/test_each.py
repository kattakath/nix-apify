"""each(<pipeline>): a per-item list transform, valid only in a chain position (never a spec head)."""

import pytest

from nix_apify.transforms import RunContext, TransformError, apply, source_paths, validate_spec


def test_each_applies_the_pipeline_to_every_item():
    assert apply("n|each(str)", {"n": [1, 2.5, 3]}) == ["1", "2.5", "3"]
    assert apply("t|each(lower)", {"t": ["A", "Bc"]}) == ["a", "bc"]
    assert apply("ids|each(int|str)", {"ids": ["1", 2.0]}) == ["1", "2"]
    assert apply("n|each(str)", {"n": []}) == []


def test_each_null_in_null_out_and_null_items_skip_the_inner_pipeline():
    assert apply("n|each(str)", {}) is None
    assert apply("n|each(str)", {"n": None}) is None
    assert apply("n|each(int|str)", {"n": [1, None, "3"]}) == ["1", None, "3"]  # a null item stays null


@pytest.mark.parametrize("bad", ["x", 5, {"a": 1}, True])
def test_each_needs_a_list(bad):
    with pytest.raises(TransformError):
        apply("n|each(str)", {"n": bad})


def test_each_one_failing_item_rejects_the_whole_value():
    with pytest.raises(TransformError):
        apply("n|each(str)", {"n": ["a", {}]})
    with pytest.raises(TransformError):
        apply("n|each(int)", {"n": ["1", "x"]})


def test_each_in_a_chain_with_other_steps_and_call_heads():
    assert apply("n|each(str)|first", {"n": [7, 8]}) == "7"
    assert apply("n|first|each(str)", {"n": [[1], [2]]}) == ["1"]
    assert apply("coalesce(a, n)|each(str)", {"n": [1]}) == ["1"]
    assert apply("const(5)|list|each(str)", {}) == ["5"]
    assert apply("n | each( int | str ) | first", {"n": ["4"]}) == "4"  # spaces around steps and inside


def test_each_nests():
    assert apply("n|each(each(str))", {"n": [[1], [2]]}) == [["1"], ["2"]]
    with pytest.raises(TransformError):
        apply("n|each(each(str))", {"n": [[1], 2]})  # an inner item that is not a list


def test_each_passes_the_run_to_the_inner_pipeline():
    ctx = RunContext("r1", "2026-12-11T00:00:00Z", "widget-finder")
    assert apply("t|each(relative_ago)", {"t": ["1 day ago"]}, ctx) == ["2026-12-10T00:00:00Z"]
    with pytest.raises(TransformError):
        apply("t|each(relative_ago)", {"t": ["1 day ago"]})  # no run: never the wall clock


@pytest.mark.parametrize(
    "bad",
    [
        "each(str)",  # a spec head: refused, each needs a source
        "each(str)|lower",
        "coalesce(a, each(str))",  # an arm is a spec too
        "a|each",
        "a|each()",
        "a|each(nope)",
        "a|each(str",
        "a|each(str))",
        "a|each(str)x",
        "a|each(|str)",
        "a|each(int|)",
        "a|each(coalesce(b))",  # coalesce/const head a spec, so they are no inner step either
        "a|each(const(1))",
    ],
)
def test_each_is_a_chain_step_never_a_spec_head(bad):
    with pytest.raises(TransformError):
        validate_spec(bad)


def test_each_valid_forms_load():
    validate_spec("a|each(str)")
    validate_spec("a|each(int|str)|first")
    validate_spec("coalesce(a|each(str), b)")
    validate_spec("a|each(each(str))")


def test_each_reads_only_its_source_paths():
    assert source_paths("n|each(int|str)") == ["n"]
