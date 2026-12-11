"""Stub record filter for tests: blocks one title with rule H-TEST."""

from nix_apify.filter import FilterDecision


def decide(row):
    if row.get("title") == "blocked widget":
        return FilterDecision(keep=False, rules=["H-TEST"])
    return FilterDecision(keep=True, rules=[])


def decide_tuple(row):
    return (row.get("title") != "blocked widget", ["H-TEST"] if row.get("title") == "blocked widget" else [])


def explode(row):
    raise RuntimeError("boom")


SEEN: list = []  # ids of the rows `spy` was called with (tests clear it)


def spy(row):
    SEEN.append(row.get("id"))
    return decide(row)
