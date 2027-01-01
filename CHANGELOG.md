# Changelog

## 0.2.0

### Changed

- **Breaking for agents that relied on a free prune number.** The in-band
  `vl_prune` tool now never goes below a cap set by whoever starts the server.
  Its `keep` argument is optional: with none it cleans to the cap, and a number
  below the cap is refused with a message naming the cap, removing nothing.
  Start the server with `verification-ledger serve DB --keep N`; the default
  cap is 1000 non-durable records. An agent that used to call `vl_prune(keep=0)`
  now gets an error.
- `Ledger(path, cap=1000)` takes the cap; `Ledger.prune(keep=)` is still free
  and now defaults to the cap. The Python library trusts its caller.
- The rulebook (`SPEC.md`, now version 1.1 draft) matches the code: the MCP
  tools are the agent-facing channel and the library trusts its caller; the
  activation gate refuses a non-operator record on both channels; operator
  trust is minted out-of-band by promotion or by a direct out-of-band write;
  `ingested` is gated exactly like `agent`. A clamp must still be observable; the
  table says this program returns and logs it.
- Known limit: only durable records are safe from pruning. Enough new agent
  notes followed by a prune remove an older promoted record that is not durable.
- `SPEC.md` has a table of tested rules, and `tests/test_spec_matches_code.py`
  fails if the table and the code disagree.
- The TLA+ notes list only simplifications of the model; the model is unchanged.

## 0.1.1

### Fixed

- The wheel now includes `verification_ledger/integrity.py`, which was missing from the 0.1.0 wheel.

## 0.1.0

### Added

- Initial release.
