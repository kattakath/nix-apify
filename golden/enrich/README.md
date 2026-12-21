# golden/enrich: parity fixtures for the `[enrich]` merge

Language-neutral cases for an external interpreter (a port in another language) of nix-apify's
`[enrich]` stage. The ONE statement of the rules is the docstring of `src/nix_apify/enrich.py` (merge)
and `src/nix_apify/canonical.py` (byte encoding); `profiles export` carries each pipeline's
parameters under `pipelines.<name>` (`schemas/profiles.v1.json`). nix-apify's own tests read these
files (`tests/test_enrich_core.py`), so they cannot drift from the code.

## Layout (one directory per case)

| File | What |
|---|---|
| `case.json` | `pipeline`: the exported pipeline, as `profiles export` writes it under `pipelines.<name>`; `enrich_input`: the enrich profile's exported `input` (`defaults`, `aliases`) (its `source_limit_default` is N: no case passes a `limit` knob; its `gate` is the hold to mirror); `filter_stub`: the stand-in for the consumer's filter hook, or null (below); `contract`: the record contract |
| `source.jsonl` | the source run's records after the source side (map, drop, the filter hook; NOT the hold), in file order |
| `enrich.jsonl` | the enrich run's records after the enrich side (map, drop; neither the hook nor the hold), empty when there was no enrich run |
| `expected/enrich_run_input.json` | the derived enrich run input, canonical-json-v1, or `null` when no url was derived |
| `expected/merged.jsonl` | the merged records, one canonical-json-v1 object per line |
| `expected/rejects.jsonl` | the rejected records, one canonical-json-v1 object per line |

A port passes when, for every case, its three outputs equal the expected files byte for byte.

**`filter_stub`.** The real filter hook is consumer code and is not exported. The cases stand it in with
`{"rule": R, "deny_terms": [...]}`: a line is rejected (reason `filter`, rules `[R]`) when any string in
it, at any depth, contains a deny term. A port wires its own hook in the same place.

## Traps a port must handle (each has a case)

- **Key order** is by UTF-16 code units (`"10"` before `"2"`; U+1F600 before U+FF5A). A JavaScript object
  puts integer-like keys first in numeric order, so `JSON.stringify` on a sorted object is NOT enough:
  serialise objects yourself with sorted keys (`encoding`).
- **Numbers** are written as ECMAScript `Number::toString` does (`5.0` is `5`, `1e21` is `1e+21`), which is
  what `JSON.stringify` writes for a number (`basic`, `encoding`).
- **An integer past 2**53 - 1** is rejected as `encode`. A JavaScript `JSON.parse` silently rounds it, so
  a port needs a lossless parser to see it (`encoding`).
- **Join values** compare by their canonical-json-v1 bytes: `1` and `"1"` do not join, `true` and `1` do
  not join, `2.0` and `2` DO join (both are written `2`); a boolean joins but `id` is only written to a
  reject when it is a string or a number (`join_edges`).
- **A merged record that fails the contract** is rejected with `side: "merged"` and the SOURCE record's
  index (`join_edges`).
- **An input record that already carries the label field** has it replaced by the computed label
  (`join_edges`).
- **Rejects order**: source join rejects, then enrich join rejects (each in file order), then the
  records rejected at output, in output order (`join_edges`).
- **Gate order** is the exported `gate.order`, on EVERY output line (merged, missing and extra): the
  hook, then the hold, then the contract. A reject keeps its line's side (`gate_*`). A thin line that
  also trips the hook is a `filter` reject (`gate_order`); a source row thin until the enrich side fills
  it ships (`gate_thin_source`); a hard-tier term carried only by the enrich side rejects the merged line
  (`gate_enrich_term`).
- **`schema:<ptr>`** is the JSON Pointer of the smallest instance location among ALL the contract's
  errors: segment by segment, a prefix first, an array index before a key, indices by number, keys by
  Unicode code point (`gate_order`, `join_edges`). Collect every error, not only the first.
- **Two key orderings, on purpose.** An output line's object keys sort by **UTF-16 code unit**
  (canonical-json-v1); the `schema:<ptr>` location compares keys by **Unicode code point**. They differ only
  between a key outside the BMP and one in U+E000-U+FFFF: U+1F600 (UTF-16 `D83D DE00`) sorts BEFORE U+FF5A
  in an output line and AFTER it in a pointer comparison (`key_order`). A JavaScript `.sort()` on strings is
  code-unit order, so the pointer comparison needs `codePointAt`; Python `str` comparison is code-point
  order, so the encoder needs UTF-16 keys.
