# Changelog

All notable changes to N3MemoryCore Free are documented here.
This project follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)
and adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.11.3] - 2026-12-17

### Fixed
- **A later counter-question no longer hides a stored answer.** When the same question was asked again and only got a counter-question ("Which one do you mean?"), the search now keeps the earlier exchange that holds the answer as the row of that question, so its Q-A exchange with the answer is injected again. A question identical to the search whose exchanges have no answer is no longer offered as a basis for an answer (it can still be a weak match). Stored records do not change.
- **Requests that Codex's app writes itself are not saved.** Next-message suggestion requests (text starting with `This is an app-generated request`) and Codex's own memory consolidation (run in `memories` / `memories_v2` under the Codex home), and their replies, are no longer saved as the user's turns. Records saved earlier are kept.

### Docs
- README (EN / JP): the request to send for setup is now a full paragraph instead of one line. It asks Codex to carry on without stopping from the prerequisite checks, the code generation and the installation through the hook registration and the tests that can run before the hooks are trusted, to end its final answer with the restart request and the hooks to trust, and, after you send "I restarted", to run §6 and §7 itself and report the Evidence Report. No change to the code.
- README (EN / JP): the note after the request no longer says that Codex always asks once to confirm the folder; it says what to answer if it does.
- Specification (EN / JP): the setup request in the Setup section and the Phase 1 request of "Appendix: Recommended Development Workflow" are now the same full paragraph as in the README.
- README (EN / JP): the setup steps of Method A now end with the restart, and say to send "I restarted" in the same session afterwards, as in the quick start.

## [1.11.2] - 2026-12-16

### Changed
- **Specification only**: a new generation is made from the specification
  alone, without fetching or consulting any existing implementation; code you
  have already generated is updated from your existing code. The code is the same as 1.11.1.

## [1.11.1] - 2026-12-16

### Changed
- **Specification only**: the optional quality-review prompt ② (reduce answers
  that cite records which are only related to an unstored fact) is removed from
  the specification, EN and JP. The code is the same as 1.11.0.

## [1.11.0] - 2026-12-15

### Changed
- **The AGENTS.md block says that only the last message is saved** (`<!--
  n3mc-free-codex-behavior v3 -->`): of each Codex turn only the last message
  is saved, not the tool calls or their output.
- **`python3 -m` on a PC without `python`**: the AGENTS.md block tells Codex
  to run the memory commands as `python3 -m` there (common on Linux).
- **Only you can read `audit.log` (Linux)**: the log, which holds the raw text
  of every message, is created with mode 0600 and its folders are kept at
  0700; a log and folders an earlier version made are tightened on the next
  write.
- **Chunks of English text start at a word**: the 40-character overlap between
  chunks no longer begins in the middle of a word, so no word fragment goes
  into the keyword index.

## [1.10.1] - 2026-12-10

### Added
- **Optional connection to another N3MC server on the same PC**: with
  `connect_server_port` and `connect_server_root` in `config.json`, searches
  and saves go to another N3MC Free or Pro server (for example the edition
  for another AI agent) after its data folder is checked. Nothing is written
  to this folder's DB, there is no fallback to it, and the other server is
  never started or stopped. Off by default.

### Removed
- Standalone search ranks results without a cross-encoder or direct-question answer checks.

### Fixed
- Align the Python package and its version metadata with the Free Codex v1.10.1 specification.
- Detect save refusals and credentials using the Free exclusion rules. Report marker I/O failures without storing the event body.
- Preserve pre-open WAL and SHM bytes when quarantining a corrupt database.
- Render one four-column TSV row per record in `--list` and `--recall-thread`.

### Docs
- README (EN / JP): the requirements now list the Codex plan and the generation effort of Method A — about
  9,000 lines of Python with the tests, which takes time and consumes a lot of usage (tokens). No change to the code.
- README (EN / JP): the setup time is now "about 30 minutes to 1 hour", and the Requirements and "About this project" sections come right after the disclaimer, before "How It Works".
- README (EN / JP): the top now gives what a reader needs before deciding — who it is for, what you get, what you do,
  what it costs, where the memory lives, when it is not a fit, and the license — followed by the shortest way to
  start. A table for choosing among the N3MemoryCore products is added. The comparison with Lite names generation
  from the specification as the primary setup, and "What is saved" names the save-refusal and credential exclusions.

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
- Documentation for WAL-safe backup and `N3MC_FREE_CODEX_HOME` configuration.

For historical changes to earlier versions, see the repository's Git history.
