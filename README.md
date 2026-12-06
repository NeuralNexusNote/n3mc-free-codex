# N3MemoryCore Free for Codex (n3mc-free-codex) v1.10.0

**Give Codex a memory that does not fade — free, on your own PC.**

In a new chat or another project, you explain an earlier decision and its reasons all over again.
N3MemoryCore saves your messages and Codex's replies in a file on your own PC, and brings
the related ones back the next time you talk about the same thing. You do not
have to say "remember this", and Codex does not have to call a search tool:
the two hooks you trusted do both on every turn.
Of the AI's memory, N3MC covers the **conversation history** layer (what was said, when, and in which conversation). It does not cover the rules that are always loaded, such as `AGENTS.md`, or connections to external tools.

1. In File Explorer, create an empty folder
2. Put the specification `N3MemoryCore_v1.10.0_Free_EN.md` into it (put nothing else in it)
3. In Codex, open that folder as a local workspace
4. Send: "Implement the specification `N3MemoryCore_v1.10.0_Free_EN.md`, complete setup, and run the verification tests."
5. Review and trust the two hooks Codex registered, in **Settings → Hooks** (CLI: `/hooks`)

If Codex asks you to restart, follow its steps. When you have trusted the hooks, go back to the setup chat and send "I trusted both hooks." Codex runs the tests, including saving in a new chat and recall from another chat, and reports the results in the **Evidence Report**.

