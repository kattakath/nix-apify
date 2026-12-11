# My Actor

<!-- This README is the Actor's page on Apify. `my-actor actor publish-check` requires each `##` section
below exactly once; fill them before a Store listing. Developer notes live in CLAUDE.md. -->

## What it does

One or two sentences: what the Actor collects, from what kind of page, and who it is for.

## Input

The fields of `.actor/input_schema.json`, with an example input.

## Output

One row per record (`records/item.v1.json`; the dataset schema is generated from it). An example row:

```json
{"level": "h1", "text": "Widget catalogue"}
```

## Pricing

Pay per event (`.actor/pay_per_event.json`): the price of each event, or "free" while pricing is off.

## Limits

Page and rate limits, what the Actor does not handle, and how it behaves on errors.

## Legal

What the Actor may be used for, and that the user is responsible for complying with the target sites' terms
and the law where they operate.
