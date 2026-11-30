# Lab Note — a provenance vault for your PhD data

**Problem it solves:** months later you need the *original* qPCR export, confocal
stack or sequencing file behind a figure, and you can't tell which of the five
runs it was, or the file is gone.

**How it solves it:** every file you drop in becomes an immutable, hashed
**raw node**. Everything you make from it (normalized table, figure,
conclusion) is a node that records its **inputs**. The result is a graph you
can walk backwards from any conclusion to the exact original files, and
forwards from any raw file to everything it influenced. Every change is a git
commit, so nothing is silently lost.

```
R0001 qPCR run 3 (xlsx) ──┐
                          ├─► P0004 ddCt normalized ──► F0002 Fig 2a ──► C0001 "Gene1 ↓ 5× in KO"
R0002 qPCR run 4 (xlsx) ──┘                               ▲
R0007 confocal cell1.lif ─────────────────────────────────┘
```

## Quick start

```powershell
pip install -r requirements.txt
python -m streamlit run app.py        # or double-click run_app.bat
```

The first run creates `vault/` next to the app (a git repository). You can
point it anywhere (external drive, synced folder) in **Settings**.

Use **Try a sample qPCR experiment** to explore a temporary vault. Select an
experiment in the sidebar to see its raw data, processed results, figures and
conclusions. Select a card to highlight its lineage, edit its inputs, or export
its provenance. **Add a result** opens an editor beside the experiment board.

## Moving between PCs with OneDrive

Copy the entire `Lab note` folder from OneDrive to any local folder before
working. The app and its default `vault/` do not depend on a username, drive
letter, or Desktop location. Keep `vault/`, the app's `.git/`, and
`vault/.git/` in the copy so your data and both Git histories travel together.
Copy the actual vault files too: large data files may not be tracked by Git.

On each PC, install Python 3.11+ and Git, then run these commands from the
local `Lab note` folder (recreate `.venv` whenever you move the app):

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\run_app.bat
```

The launcher uses `.venv` when present. In Settings, keep the vault folder as
`vault`, or another relative path inside the app folder. Relative paths in
`labnote.config.json` are resolved from the app folder, even when launched
elsewhere. Absolute paths still work but must be updated on another PC.
`LABNOTE_VAULT` overrides Settings; clear an old value if it points to another
PC's location. Relative `LABNOTE_VAULT` and explicit CLI `--vault` paths are
resolved from the terminal's current folder.

When finished, close the app, copy the updated folder back to OneDrive, and
wait for sync to finish before downloading it on the next PC. Use one active
working copy at a time. Keep the previous cloud copy as a backup and replace
the folder as a whole, so deleted files do not return from an older copy.
Exclude `.venv/`, `__pycache__/`, `.test_tmp/`, `.pytest_cache/`, and
`vault/.labnote/ai/` from transfers. Ensure OneDrive files are downloaded
before copying them locally.

AI assistance is optional. The separate `Local Agent Bridge` project is not
bundled with this app; copy it alongside `Lab note` if you use that backend,
reinstall it into the new environment, and set up the agent on each PC.
Original source paths in imported metadata are historical records; the app
reads the copied files inside the vault.

## Daily workflow

1. **Drop raw files** into `vault/inbox/` (sub-folder name = experiment), then click
   *Process inbox*. Or use *Import raw → Upload* / *From path on disk* (best for
   multi-GB microscopy files — nothing goes through the browser).
   Each file is copied, SHA-256 hashed, made read-only, auto-described (image
   size, sheet names, columns, record counts, assay guess) and committed.
   Identical files are detected and never stored twice.
2. **When you make something** (normalize in Excel, plot in GraphPad, write a
   conclusion), go to *Add result*, pick the inputs, describe the method and
   parameters, attach the file. Takes 20 seconds; this is the step that makes
   paper-writing painless later.
3. **Writing the paper:** *Trace* → pick the figure → see every original file
   with hash, instrument date, original location; download the Markdown
   provenance report for your methods / data availability statement.
4. **Overview** warns about results with no inputs (untraceable) and raw files
   nobody has used yet.

## Node types

| id | type | meaning |
|----|------|---------|
| `R####` | raw | original instrument output — immutable |
| `P####` | processed | normalized / calculated / filtered data |
| `F####` | figure | plot or image panel |
| `C####` | conclusion | a written claim, supported by its inputs |
| `N####` | note | observation, protocol, anything else |

