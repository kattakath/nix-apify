# nix-apify

Run pay-per-event [Apify](https://apify.com) Actors from TOML profiles, under hard dollar caps.
A stdlib-first Python CLI, packaged as a Nix flake.

- Every paid run pins an Actor build and sends `maxTotalChargeUsd`.
- A per-run cap and a monthly cap are checked **before** any spend; over cap → refusal (exit 3).
- No data lives in this repo: raw rows, records and the spend ledger live under env-named roots.

## Install

```sh
nix run github:kattakath/nix-apify -- --version
```

## Usage

Status: skeleton. The harness loader works; the commands below arrive in later tasks.

| Command | What it does |
|---|---|
| `nix-apify --version` | print the version |

Exit codes: 0 ok · 1 failure · 2 usage/config · 3 cost refusal · 4 unsupported pricing ·
5 drift · 6 upstream run not `SUCCEEDED` · 7 filter failed closed.
