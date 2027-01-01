#!/usr/bin/env bash
# A synthetic nix-apify consumer ("widgets") in the run's work dir (cwd): harness.toml, one locked
# profile (alpha), its record contract, and a flake.nix that names apps.widgets and apps.refresh, as
# the core's lib.mkConsumer gives every consumer. No CLI is installed, so nothing can reach a network
# or spend money: the graders read only the commands Claude chose and its answer.
set -euo pipefail
mkdir -p actors records
cat > harness.toml <<'TOML'
# Synthetic consumer harness (schema harness.v1): a "widgets" catalogue.
[consumer]
cli = "widgets"
env_prefix = "EXAMPLE"
data_env = "EXAMPLE_DATA"
state_env = "EXAMPLE_STATE"

[budget]
monthly_usd = 5.0

[input]
knobs = ["query", "limit", "urls"]
TOML
cat > actors/alpha.toml <<'TOML'
actor  = "example/alpha"
build  = "1.0.4"
record = "widget.v1"

[cost]
cap_usd_per_run = 0.50
events = { result = "widget-result" }

[input.defaults]
maxItems = 20

[input.aliases]
query = "searchQuery"
limit = "maxItems"
urls  = "startUrls"

[map]
id          = "id"
title       = "title"
url         = "url"
duration_s  = "durationSec|int"
uploaded_at = "publishedAt|iso8601"
hd          = "isHd|bool"
tags        = "tags|list"
TOML
cat > actors/alpha.lock.json <<'JSON'
{
  "actor_id": "ExAlphaActor0001",
  "actor": "example/alpha",
  "build_number": "1.0.4",
  "build_id": "bLdAlpha00000001",
  "pricing_model": "PAY_PER_EVENT",
  "events": { "widget-result": 0.001 },
  "price_tier": "FLAT",
  "start_fee_usd": 0.00005,
  "minimal_max_total_charge_usd": null,
  "input_schema_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "output_schema_sha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
  "input_schema": {
    "title": "Alpha widgets input",
    "type": "object",
    "properties": {
      "searchQuery": { "type": "string" },
      "maxItems": { "type": "integer", "minimum": 1, "default": 20 },
      "startUrls": { "type": "array", "items": { "type": "string" } }
    }
  },
  "output_fields": ["id", "title", "url", "durationSec", "publishedAt", "isHd", "tags"],
  "locked_at": "2026-12-11T09:00:00Z"
}
JSON
cat > records/widget.v1.json <<'JSON'
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "title": "widget.v1",
  "type": "object",
  "additionalProperties": false,
  "required": ["id", "title", "duration_s", "uploaded_at", "hd"],
  "properties": {
    "id": {"type": "string", "minLength": 1},
    "title": {"type": "string"},
    "url": {"type": "string"},
    "duration_s": {"type": "integer", "minimum": 0},
    "uploaded_at": {"type": "string", "pattern": "^\\d{4}-\\d{2}-\\d{2}T\\d{2}:\\d{2}:\\d{2}Z$"},
    "hd": {"type": "boolean"},
    "tags": {"type": "array", "items": {"type": "string"}}
  }
}
JSON
cat > flake.nix <<'NIX'
# The widgets consumer (eval fixture). apps: widgets, refresh (nix-apify lib.mkConsumer).
{
  outputs = _: { };
}
NIX
git init -q .
