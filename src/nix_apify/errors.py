"""One error type and the fixed exit-code table."""

EXIT_OK = 0
EXIT_FAILURE = 1  # generic failure
EXIT_USAGE = 2  # usage / config error
EXIT_COST = 3  # cost refusal (per-run, weekly or monthly cap)
EXIT_PRICING = 4  # unsupported pricing (not PPE, user-billed platform usage, compute not on your own)
EXIT_DRIFT = 5  # live Actor differs from its lock
EXIT_UPSTREAM = 6  # upstream run did not end SUCCEEDED
EXIT_FILTER = 7  # record filter failed closed

# The ONE exit-code table: `cli spec --format md` renders it into docs/cli.md (and a consumer's).
EXIT_CODES: dict[int, str] = {
    EXIT_OK: "ok",
    EXIT_FAILURE: "failure (also: a generated file differs, `--check`)",
    EXIT_USAGE: "usage, config, or an invalid document (bad flag, harness, profile, lock, contract; env var unset)",
    EXIT_COST: "cost refusal: over the per-run, the weekly or the monthly cap, a cap below the Actor's minimum, "
    "or no limit to project from",
    EXIT_PRICING: "unsupported pricing (not pay-per-event, or platform usage billed to the user; "
    "compute mode on an Actor the token's user does not own; pay-per-event mode on one it owns; "
    "a token that cannot read /users/me for the owner check)",
    EXIT_DRIFT: "drift: the live Actor (or the profile) differs from its lock",
    EXIT_UPSTREAM: "the upstream run did not end SUCCEEDED",
    EXIT_FILTER: "the record filter failed closed (nothing published; plan, run and refresh check it first, before anything is paid)",
}


class HarnessError(Exception):
    """A refusal that maps to a process exit code. `msg` never carries a secret or a path."""

    def __init__(self, code: int, msg: str, *, unprocessed: bool = False, status: int | None = None) -> None:
        super().__init__(msg)
        self.code = code
        self.msg = msg
        self.unprocessed = unprocessed  # a failed API call the server provably did not act on
        self.status = status  # the HTTP status of a failed API call, when there was one
