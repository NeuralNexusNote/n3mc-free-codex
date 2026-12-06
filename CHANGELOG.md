# Changelog

User-visible changes to N3MemoryCore Free for Codex.

## [Unreleased]

- The English and Japanese READMEs now put Requirements and About this project before How It Works. They describe generation effort, give a setup time reference, and compare automatic conversation memory with Markdown notes such as Obsidian.
- The English and Japanese instructions put any required restart and hook trust at the end of the setup reply and explain how stored records and their versions are handled.
- Short ordinary words in credential fields are treated as descriptions, including when quoted. The hooks still exclude detected credentials and honor save refusals.
- Standalone search no longer loads a cross-encoder or uses its separate no-evidence decision. The initial model download is for embeddings.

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

## [1.9.0] - 2026-11-18

- Codex `UserPromptSubmit` and `Stop` hooks capture prompts and final replies with the same turn ID.
- Hybrid vector and FTS retrieval, session-aware ranking and local SQLite storage.
- Index metadata, repair and resumable re-embedding support.
- Safer hook save failure reporting, index repair and provenance consistency.
- Documentation for WAL-safe backup and `N3MC_HOME` configuration.

For historical changes to earlier versions, see the repository's Git history.
