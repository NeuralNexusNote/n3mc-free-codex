# Changelog

All notable changes to N3MemoryCore Free are documented here.
This project follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)
and adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.10.1] - Unreleased

### Added
- **Optional connection to another N3MC server on the same PC**: with
  `connect_server_port` and `connect_server_root` in `config.json`, searches
  and saves go to another N3MC Free or Pro server (for example the edition
  for another AI agent) after its data folder is checked. Nothing is written
  to this folder's DB, there is no fallback to it, and the other server is
  never started or stopped. Off by default.

### Removed
- **The CPU cross-encoder rerank (specification §5, step 5b) and the judgement that gives no Top matches for a
  fact question that no stored record answers (step 6b) are removed.** The rerank model
  (`hotchpotch/japanese-reranker-xsmall-v2`, about 150 MB) is a Japanese-specialised model and was downloaded on
  the first start. Nothing is downloaded for them any more, and the server no longer loads a rerank model. The
  settings `rerank_enabled`, `rerank_model`, `rerank_alpha`, `rerank_candidates`, `rerank_query_chars`,
  `evidence_gate_enabled`, `evidence_min_rerank` and `evidence_min_rerank_latin` are gone, and `/search` no longer
  The ordering of the Top matches is as in 1.9.3; the other 1.9.4 changes (the weak-related bonus, no chunk twice,
  and the fixes) stay.

### Fixed
- Align the Python package and its version metadata with the Free Codex v1.10.1 specification.
- Report an exclusion-marker I/O failure without including the hook event in the notice or audit log.

### Docs
- README (EN / JP): the requirements now list the Codex plan and the generation effort of Method A — about
  9,000 lines of Python with the tests, which takes time and consumes a lot of usage (tokens). No change to the code.
- README (EN / JP): the setup time is now "about 30 minutes to 1 hour", and the Requirements and "About this project" sections come right after the disclaimer, before "How It Works".
- README (EN / JP): the top now gives what a reader needs before deciding — who it is for, what you get, what you do,
  what it costs, where the memory lives, when it is not a fit, and the license — followed by the shortest way to
  start. A table for choosing among the N3MemoryCore products is added. The comparison with Lite names generation
  from the specification as the primary setup, and "What is saved" names the turns that are not saved (a save
  cap. No change to the code or the specification.

## [1.10.0] - 2026-12-02

- The code is rebuilt from the instruction documents (now `N3MemoryCore_v1.10.0_Free_EN.md` and `N3MemoryCore_v1.10.0_Free_JP.md`).
- Standalone search ranks results using multilingual embeddings and full-text search. The injected context shows each matching chunk once by default (`pair_dedupe_enabled`).
- A corrupt database is set aside as a backup; a set-aside that stopped half-way is finished before the database is opened.
- `--reembed` refuses a resume point whose row no longer exists. `--since` and `--until` reject an empty value and an out-of-range time-zone offset.
- The prompt hook keeps saving the prompt when recall rendering fails.
- A working directory containing a NUL character is ignored when naming the project.
- README and README_JP follow the layout of N3MC Free.

## [1.9.2] - 2026-11-28

- Retain usable search hits and supplementary evidence when part of a response is malformed. Refine the ranking of weak matches with evidence from separate conversation turns.
- Handle malformed UTF-8 input, explicit empty agent labels, large conversation recall, and invalid re-embedding checkpoints cleanly.
- Recover from model-name lookup failures using a complete local model cache and scope model-load retry delays to the failing model.
- Clarify hook installation, trust, and troubleshooting when the Codex desktop hook list is empty. Document the isolated acceptance and cross-session checks.

## [1.9.1] - 2026-11-25

- Dedicated Python package, commands, data root, and port for side-by-side use with the original Free edition.
- Codex prompt and Stop hooks with host IDs, local audit records, suppression of opted-out or detected-secret turns, and manual hook trust.
- Optional connected mode searches a verified Free or Pro memory server and saves eligible Codex prompts and replies to that server. Audit logging remains local. Connected saves have no local database fallback.
- The instruction documents are v1.9.1 (`N3MemoryCore_v1.9.1_Free_EN.md`, `N3MemoryCore_v1.9.1_Free_JP.md`).

## [1.9.0]

- Codex `UserPromptSubmit` and `Stop` hooks capture prompts and final replies with the same turn ID.
- Hybrid vector and FTS retrieval, session-aware ranking and local SQLite storage.
- Index metadata, repair and resumable re-embedding support.
- Safer hook save failure reporting, index repair and provenance consistency.
- Documentation for WAL-safe backup and `N3MC_HOME` configuration.

For historical changes to earlier versions, see the repository's Git history.