Memory works from the next chat. The first run
downloads the search model (about 1.1 GB) once. Details: [Setup](#setup).
To install from the repository's code instead (bonus), see [Method B: Install the reference build (bonus)](#method-b-install-the-reference-build-bonus).

**If this is your first time:** when setup is done, start a new chat in the same project and say "We chose blue for the prototype cover." Open one more new chat and ask "Which color did we choose for the prototype cover?", then check the answer and the recalled record. The generated code and `tests/` are also used when you upgrade to Pro later.

> **⚠️ Disclaimer**
>
> - **No support, no claims**: This project is provided as-is with no support. Questions, bug reports, and feature requests are not guaranteed a response. Use entirely at your own discretion.
> - **Use at your own risk**: This system runs on AI-generated code. The author is not responsible for any data changes or issues caused by its use.
> - **Backup first**: Always back up your current environment before running this on important projects.

> **⚠️ How long memories are kept, and data size**
>
> - **Memories are not deleted.** Free has no feature that deletes old records.
> - **More data makes it slower.** The more records there are, the longer a search takes.

> A NeuralNexusNote™ product
>
> 🇯🇵 **[Click here for the Japanese Documentation (日本語版)](./README_JP.md)**
> 🛡️ **[Development Philosophy & AI-Native Policy](./PHILOSOPHY.md)**

## Requirements

- **Codex** (required; a local Codex that supports command hooks)
- **Python 3.10+**
- **OS**: Windows 11 and Ubuntu. macOS is not supported.
- **Generation effort (Method A)** — Codex generates and tests the Python code on your PC. The reference source has about 7,400 lines of Python, including tests. The generated line count varies. Generation and testing take time and consume tokens. Check your remaining Codex usage before starting. If you reach the usage limit, resume in the same chat after it resets.

> To check if Python is installed, run `python --version` in your terminal.
> If missing, Codex will guide you during setup.

## About this project

🛡️ AI-Native Development Policy
This project prioritizes Instructions over Static Code. Please read our [Development Philosophy](./PHILOSOPHY.md) to understand why you should let AI generate your execution environment.

> I know Java and C#, but Python is completely new to me.
> The code Claude Code generated — I built it without fully understanding it.
>
> But I tested it, refined the specification, rebuilt it,
> and shipped both Japanese and English versions — Free and Pro.
>
> Because if I could do it, so can you.
>
> The first draft of the specification was written by Copilot.
> Claude Code turned it into working code. Gemini reviewed it.
> Iterated across three AIs — that process is N3MemoryCore.

**Two ways to install**: give the specification to Codex and let it build, set up and verify the system (primary), or install the repository's reference build and run `n3mc-free-codex --init` (bonus). Either way, no manual hook editing; you review and trust the registered hooks. (See [Setup](#setup) below.)

## How It Works

```
User's message
    │
    ▼
┌──────────────┐     ┌──────────────┐     ┌──────────────┐
│ 1. Semantic   │────▶│  2. Auto-save │────▶│ 3. Context    │
│    search     │     │  Save this    │     │    injection   │
│  Find related │     │  message      │     │  Feed to       │
│  memories     │     │  to DB        │     │  Codex         │
└──────────────┘     └──────────────┘     └──────────────┘
                                                 │
                                                 ▼
                                          Codex responds
                                          with full context
                                                 │
                                                 ▼
                                          Stop hook saves
                                          the reply to DB
```

Powered by Codex's hook system. Everything happens automatically — no user action required.

- **What is saved** — the messages you send and the replies of Codex, as written; a long text is saved in parts. A fenced code block is saved as `[code omitted]`: N3MC remembers what was said and decided, and the code is in your project's files. A turn you asked not to save, and input judged to contain a secret (a key, a token, …), are not saved.
- **What is recalled** — with every message, the hook searches the memory and adds the related records to Codex's context, before Codex reads your message.

### Three scenes

> **Monday** — You and Codex decide to use PostgreSQL for the website, and say why.
>
> **Wednesday** — In a new session you ask which database you chose. Monday's decision and its reason arrive in Codex's context together with your question. You do not explain it again.
>
> **Friday** — You are working in another folder. When the subject comes up, Monday's decision is recalled there too: Free keeps one memory for all your project folders.

### What Codex receives

This is an example of the block the hook adds. Here, records that Claude Code saved on a connected server are recalled: the name of the agent that wrote a record (`claude-code`) is kept as it is. The reply label is part of the storage format, so Codex's replies carry `[claude]` too.

```text
# Recalled Memory Context
Search query: Which database did we decide to use for the website, and why?

## Top matches (use these to answer the question)

_If several versions of the same content appear, the one with the newest `saved` time is the current one._

## [1] score=0.5283 saved=2026-11-22 15:58 (UTC+0900) claude-code
[user] Let's use PostgreSQL for the website's database. Several people will edit at the same time, and SQLite locks the whole file on every write.

## Possibly related (weak matches — may be unrelated)

## [2] score=0.3339 saved=2026-11-22 15:58 (UTC+0900) claude-code
[claude] Agreed, PostgreSQL it is. The reason, for the record: several editors at the same time, and SQLite allows one writer at a time. Next step: write the schema for the articles table.

## Previous matching Q-A exchanges (supplementary context)

### turn_id: 9df50a6f-8a92-4401-b096-9e3daec22566 saved=2026-11-22 15:58 (UTC+0900)
[user] Let's use PostgreSQL for the website's database. Several people will edit at the same time, and SQLite locks the whole file on every write.
[claude] Agreed, PostgreSQL it is. The reason, for the record: several editors at the same time, and SQLite allows one writer at a time. Next step: write the schema for the articles table.
```

`Top matches` are the records that passed the relevance floors. `Possibly related` are the closest of the records that did not. The last part shows the whole exchange a top match belongs to.

### Relationship with instructions such as AGENTS.md

Codex has instruction files such as `AGENTS.md`. N3MemoryCore **complements them rather than competing with them**.

| | Instructions such as `AGENTS.md` | N3MemoryCore RAG |
|---|---|---|
| **Strengths** | Reliable, loaded every time, great for fixed facts | Conversation context, detailed history |
| **Weaknesses** | Cannot capture conversation flow or context | Depends on search quality; not guaranteed to surface |
| **Best for** | Working rules, folder paths, stable settings | Conversation threads, past decisions, reasoning |

**Recommended usage:**
- **Fixed information needed every time** (working rules, folder paths) → write it in an instruction file
- **Conversation context and history** (discussion threads, past decisions) → N3MemoryCore accumulates automatically

### Compared with note-based memory (Obsidian and similar)

Another way to give Codex a memory is to let it read and write Markdown notes, such as an Obsidian vault. There are many variants; this compares the common form.

| | Notes (Obsidian and similar) | N3MemoryCore |
|---|---|---|
| **Saving** | The AI or you write the notes; things get left out | Hooks automatically record eligible messages and replies |
| **Recall** | Only when the AI decides to read the notes | Searched and injected automatically on every message |
| **Search** | Mostly word matching (some plugins add semantic search) | Semantic similarity plus word matching; supports Japanese and English |
| **What is kept** | Curated summaries that people can read and edit | The original messages and replies, viewed through commands |
| **Context use** | Low, if short notes are read only when needed | Higher, as matches are injected every turn |
| **Beyond conversations** | Documents and procedures can be kept too | Conversations only |

**Recommended usage:** curated knowledge and documents people read → notes; the history of your conversations → N3MemoryCore. The two work together.

## Free or Lite? Which one to use

There are two free N3MemoryCore builds, Free and MCP Lite. This README is for **Free for Codex** (this repository).

| | **N3MC Free for Codex** (this repository) | **[N3MC MCP Lite](https://github.com/NeuralNexusNote/n3mcmcp-lite)** |
|---|---|---|
| Works with | Codex only | Claude Code (hooks), and the Claude desktop app and other MCP clients (MCP) |
| What gets saved | Messages and replies, automatically (hooks), except a turn you asked not to save and secrets | In Claude Code, every message and reply (hooks); in other applications, what the AI decides to save (`save_memory`) |
| How long it is kept | No expiry | 7 days, then deleted automatically |
| What you need | Python 3.10+ | Python 3.10+ and Docker (Redis Stack) |
| Setup | Codex generates and configures it from the Codex specification | Use the Lite specification and configuration for your application |
| Good for | Long-term memory for Codex | Users who can run Docker; short-lived working memory for a project, used from MCP clients |

- **Choose Free for Codex** if you use Codex and want to keep your conversations for a long time. Everyday saving and search need neither an MCP connection nor Docker.
- **Choose Lite** if you also use MCP clients, or you want memory that forgets by itself after a short project, and you are comfortable starting Docker. Check the supported applications and required software on the Lite side.

**Free for Codex is not the right tool if:**

- you want to use it as an MCP tool from an application other than Codex — Free for Codex works through Codex's hooks only (see Lite above);
- you want old records removed for you, or want to delete single records — Free has no delete command (see [Free vs Pro](#free-vs-pro));
- you want the same memory on two PCs — Free for Codex does not synchronize.

---

## Features

| You want to… | N3MemoryCore… | How |
|---|---|---|
| Stop explaining the same thing again | saves messages and replies, and recalls the related ones on every turn | Codex hooks (`UserPromptSubmit`, `Stop`). No tool call, no manual step |
| Find things in your own words | finds a past conversation even when the exact words differ | Vector search with `intfloat/multilingual-e5-base` (Japanese, English, Chinese, Korean and ~100 other languages) plus keyword search |
| Pick up tomorrow where you left off | keeps the memory across sessions and across project folders | One database for every folder; the conversation you are in is ranked first |
| Keep your data at home | stores the memory in a file on your own PC, not in any cloud service | SQLite. Only the memories recalled for a turn are sent to Codex, together with your message ([details](#your-memory-stays-on-your-pc)) |
| Spend fewer tokens | does the search with local embeddings (zero Codex tokens) and injects only the related records | The recalled block is capped (`top_matches_max`, `min_results`) |
| Let several agents share one memory | keeps who wrote each record | `agent_name`, `local_id`. Ranking each agent's own memories first is a Pro feature |
| Share the memory of a Free/Pro you already have | saves to, and searches, the Free/Pro server running on the same PC | Set the target's data folder and port (see "Connect to an original Free or Pro server" below) |

To use another embedding model, set it in `config.json` and run `n3mc-free-codex --reembed`; the model must produce 768-dimension vectors.

## Your Memory Stays on Your PC

An AI that remembers you is convenient, but it is natural to ask where those memories are kept. N3MemoryCore keeps them in one place you control: a folder on your own PC.

- **One local file** — In standalone use, every memory is stored in a single SQLite file, `~/.n3mc-free-codex/.memory/n3memory.db`. There is no N3MC account and no N3MC cloud service. To move it, set `N3MC_FREE_CODEX_HOME` (see [Optional: change where data lives](#optional-change-where-data-lives)).
- **The raw input is kept next to it** — `~/.n3mc-free-codex/.memory/audit.log` holds the raw text the hooks received (your messages and Codex's replies, code blocks included). A turn you asked not to save, and input judged to contain a secret, are not kept. It is rotated at 50 MB, and `n3mc-free-codex --list` does not show it. Treat it as private data, like the database.
- **Search runs on your PC** — The embedding model and the search run locally. N3MC's server listens only on `127.0.0.1` and rejects requests for any other host name, so other machines on your network cannot reach it.
- **No telemetry** — N3MC sends no usage data anywhere. The code is open, so you can check this yourself.
- **You can see and remove everything** — `n3mc-free-codex --list` shows what is stored. Deleting `~/.n3mc-free-codex/` removes all of it (see [Uninstall](#uninstall)). Backing up is one command that saves two files (see [Backup and restore](#backup-and-restore)).

What does go over the network:

- **The embedding model download** — On the first search, `intfloat/multilingual-e5-base` (about 1.1 GB) is downloaded from Hugging Face. After that, the Hugging Face library may still check for model updates when the model loads; set `HF_HUB_OFFLINE=1` to stop this once the model is downloaded.
- **What Codex reads** — The memories recalled for a turn are added to that turn's prompt, so they are sent to OpenAI together with your message, as everything you type into Codex is. N3MC does not upload your memory database anywhere, but the parts Codex uses in a turn are part of that conversation.

When you connect to an original Free/Pro, the memory is stored on that server. The Codex-side audit log stays on your PC.

## Free vs Pro

| | Free | Pro |
|---|---|---|
| Core features (save, search, automatic recall) | ✅ | ✅ |
| Exact duplicates within the same turn skipped; the newest version of the same content listed first | ✅ | ✅ |
| The conversation you are in ranked first (`b_session`) | ✅ | ✅ |
| The current project's memories recalled first | - | ✅ |
| Search that stays fast as the memory grows | - | ✅ Above 20,000 records an in-memory index narrows the candidates |
| The previous session's thread at session start | - | ✅ |
| Your own agent's / install's memories ranked first (`b_local`) | - | ✅ |
| Delete individual records | - | ✅ |
| Retention period (`--gc`) | - | ✅ Off by default; you run it yourself |
| Export / import | - | ✅ Data migration & sharing |
| Entity index | - | ✅ |

Nothing is deleted or replaced automatically in either edition.

**Start with Free.** When you install Pro, choose the specification for the application you use. Before you move records, check where they will be stored and which IDs the import keeps. You can also connect to a Free/Pro you already have.

## Specification Files

| File | Description |
|---|---|
| `N3MemoryCore_v1.10.0_Free_JP.md` | Free edition (Japanese) |
| `N3MemoryCore_v1.10.0_Free_EN.md` | Free edition (English) |

> 💡 **A note on annotations in the specification**
> Throughout the specification file (Markdown), you'll find annotations describing the design intent behind each instruction — written to give you precise control over AI behavior. Before having Codex generate the code, take a moment to read through them. They contain more than just code: the logic behind how to work with AI effectively.

## Setup

There are two ways to set it up. Method A, generating the code from the specification, is the primary one; Method B, installing the repository's code, is a bonus.

### Method A: Generate from the spec (primary, recommended)

Let Codex generate the code from the specification:

1. **Make a folder**: in File Explorer, create one empty folder (for example `C:\Users\<you>\n3mc-free-codex`). The code is generated in this folder and stays in use after setup; do not delete or move it later.
2. **Put the specification in it**: copy the downloaded specification `N3MemoryCore_v1.10.0_Free_EN.md` into that folder (put nothing else in it).
3. **Open Codex in that folder**: in Codex, open that folder as a local workspace.
4. **Ask**: send this.

```text
Implement N3MemoryCore Free for Codex according to N3MemoryCore_v1.10.0_Free_EN.md. Complete prerequisite checks, installation, hook registration, and the tests in sections 6 and 7. After registration, show me the two hooks to review and trust. Once trusted, perform the test inputs and verification commands yourself and report the results in the Evidence Report.
```

Codex shows the folder and asks you once to confirm it; then it checks Python and the dependencies, writes the code, installs it and registers the hooks. It stops instead if the folder holds another project's files, so that a project of yours is not overwritten.

5. **Trust the two hooks**: in **Settings → Hooks** (CLI: `/hooks`), review and trust `UserPromptSubmit` and `Stop` labeled `N3MC-Free-Codex memory`. If Codex asks you to restart, follow its steps first. Then send "I trusted both hooks." in the setup chat.
6. **Check the results**: after you trust the hooks, Codex tests in new chats. Check, in the Evidence Report, the three-turn automatic saving, the recall from another chat and the do-not-save request of §6.1–§6.2, and the §7 test results.

**Generating the code or registering the hooks does not finish setup.** Read on to the Evidence Report with the required checks passed. An item that is not verified still needs to be verified.

For planning, the original Free guide gives about 30 minutes to 1 hour for setup. The time in Codex varies with the environment, model, and hook verification.
The first model download may take several minutes.
Memory kicks in from the next chat. The generated code stays in that folder: deleting or moving it later stops the memory.

---

### Method B: Install the reference build (bonus)

Use the reference build directly:

#### 1. Install

```bash
git clone https://github.com/NeuralNexusNote/n3mc-free-codex.git
cd n3mc-free-codex
python -m pip install -e ".[test]"
```

With the editable install, the hooks run the code from that folder: deleting or moving it later stops the memory.

Requirements: Python 3.10+. The first run downloads the embedding model (`intfloat/multilingual-e5-base`, about 1.1 GB) — expect a one-time delay of several minutes, depending on your connection.

#### 2. Connect to Codex

```bash
n3mc-free-codex --init
```

This command does the registration needed to wire N3MC into Codex:

- Creates `~/.n3mc-free-codex/` and `config.json` with auto-generated `owner_id` / `local_id`. In standalone use it also initializes the DB.
- Registers the `UserPromptSubmit` and `Stop` hooks in **your user** `~/.codex/hooks.json`, started with the absolute path of the installed Python, each with a 120-second time limit and the label `N3MC-Free-Codex memory`. When `CODEX_HOME` is set, it uses the `hooks.json` in that folder.
- Leaves hooks of other programs alone.
- Backs up `hooks.json` before changing it. If the file is not valid JSON, it changes nothing.

The command is idempotent: re-running it is safe and won't create duplicates.

**The command does not trust the hooks.** You do that in step 4. Codex keeps using your own approval and sandbox settings.

#### 3. Verify the hook registration

Run this one-liner — it should print `OK`:

```bash
python -c "import os,json,base64,re; from pathlib import Path; p=Path(os.environ.get('N3MC_CODEX_HOOKS_PATH') or str(Path(os.environ.get('CODEX_HOME') or str(Path.home()/'.codex'))/'hooks.json')).expanduser(); h=json.loads(p.read_text(encoding='utf-8-sig')).get('hooks',{}); norm=lambda c: base64.b64decode(c.rsplit(' ',1)[-1]).decode('utf-16le') if '-EncodedCommand ' in c else c; groups=[[x for g in h.get(e,[]) for x in g.get('hooks',[]) if x.get('type')=='command' and re.search(r'(?<![A-Za-z0-9_.-])n3memorycore_free_codex[.]codex_entry(?![A-Za-z0-9_.-])',norm(x.get('command',''))) and re.search(r'(?<![A-Za-z0-9_-])'+f+r'(?![A-Za-z0-9_-])',norm(x.get('command','')))] for e,f in [('UserPromptSubmit','--prompt'),('Stop','--stop')]]; assert all(len(g)==1 and g[0].get('timeout')==120 for g in groups), 'Free Codex hook registration missing, duplicated or invalid'; print('OK')"
```

If you see `OK`, each of the two hooks is registered once, with the 120-second time limit. `OK` shows the shape of the registration only: it does not show that the hooks are trusted or that a conversation was saved. If you see an `AssertionError`, re-run `n3mc-free-codex --init` with the same Python.

#### 4. Review and trust the hooks

In **Settings → Hooks** (CLI: `/hooks`), review and trust `UserPromptSubmit` and `Stop` labeled `N3MC-Free-Codex memory`.

If the two hooks are not in the list, quit Codex completely and open it again. Closing the window is not always enough: the app can keep running in the background. On Windows, open the "∧" at the right end of the taskbar (near the clock); if a ChatGPT icon (Codex on some systems) is there, right-click it and quit. If unsure, sign out of Windows once and sign in again.

When the hooks are trusted, start a new chat in a workspace other than the installation folder.

#### 5. Confirm it's working

Have Codex run §6.1–§6.2 of the specification. Then run:

```bash
n3mc-free-codex --list --format jsonl
```

All three turns should have a record with a `[user]` prefix (your message) and one with a `[claude]` prefix (Codex's response). The `turn_id` is the same within each pair and differs from turn to turn. `agent_name` is `codex`, and the records of one chat share one `session_id`. Do not use manual `--buffer` calls in place of this.

Also check that another chat recalls the answer when the question does not contain it, that an input you asked not to save and its reply are not recorded, and the §7 test results. When you connect to an original Free/Pro, check in the target's DB. If something is wrong, jump to **Troubleshooting** below.

#### Optional: change where data lives

Set `N3MC_FREE_CODEX_HOME` to an absolute path to keep the data somewhere else. Set it where both Codex (which starts the hooks) and your terminal see it, before running `n3mc-free-codex --init`. If it is set only in a terminal, a separately started Codex does not get it. After changing the variable, reopen Codex and the terminal.

---

### Troubleshooting

**`n3mc-free-codex: command not found`**
Your Python `Scripts/` (Windows) or `bin/` (Linux) directory is not on `PATH`. Either add it to `PATH`, or invoke as `python -m n3memorycore_free_codex.n3memory --init` with the same Python instead. Also check that you have not switched to another Python.

**Hooks register, but nothing saves**
Have Codex check that both hooks are trusted, that they run without errors, and that the registered Python and the data folder are the right ones. An ordinary turn adds one line each to `.memory/audit.log`; a turn you asked not to save, and input judged to contain a secret, leave nothing in the audit log either. When you connect to an original Free/Pro, the Codex edition's `--list` does not read the target: check the target's DB.

**The message is saved but the reply is missing**
Check the result of the `Stop` hook. If both are saved but another chat cannot recall them, check that chat's `UserPromptSubmit` output.

**The first search is unavailable**
Downloading or loading the model may be taking time. Check the error and `.memory/server.log` in the data folder. Do not treat a search that is unavailable as saved or verified.

### What to expect after setup

Once setup is complete, everything works automatically from the next chat:
- Past conversations relevant to your current message are retrieved and injected automatically
- Codex responds with full context; when it actually uses a memory, it says so briefly at the start of the reply
- Saving and searching happen in the background — no action needed on your part
- A successful save is not announced each time; a failed save is reported

### Search settings

How memories are recalled can be tuned in `~/.n3mc-free-codex/config.json`. The main settings and what they do are described in the specification. When you connect to an original Free/Pro, the target's search settings are used.

### Backup and restore

To migrate memories to another environment or keep a safe backup, save these 2 files
from `~/.n3mc-free-codex/`:
- `.memory/n3memory.db` — the memory database
- `config.json` — contains `owner_id` and `local_id` UUIDv4 keys

Keep these 2 files together: `config.json` holds the IDs that are stamped on the records in the database. If you also need the raw text, keep `.memory/audit.log` and `audit.log.1` too.

**Do not copy `n3memory.db` as a file while N3MC may be running.** The database uses a write-ahead log (WAL): the newest records can still be only in `n3memory.db-wal`, so a copy of `n3memory.db` alone misses them, and the copy opens without an error, so nothing shows that they are missing. Take the backup with SQLite's online backup instead. In an empty folder made for the backup, run (Codex and the memory server may keep running; with `N3MC_FREE_CODEX_HOME` set, that folder is read):

```bash
python -c "import os,shutil,sqlite3; from pathlib import Path; h=os.environ.get('N3MC_FREE_CODEX_HOME') or os.path.expanduser('~/.n3mc-free-codex'); s=sqlite3.connect(Path(h,'.memory','n3memory.db').resolve().as_uri()+'?mode=ro',uri=True); d=sqlite3.connect('n3memory.db'); s.backup(d); d.close(); s.close(); shutil.copy2(os.path.join(h,'config.json'),'config.json')"
```

It writes a consistent `n3memory.db` and a copy of the matching `config.json` into that folder.

To restore:

1. Close Codex, then stop the memory server (check its command line and data folder to make sure it is this server).
2. Move the current DB, `n3memory.db-wal`, `n3memory.db-shm` and `config.json` out of the data folder (`N3MC_FREE_CODEX_HOME`, or `~/.n3mc-free-codex`) together, to another place.
3. Copy the backed-up `n3memory.db` into `.memory/` and `config.json` into the data folder, then start it and check the memory.

When you connect to an original Free/Pro, back up the memory DB with the target product's procedure, and back up the Codex-side audit log separately.

### Uninstall

Ask Codex: "Remove N3MemoryCore Free for Codex, but keep my memory data."

To do it yourself:

1. Remove only this edition's two hook entries (`UserPromptSubmit`, `Stop`) from Codex's `hooks.json`. Leave other products' hooks in place.
2. In standalone use, if this edition's memory server is running, check its command line and data folder and stop only that server. Do not stop the server of a connected Free/Pro.
3. Remove the package with the Python you installed it with:

```bash
python -m pip uninstall n3memorycore-free-codex
```

4. Keep the data folder so that you can restore. Only if you also want to erase the memory, check your backup and then delete the data folder (irreversible).

### Connect to an original Free or Pro server

If you already use an original Free/Pro on the same PC, Codex can connect to its server and save and search conversations there. Write the target's port and the absolute path of its data folder in the Codex edition's `config.json`.

```json
{
  "connect_server_port": 18521,
  "connect_server_root": "C:/Users/<you>/.n3mc-pro"
}
```

This is a Pro example. Set both values for the actual target, and start the target first. Remove both to go back to standalone use.

- It saves to, and searches, the target's DB only when the target has been verified. It does not start, stop or repair the target.
- The Codex side keeps only the audit log; records are not saved a second time in the local DB. When the target is unavailable, nothing is saved to another DB either.
- The Codex edition's `--list`, `--show-turn` and `--recall-thread` read the local DB. Read the full text of the target's records with the target product's CLI and data folder (specification §3).
- Records from standalone use can be written out with all their IDs by `--list --format jsonl`. Which IDs remain after a move is decided by the importing side: check with temporary data before you move real data.

## ID Hierarchy

N3MemoryCore uses 6 ID fields to identify the origin and context of each record:

| ID | Stored in | Generated | Granularity | Purpose |
|---|---|---|---|---|
| `id` (PK) | DB record | Per record (UUIDv7, time-ordered) | **One record** | Unique identifier for each memory |
| `owner_id` | `config.json` | First startup (UUIDv4) | **Owner / data folder** | Identifies whose data this is — for shared/multi-user scenarios and import provenance |
| `local_id` | `config.json` / API | First startup (UUIDv4), or per request | **Install** | One Codex install has one `local_id`; it is the same in every session. Stored on every record (in Free it is not used in ranking; `b_local` is a Pro feature) |
| `session_id` | Supplied by Codex (hook input), else made per process | Per conversation | **One conversation** | Groups the memories of one conversation. In Free, drives the `b_session` ranking bias (match=1.0, mismatch=0.6) so the ongoing exchange ranks above unrelated past sessions |
| `turn_id` | DB record | Supplied by Codex (hook input) | **One exchange** | Ties one user message to the reply that answers it; `--show-turn` and `--recall-thread` take it |
| `agent_name` | DB record | Per save (free-form string) | **Display label** | Human-readable label of the writer (`"codex"` for the hooks). `--buffer --agent-id <name>` sets this field |

```
owner_id  (the data folder ~/.n3mc-free-codex and its owner)
  └── local_id  (the install; the same in every session)
        └── session_id  (one Codex conversation)
              └── turn_id  (one exchange: one user message and the reply to it)
                    └── id  (one record = one chunk)

agent_name  (a display label, outside the hierarchy: "codex" for the hooks)
```

## Extensibility

N3MemoryCore is built from a specification, so extending it is as simple as asking Codex. The items below are examples of things added by changing the specification; they are not in the standard Free for Codex.

- **MCP server** — Expose N3MC as an MCP server so other AI tools can access the memory
- **PostgreSQL migration** — Move from SQLite to PostgreSQL + pgvector (a ready-made edition for a team in one organization is N3MC Pro on PostgreSQL, `n3mc-pro-postgres`)
- **Custom search logic** — Tune bias coefficients and ranking formulas
- **Alternative embedding models** — Swap in a different model to suit your use case
- **Keyword-search tokenizer** — The default keyword index (FTS5 `trigram`, plus a 2-character index for Japanese, Chinese and Korean) was chosen because it works both for languages written without spaces and for languages like English. Adapt the final tokenizer to your own language and environment (e.g. `porter unicode61` to fold English word forms, or a morphological analyzer for higher Japanese precision). Codex can do it for you, including the start-up check that otherwise rebuilds the index as `trigram`, and rebuilding the existing DB's FTS index
- **Custom ID fields** — Add fields like `project_id` or `tag` to organize memories your way
- **PDF import** — Extract text from PDF files and store them as searchable memories
- **Hashtag support** — Codex auto-tags memories with `#hashtags` for filtered search (e.g. `--search "#AWS"`) — works with existing FTS, no DB changes needed

Just load the specification into Codex and say what you want to add. Ask it to go through updating the specification, generating the code and the verification tests.

---

Apache License 2.0 — Copyright (C) 2026 NeuralNexusNote™ / ArnolfJp019
See [LICENSE](./LICENSE) for details.