Branching is natural: one raw file can feed many processed nodes; one figure can
use many raw files. New versions use **supersedes** so the old one is marked
deprecated but kept.

## Vault layout

```
vault/
  inbox/                 drop zone
  raw/<date>/<ID>_<name> immutable originals (read-only)
  derived/<ID>/          processed files, figures, conclusion .md
  nodes/<ID>.json        one metadata record per node (the provenance graph)
  thumbs/                previews
  .labnote/              config + id counters
  AGENTS.md              instructions for AI agents working in the vault
```

Metadata is plain JSON, so it is readable without this app and diff-able in git.

## CLI (same engine as the UI; usable by scripts and AI agents)

```powershell
python -m labnote.cli inbox
python -m labnote.cli import D:\qPCR\run3.xlsx --experiment KO_study --assay qPCR --tags pilot
python -m labnote.cli derive --type figure --title "Fig 2a" --inputs R0001,P0004 --method "GraphPad bar plot" --file fig2a.png
python -m labnote.cli derive --type conclusion --title "Gene1 down in KO" --inputs F0002 --text "5-fold reduction, n=3"
python -m labnote.cli lineage F0002
python -m labnote.cli report F0002 -o provenance_fig2a.md
python -m labnote.cli verify          # check every stored file against its hash
python -m labnote.cli audit           # untraceable results, unused raw files
```

Set `LABNOTE_VAULT` or `labnote.config.json` (`{"vault": "D:\\LabVault"}`) to
use a vault elsewhere.

## AI assist (optional)

Nothing requires AI. If a local agent is available the app can:

- *Suggest metadata* — the agent opens the raw file (read-only sandbox) and
  proposes title, experiment, assay, tags and a description.
- *Suggest inputs* — guess which existing nodes a figure was made from.

Backends, tried in this order under `auto`:

| backend | what it is | notes |
|---|---|---|
| `bridge` | **Local Agent Bridge → Codex CLI** (your ChatGPT subscription) | Preferred. Sandboxed `codex exec` that ignores `~/.codex/config.toml`, strict JSON output via schema, one Codex run at a time machine-wide. From the app folder: `python -m pip install -e "../local-agent-bridge"` |
| `codex` | plain `codex exec` | uses your own Codex config |
| `claude` | Claude Code `claude -p` | |
| `custom` | any command: prompt on stdin, answer on stdout | |

How the bridge path works: the node's files (≤ 60 MB each, ≤ 200 MB total) are
copied into a throw-away workspace under `vault/.labnote/ai/<id>/` together
with `metadata.json`; Codex runs read-only in that folder, the answer is parsed,
and the workspace is deleted. The agent never sees the rest of the vault and the
originals are never touched. Larger files are described by their extracted
metadata only. Settings has a free health check (`ai-check` on the CLI) that
verifies Codex is installed and signed in with ChatGPT without consuming usage.

CLI: `ai-check`, `ai-suggest <ID> [--dry-run]`, `ai-links <ID> [--apply]`.

You can also open the vault folder directly in Cursor / Codex / Claude Code;
`AGENTS.md` there tells the agent the schema and CLI so you can say *"import
everything in inbox and give each file a good title"*.

## Design notes

- **Immutability:** raw files are never modified, renamed or deleted by the
  app; they are set read-only and their hash is recorded. `verify` detects any
  corruption or tampering.
- **Git:** metadata and files are committed automatically. Files above
  `git_max_file_mb` (default 100 MB) stay in the vault but are excluded from
  git to keep the repository fast; they are still hash-verified. Back the vault
  folder up like any folder (external drive, OneDrive, institutional storage);
  `git push` to a private remote for off-site metadata history.
- **Original location is recorded** (`original_path`, instrument file date,
  host) so you can still find the source machine / export even for files
  imported via the inbox.
- **No database:** one JSON per node. The app loads them all on each request;
  this is fine for tens of thousands of nodes.
