"""concat(a, b, ...): arms are full pipelines; their results are unioned in order, first occurrence wins."""

import pytest

from nix_apify.errors import EXIT_USAGE, HarnessError
from nix_apify.profile import load_profile
from nix_apify.transforms import CALLS, RunContext, TransformError, apply, source_paths, validate_spec


def test_concat_is_a_registered_call():
    assert "concat" in CALLS


def test_empty_list_and_a_scalar_give_the_scalar_as_a_list():
    assert apply("concat(tags, category)", {"tags": [], "category": "gadget"}) == ["gadget"]


def test_list_and_a_scalar_already_in_it_dedupe():
    assert apply("concat(tags, category)", {"tags": ["gadget", "tool"], "category": "gadget"}) == [
        "gadget",
        "tool",
    ]


def test_order_is_arm_order_and_first_occurrence_wins():
    item = {"a": ["x", "y", "x"], "b": ["z", "y"], "c": "w"}
    assert apply("concat(a, b, c)", item) == ["x", "y", "z", "w"]


def test_all_arms_empty_or_null_give_null():
    assert apply("concat(tags, category)", {"tags": [], "category": None}) is None
    assert apply("concat(tags, category)", {}) is None


def test_empty_string_and_dict_are_values_not_skipped():
    assert apply("concat(a, b)", {"a": "", "b": {}}) == ["", {}]


def test_dict_items_dedupe_by_value():
    item = {"a": [{"k": 1, "v": "x"}], "b": [{"v": "x", "k": 1}, {"k": 2}]}
    assert apply("concat(a, b)", item) == [{"k": 1, "v": "x"}, {"k": 2}]


def test_dedupe_is_json_equality_not_python_equality():
    # Python: 1 == 1.0 == True; JSON-canonical: three different values
    assert apply("concat(a, b, c)", {"a": 1, "b": 1.0, "c": True}) == [1, 1.0, True]


def test_arm_pipelines_and_outer_chain():
    item = {"t": ["A", "B"], "c": "b"}
    assert apply("concat(t|each(lower), c)", item) == ["a", "b"]
    assert apply("concat(t, c|lower)|each(lower)", item) == ["a", "b", "b"]  # outer chain after the union
    assert apply("concat(coalesce(x, c), const(z))", item) == ["b", "z"]
    assert apply("concat(concat(c, t|first), t)", item) == ["b", "A", "B"]  # nests


def test_arm_reads_the_run():
    ctx = RunContext("r1", "2026-12-11T00:00:00Z", "widget-finder")
    assert apply("concat(@actor.slug, tags)", {"tags": ["t"]}, ctx) == ["widget-finder", "t"]


def test_arm_error_rejects_the_row():
    with pytest.raises(TransformError):
        apply("concat(tags, n|int)", {"tags": ["a"], "n": "many"})


def test_coalesce_unchanged_first_non_null_so_empties_are_values():
    assert apply("coalesce(tags, category)", {"tags": [], "category": "x"}) == []
    assert apply("coalesce(name, category)", {"name": "", "category": "x"}) == ""


@pytest.mark.parametrize(
    "bad",
    [
        "a|concat(b)",  # a head form, never a step
        "concat()",
        "concat(a, )",
        "concat(a, b|nosuch)",  # every arm's transforms are validated
        "concat(a, b) junk",
        "concat(a, each(str))",  # an arm is a spec: each needs a source
    ],
)
def test_concat_malformed_refused_at_load(bad):
    with pytest.raises(TransformError):
        validate_spec(bad)


def test_source_paths_cover_every_arm():
    assert source_paths("concat(a.b|lower, coalesce(c, d), const(x), @run.id)") == ["a.b", "c", "d"]


def test_profile_drop_denylist_sees_a_concat_arm(tmp_path):
    from test_profile import _profile_with_map

    path = _profile_with_map(tmp_path, 'id = "concat(a|lower, secret|first)"\n', '"secret"')
    with pytest.raises(HarnessError) as e:
        load_profile(path)
    assert e.value.code == EXIT_USAGE and "drop" in e.value.msg
