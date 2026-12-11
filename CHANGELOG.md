# Changelog

All notable changes to nix-apify are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Added

- `profiles export [--out PATH] [--allow-dirty]`: every profile and its lock as one `profiles.v1` JSON
  document (`schemas/profiles.v1.json`) for an external consumer's interpreter. It carries the consumer's git
  HEAD, the one record contract, and per profile the actor, build, record, cost (cap from the profile;
  price tier, start fee and event prices from the lock), input defaults and aliases, the map lines
  verbatim, and `drop`. Validated against the schema before it is written; deterministic; atomic.

### Notes

- `transforms.py`'s map grammar is a `profiles.v1` compatibility surface: any grammar change is a
  compatibility event for external interpreters.
