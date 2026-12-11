"""One error type and the fixed exit-code table."""

EXIT_OK = 0
EXIT_FAILURE = 1  # generic failure
EXIT_USAGE = 2  # usage / config error
EXIT_COST = 3  # cost refusal (per-run or monthly cap)
EXIT_PRICING = 4  # unsupported pricing model (not pay-per-event)
EXIT_DRIFT = 5  # live Actor differs from its lock
EXIT_UPSTREAM = 6  # upstream run did not end SUCCEEDED
EXIT_FILTER = 7  # record filter failed closed


class HarnessError(Exception):
    """A refusal that maps to a process exit code. `msg` never carries a secret or a path."""

    def __init__(self, code: int, msg: str, *, unprocessed: bool = False) -> None:
        super().__init__(msg)
        self.code = code
        self.msg = msg
        self.unprocessed = unprocessed  # a failed API call the server provably did not act on
