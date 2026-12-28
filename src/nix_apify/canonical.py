"""canonical-json-v1: the one byte encoding of a pipeline's derived input, merged records and rejects.

It is what JavaScript's `JSON.stringify` writes for the same value once every object's keys are sorted, so
an external interpreter (a JS port) reproduces the files byte for byte:

- object keys sorted by UTF-16 code units (JavaScript's default `sort()`), no whitespace (`,` and `:`);
- strings as `JSON.stringify` writes them: `"` and `\\` escaped, `\\b \\f \\n \\r \\t`, every other
  control character below U+0020 as `\\u00xx` (lower-case hex), everything else verbatim (UTF-8);
- numbers as ECMAScript `Number::toString` (shortest round-trip digits; `5.0` -> `5`, `0.00001` ->
  `0.00001`, `1.5e-7`, `1e+21`); an integer outside +-(2**53 - 1), NaN or an infinity cannot be encoded;
- `true`, `false`, `null`.
A value that cannot be encoded raises CanonicalError (the caller rejects the row as `encode`).

This is RFC 8785, the JSON Canonicalization Scheme (JCS): its §3.2.2 (ECMAScript serialization) and
§3.2.3 (sort by UTF-16 code units). tests/test_canonical_rfc8785.py holds every Appendix B number vector.
Stricter than JCS in one way: an integer outside +-(2**53 - 1) is refused, not rounded to a double.
Rejected: the `rfc8785` package (Trail of Bits, in nixpkgs). It would add a second runtime dependency to
the CLI closure (jsonschema only, stdlib-first), and the parity fixtures under golden/enrich/ pin these
bytes, so a library swap gains no behaviour. Revisit it if the encoder ever needs a fix.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

SAFE_INT = 2**53 - 1
_ESCAPES = {'"': '\\"', "\\": "\\\\", "\b": "\\b", "\f": "\\f", "\n": "\\n", "\r": "\\r", "\t": "\\t"}


class CanonicalError(ValueError):
    """The value has no canonical-json-v1 form."""


def _utf16_key(key: str) -> bytes:
    return key.encode("utf-16-be", "surrogatepass")


def _string(value: str) -> str:
    out = []
    for ch in value:
        if ch in _ESCAPES:
            out.append(_ESCAPES[ch])
        elif ord(ch) < 0x20:
            out.append(f"\\u{ord(ch):04x}")
        elif 0xD800 <= ord(ch) <= 0xDFFF:
            raise CanonicalError("lone surrogate")
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def _number(value: int | float) -> str:
    if isinstance(value, int):
        if abs(value) > SAFE_INT:
            raise CanonicalError("integer outside the safe range")
        return str(value)
    if value != value or value in (float("inf"), float("-inf")):
        raise CanonicalError("not a finite number")
    if value == 0:
        return "0"
    sign = "-" if value < 0 else ""
    # repr gives the shortest round-trip digits, as ECMAScript does; only the layout differs
    _, tup, exponent = Decimal(repr(abs(value))).as_tuple()
    digits = "".join(map(str, tup)).lstrip("0")
    stripped = digits.rstrip("0")
    exponent += len(digits) - len(stripped)
    digits = stripped
    k = len(digits)
    n = k + int(exponent)  # value = 0.digits x 10**n
    if k <= n <= 21:
        body = digits + "0" * (n - k)
    elif 0 < n <= 21:
        body = digits[:n] + "." + digits[n:]
    elif -6 < n <= 0:
        body = "0." + "0" * (-n) + digits
    else:
        e = n - 1
        body = digits[0] + ("." + digits[1:] if k > 1 else "") + "e" + ("+" if e >= 0 else "-") + str(abs(e))
    return sign + body


def dumps(value: Any) -> str:
    """canonical-json-v1 text of `value` (no trailing newline)."""
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, int | float):
        return _number(value)
    if isinstance(value, str):
        return _string(value)
    if isinstance(value, list | tuple):
        return "[" + ",".join(dumps(v) for v in value) + "]"
    if isinstance(value, dict):
        if not all(isinstance(k, str) for k in value):
            raise CanonicalError("object key is not a string")
        keys = sorted(value, key=_utf16_key)
        return "{" + ",".join(_string(k) + ":" + dumps(value[k]) for k in keys) + "}"
    raise CanonicalError(f"cannot encode {type(value).__name__}")
