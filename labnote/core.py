"""Core vault logic: node storage, raw import, derivation, lineage, git."""

from __future__ import annotations

import hashlib
import copy
import json
import os
import platform
import re
import shutil
import stat
import subprocess
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional

from . import extract

NODE_TYPES = {
    "raw": "R",          # original instrument / sequencing output, immutable
    "processed": "P",    # normalized / calculated / filtered data
    "figure": "F",       # plot or image panel
    "conclusion": "C",   # a written claim supported by inputs
    "note": "N",         # free-form note / protocol / observation
}
PREFIX_TO_TYPE = {v: k for k, v in NODE_TYPES.items()}

ASSAYS = [
    "qPCR", "confocal", "western", "sequencing", "flow", "microscopy",
    "plate_reader", "gel", "ELISA", "script", "other",
]

DEFAULT_CONFIG = {
    "git_autocommit": True,
    "git_max_file_mb": 100,       # larger files are kept in vault but not committed
    "ai_backend": "auto",        # auto | bridge | codex | claude | custom | none
    "ai_custom_command": "",     # shell command; prompt on stdin, answer on stdout
    "ai_model": "",
    "ai_timeout_seconds": 300,
    "lock_raw_files": True,
}

ID_RE = re.compile(r"^[RPFCN]\d{4,}$")


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def sha256_file(path: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def safe_name(name: str) -> str:
    name = re.sub(r"[<>:\"/\\|?*\x00-\x1f]", "_", name).strip().strip(".")
    return name or "file"


def available_path(directory: Path, name: str) -> Path:
    """Keep every attachment, even when source filenames match."""
    dest = directory / safe_name(name)
    stem, suffix = dest.stem, dest.suffix
    index = 1
    while dest.exists():
        dest = directory / f"{stem}_{index}{suffix}"
        index += 1
    return dest


@dataclass
class FileRef:
    path: str                 # relative to vault root, forward slashes
    sha256: str
    size: int
    original_path: str = ""   # where it came from (absolute, on the source machine)
    original_mtime: str = ""  # modification time of the source file
    host: str = ""            # machine it was imported on


@dataclass
class Node:
    id: str
    type: str
    title: str
    created: str = field(default_factory=now_iso)
    updated: str = field(default_factory=now_iso)
    experiment: str = ""
    assay: str = ""
    tags: list[str] = field(default_factory=list)
    description: str = ""
    files: list[FileRef] = field(default_factory=list)
    inputs: list[str] = field(default_factory=list)       # parent node ids
    method: str = ""                                      # how inputs -> this
    params: dict = field(default_factory=dict)
    supersedes: str = ""                                  # older version replaced by this
    status: str = "draft"                                 # draft | final | deprecated
    meta: dict = field(default_factory=dict)              # auto-extracted
    text: str = ""                                        # body for conclusion/note

    def to_dict(self) -> dict:
        d = asdict(self)
        return d

    @staticmethod
    def from_dict(d: dict) -> "Node":
        d = dict(d)
        d["files"] = [FileRef(**f) for f in d.get("files", [])]
        known = {f for f in Node.__dataclass_fields__}
        return Node(**{k: v for k, v in d.items() if k in known})

    @property
    def date(self) -> str:
        return self.created[:10]


class VaultError(Exception):
    pass


class Vault:
    """A directory containing nodes/, raw/, derived/, inbox/, thumbs/ and a git repo."""

    def __init__(self, root: str | os.PathLike):
        self.root = Path(root).resolve()
        self.nodes_dir = self.root / "nodes"
        self.raw_dir = self.root / "raw"
        self.derived_dir = self.root / "derived"
        self.inbox_dir = self.root / "inbox"
        self.thumbs_dir = self.root / "thumbs"
        self.meta_dir = self.root / ".labnote"
        self._nodes: Optional[dict[str, Node]] = None

    # ------------------------------------------------------------------ setup
    @property
    def exists(self) -> bool:
        return (self.meta_dir / "config.json").exists()

    def init(self) -> None:
        for d in (self.nodes_dir, self.raw_dir, self.derived_dir, self.inbox_dir,
                  self.thumbs_dir, self.meta_dir):
            d.mkdir(parents=True, exist_ok=True)
        cfg_path = self.meta_dir / "config.json"
        if not cfg_path.exists():
            cfg_path.write_text(json.dumps(DEFAULT_CONFIG, indent=2), encoding="utf-8")
        counters = self.meta_dir / "counters.json"
        if not counters.exists():
            counters.write_text(json.dumps({p: 0 for p in NODE_TYPES.values()}), encoding="utf-8")
        (self.inbox_dir / "README.txt").write_text(
            "Drop raw files here (optionally inside a sub-folder named after the experiment).\n"
            "Then run `labnote inbox` or click 'Process inbox' in the app.\n", encoding="utf-8")
        gi = self.root / ".gitignore"
        if not gi.exists():
            gi.write_text("# large files are listed below automatically\n__pycache__/\n*.tmp\n"
                          ".labnote/ai/\n", encoding="utf-8")
        agents = self.root / "AGENTS.md"
        if not agents.exists():
            agents.write_text(AGENTS_MD, encoding="utf-8")
        if not (self.root / ".git").exists():
            self._git("init", "-q")
            self._git("branch", "-M", "main", check=False)
        self.commit("Initialize vault")

    # ---------------------------------------------------------------- config
    @property
    def config(self) -> dict:
        cfg = dict(DEFAULT_CONFIG)
        p = self.meta_dir / "config.json"
        if p.exists():
            try:
                cfg.update(json.loads(p.read_text(encoding="utf-8")))
            except json.JSONDecodeError:
                pass
        return cfg

    def set_config(self, **kv) -> None:
        cfg = self.config
        cfg.update(kv)
        (self.meta_dir / "config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        self.commit("Update config")

    def _next_id(self, ntype: str) -> str:
        prefix = NODE_TYPES[ntype]
        p = self.meta_dir / "counters.json"
        counters = json.loads(p.read_text(encoding="utf-8"))
        counters[prefix] = counters.get(prefix, 0) + 1
        p.write_text(json.dumps(counters), encoding="utf-8")
        return f"{prefix}{counters[prefix]:04d}"

    # ----------------------------------------------------------------- nodes
    def _load(self) -> dict[str, Node]:
        if self._nodes is None:
            nodes = {}
            for f in sorted(self.nodes_dir.glob("*.json")):
                try:
                    nodes[f.stem] = Node.from_dict(json.loads(f.read_text(encoding="utf-8")))
                except Exception as e:  # corrupt file should not kill the app
                    nodes[f.stem] = Node(id=f.stem, type="note", title=f"(unreadable: {e})")
            self._nodes = nodes
        return self._nodes

    def reload(self) -> None:
        self._nodes = None

    def nodes(self) -> list[Node]:
        return sorted(self._load().values(), key=lambda n: n.created)

    def get(self, node_id: str) -> Node:
        n = self._load().get(node_id)
        if n is None:
            raise VaultError(f"Unknown node id: {node_id}")
        return n

    def has(self, node_id: str) -> bool:
        return node_id in self._load()

    def save(self, node: Node, message: str | None = None) -> None:
        node.updated = now_iso()
        (self.nodes_dir / f"{node.id}.json").write_text(
            json.dumps(node.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")
        self._load()[node.id] = node
        self.commit(message or f"Update {node.id}: {node.title}")

    def find_by_hash(self, digest: str) -> Optional[Node]:
        for n in self.nodes():
            for f in n.files:
                if f.sha256 == digest:
                    return n
        return None

    def experiments(self) -> list[str]:
        return sorted({n.experiment for n in self.nodes() if n.experiment})

    def all_tags(self) -> list[str]:
        return sorted({t for n in self.nodes() for t in n.tags})

    def search(self, query: str = "", ntype: str = "", experiment: str = "",
               assay: str = "", tag: str = "", status: str = "") -> list[Node]:
        q = query.lower().strip()
        out = []
        for n in self.nodes():
            if ntype and n.type != ntype:
                continue
            if experiment and n.experiment != experiment:
                continue
            if assay and n.assay != assay:
                continue
            if tag and tag not in n.tags:
                continue
            if status and n.status != status:
                continue
            if q:
                hay = " ".join([n.id, n.title, n.description, n.method, n.text, n.experiment,
                                " ".join(n.tags)] + [f.path for f in n.files]
                               + [f.original_path for f in n.files]).lower()
                if q not in hay:
                    continue
            out.append(n)
        return out

    # ------------------------------------------------------------- importing
    def import_raw(self, src: str | os.PathLike, title: str = "", experiment: str = "",
                   assay: str = "", tags: Iterable[str] = (), description: str = "",
                   move: bool = False, date: str | None = None,
                   original_path: str = "") -> tuple[Node, bool]:
        """Copy (or move) a file into raw/<date>/ and create a raw node.

        Returns (node, created). If an identical file (same sha256) already exists
        the existing node is returned and created=False. `original_path` overrides
        the recorded source location (used for browser uploads).
        """
        src = Path(src)
        if not src.is_file():
            raise VaultError(f"Not a file: {src}")
        digest = sha256_file(src)
        existing = self.find_by_hash(digest)
        if existing is not None:
            return existing, False

        st_ = src.stat()
        src_mtime = datetime.fromtimestamp(st_.st_mtime).astimezone().isoformat(timespec="seconds")
        day = date or src_mtime[:10]
        node_id = self._next_id("raw")
        dest_dir = self.raw_dir / day
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / f"{node_id}_{safe_name(src.name)}"
        if move:
            shutil.move(str(src), str(dest))
        else:
            shutil.copy2(str(src), str(dest))
        if self.config.get("lock_raw_files", True):
            try:
                os.chmod(dest, stat.S_IREAD)
            except OSError:
                pass

        rel = dest.relative_to(self.root).as_posix()
        fref = FileRef(path=rel, sha256=digest, size=st_.st_size,
                       original_path=original_path or (str(src.resolve()) if not move else str(src)),
                       original_mtime=src_mtime, host=platform.node())
        meta = extract.extract_metadata(dest)
        thumb = extract.make_thumbnail(dest, self.thumbs_dir / f"{node_id}.jpg")
        if thumb:
            meta["thumbnail"] = thumb.relative_to(self.root).as_posix()
        node = Node(id=node_id, type="raw", title=title or src.stem,
                    experiment=experiment, assay=assay or extract.guess_assay(dest, meta),
                    tags=sorted(set(tags)), description=description,
                    files=[fref], meta=meta, status="final")
        self._maybe_ignore_large(dest)
        self.save(node, f"Import raw {node_id}: {src.name}")
        return node, True

    def process_inbox(self) -> list[tuple[Node, bool, str]]:
        """Import every file under inbox/. Sub-folder name becomes the experiment."""
        results = []
        if not self.inbox_dir.exists():
            return results
        dup_dir = self.inbox_dir / "_duplicates"
        for f in sorted(p for p in self.inbox_dir.rglob("*") if p.is_file()):
            if f.name == "README.txt" or dup_dir in f.parents or f.name.startswith("~$"):
                continue
            rel_parent = f.parent.relative_to(self.inbox_dir)
            experiment = rel_parent.parts[0] if rel_parent.parts else ""
            node, created = self.import_raw(f, experiment=experiment, move=True)
            if not created:
                dup_dir.mkdir(exist_ok=True)
                target = dup_dir / f.name
                i = 1
                while target.exists():
                    target = dup_dir / f"{f.stem}_{i}{f.suffix}"
                    i += 1
                shutil.move(str(f), str(target))
            results.append((node, created, f.name))
        # remove now-empty experiment folders
        for d in sorted((p for p in self.inbox_dir.rglob("*") if p.is_dir()), reverse=True):
            if d != dup_dir and not any(d.iterdir()):
                d.rmdir()
        return results

    # -------------------------------------------------------------- deriving
    def derive(self, ntype: str, title: str, inputs: Iterable[str], method: str = "",
               params: dict | None = None, files: Iterable[str | os.PathLike] = (),
               text: str = "", experiment: str = "", assay: str = "",
               tags: Iterable[str] = (), description: str = "", supersedes: str = "",
               status: str = "draft", move: bool = False) -> Node:
        if ntype not in NODE_TYPES or ntype == "raw":
            raise VaultError(f"derive() type must be one of {[t for t in NODE_TYPES if t != 'raw']}")
        inputs = [i.strip() for i in inputs if i and i.strip()]
        for i in inputs:
            if not self.has(i):
                raise VaultError(f"Input node does not exist: {i}")
        if supersedes and not self.has(supersedes):
            raise VaultError(f"Superseded node does not exist: {supersedes}")
        node_id = self._next_id(ntype)
        dest_dir = self.derived_dir / node_id
        frefs: list[FileRef] = []
        meta: dict = {}
        for item in files:
            label = ""
            if isinstance(item, (tuple, list)):
                item, label = item
            src = Path(item)
            if not src.is_file():
                raise VaultError(f"Not a file: {src}")
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest = available_path(dest_dir, src.name)
            if move:
                shutil.move(str(src), str(dest))
            else:
                shutil.copy2(str(src), str(dest))
            st_ = dest.stat()
            frefs.append(FileRef(path=dest.relative_to(self.root).as_posix(),
                                 sha256=sha256_file(dest), size=st_.st_size,
                                 original_path=label or (str(src.resolve()) if not move else str(src)),
                                 original_mtime=datetime.fromtimestamp(st_.st_mtime)
                                 .astimezone().isoformat(timespec="seconds"),
                                 host=platform.node()))
            if not meta:
                meta = extract.extract_metadata(dest)
                thumb = extract.make_thumbnail(dest, self.thumbs_dir / f"{node_id}.jpg")
                if thumb:
                    meta["thumbnail"] = thumb.relative_to(self.root).as_posix()
            self._maybe_ignore_large(dest)
        if text and ntype in ("conclusion", "note"):
            dest_dir.mkdir(parents=True, exist_ok=True)
            (dest_dir / f"{node_id}.md").write_text(f"# {title}\n\n{text}\n", encoding="utf-8")
        if not experiment and inputs:
            exps = {self.get(i).experiment for i in inputs if self.get(i).experiment}
            if len(exps) == 1:
                experiment = exps.pop()
        node = Node(id=node_id, type=ntype, title=title, inputs=inputs, method=method,
                    params=params or {}, files=frefs, text=text, experiment=experiment,
                    assay=assay, tags=sorted(set(tags)), description=description,
                    supersedes=supersedes, status=status, meta=meta)
        self.save(node, f"Add {ntype} {node_id}: {title}")
        if supersedes:
            old = self.get(supersedes)
            if old.status != "deprecated":
                old.status = "deprecated"
                self.save(old, f"Deprecate {old.id} (superseded by {node_id})")
        return node

    def add_file(self, node_id: str, src: str | os.PathLike, move: bool = False) -> Node:
        """Attach another file to an existing derived node (not allowed for raw)."""
        node = self.get(node_id)
        if node.type == "raw":
            raise VaultError("Raw nodes are immutable; import a new raw file instead.")
        src = Path(src)
        dest_dir = self.derived_dir / node_id
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = available_path(dest_dir, src.name)
        (shutil.move if move else shutil.copy2)(str(src), str(dest))
        st_ = dest.stat()
        node.files.append(FileRef(path=dest.relative_to(self.root).as_posix(),
                                  sha256=sha256_file(dest), size=st_.st_size,
                                  original_path=str(src), host=platform.node(),
                                  original_mtime=datetime.fromtimestamp(st_.st_mtime)
                                  .astimezone().isoformat(timespec="seconds")))
        if "thumbnail" not in node.meta:
            thumb = extract.make_thumbnail(dest, self.thumbs_dir / f"{node_id}.jpg")
            if thumb:
                node.meta["thumbnail"] = thumb.relative_to(self.root).as_posix()
        self._maybe_ignore_large(dest)
        self.save(node, f"Attach {src.name} to {node_id}")
        return node

    def update(self, node_id: str, **fields) -> Node:
        # Validate a separate candidate so failed edits do not mutate the cache.
        node = copy.deepcopy(self.get(node_id))
        protected = {"id", "created", "files"}
        if node.type == "raw":
            protected |= {"type", "inputs"}
        for k, v in fields.items():
            if k in protected or v is None:
                continue
            if k == "inputs":
                v = [i for i in v if i]
                for i in v:
                    if not self.has(i):
                        raise VaultError(f"Input node does not exist: {i}")
                    if i == node_id:
                        raise VaultError("A node cannot be its own input")
                    if node_id in {n.id for n in self.ancestors(i)}:
                        raise VaultError("Inputs would create a circular provenance link")
            if k == "tags":
                v = sorted(set(v))
            setattr(node, k, v)
        self.save(node, f"Edit {node_id}: {node.title}")
        return node

    # -------------------------------------------------------------- lineage
    def parents(self, node_id: str) -> list[Node]:
        return [self.get(i) for i in self.get(node_id).inputs if self.has(i)]

    def children(self, node_id: str) -> list[Node]:
        return [n for n in self.nodes() if node_id in n.inputs]

    def ancestors(self, node_id: str) -> list[Node]:
        seen, order, stack = set(), [], list(self.get(node_id).inputs)
        while stack:
            i = stack.pop()
            if i in seen or not self.has(i):
                continue
            seen.add(i)
            n = self.get(i)
            order.append(n)
            stack.extend(n.inputs)
        return sorted(order, key=lambda n: n.created)

    def descendants(self, node_id: str) -> list[Node]:
        seen, order, stack = set(), [], [node_id]
        while stack:
            i = stack.pop()
            for c in self.children(i):
                if c.id not in seen:
                    seen.add(c.id)
                    order.append(c)
                    stack.append(c.id)
        return sorted(order, key=lambda n: n.created)

    def lineage_subgraph(self, node_id: str) -> list[Node]:
        ids = {node_id} | {n.id for n in self.ancestors(node_id)} | {n.id for n in self.descendants(node_id)}
        return [n for n in self.nodes() if n.id in ids]

    def root_sources(self, node_id: str) -> list[Node]:
        node = self.get(node_id)
        if node.type == "raw":
            return [node]
        return [n for n in self.ancestors(node_id) if n.type == "raw"]

    def provenance_report(self, node_id: str) -> str:
        """Markdown report: how node_id was obtained, down to raw files and hashes."""
        node = self.get(node_id)
        anc = self.ancestors(node_id)
        lines = [f"# Provenance report for {node.id} — {node.title}", "",
                 f"*Type:* {node.type}  |  *Experiment:* {node.experiment or '-'}  |  "
                 f"*Status:* {node.status}  |  *Created:* {node.created}", ""]
        if node.description:
            lines += [node.description, ""]
        if node.text:
            lines += ["## Statement", "", node.text, ""]
        lines += ["## Raw source files", ""]
        raws = self.root_sources(node_id)
        if not raws:
            lines.append("_No raw files in lineage — this result is not yet traceable!_")
        for r in raws:
            for f in r.files:
                lines.append(f"- **{r.id}** {r.title} — `{f.path}`  ")
                lines.append(f"  sha256 `{f.sha256}` · {f.size:,} bytes · instrument file date {f.original_mtime}  ")
                lines.append(f"  original location: `{f.original_path}` ({f.host})")
        lines += ["", "## Processing chain", ""]
        chain = [n for n in anc if n.type != "raw"] + [node]
        for n in chain:
            lines.append(f"### {n.id} — {n.title} ({n.type})")
            lines.append(f"- inputs: {', '.join(n.inputs) or '-'}")
            if n.method:
                lines.append(f"- method: {n.method}")
            if n.params:
                lines.append(f"- parameters: `{json.dumps(n.params, ensure_ascii=False)}`")
            for f in n.files:
                lines.append(f"- file: `{f.path}` (sha256 {f.sha256[:12]}…)")
            lines.append("")
        return "\n".join(lines)

    # ---------------------------------------------------------------- graph
    def to_dot(self, nodes: Iterable[Node] | None = None, highlight: str = "",
               rankdir: str = "LR") -> str:
        nodes = list(nodes) if nodes is not None else self.nodes()
        ids = {n.id for n in nodes}
        colors = {"raw": "#dbeafe", "processed": "#fef3c7", "figure": "#dcfce7",
                  "conclusion": "#fce7f3", "note": "#f3f4f6"}
        shapes = {"raw": "box", "processed": "ellipse", "figure": "note",
                  "conclusion": "octagon", "note": "folder"}
        out = [f'digraph G {{ rankdir={rankdir}; node [style="filled,rounded" fontname="Helvetica" fontsize=10];',
               ' edge [color="#6b7280"];']
        for n in nodes:
            title = n.title.replace('"', "'")
            if len(title) > 40:
                title = title[:38] + "…"
            pen = ' penwidth=3 color="#dc2626"' if n.id == highlight else ' color="#9ca3af"'
            style = "filled,rounded,dashed" if n.status == "deprecated" else "filled,rounded"
            out.append(f'  "{n.id}" [label="{n.id}\\n{title}" shape={shapes.get(n.type, "box")} '
                       f'fillcolor="{colors.get(n.type, "#fff")}" style="{style}"{pen}];')
        for n in nodes:
            for i in n.inputs:
                if i in ids:
                    out.append(f'  "{i}" -> "{n.id}";')
            if n.supersedes and n.supersedes in ids:
                out.append(f'  "{n.supersedes}" -> "{n.id}" [style=dotted label="superseded by"];')
        out.append("}")
        return "\n".join(out)

    # ------------------------------------------------------------ integrity
    def verify(self) -> list[tuple[str, str, str]]:
        """Return (node_id, path, problem) for every file whose hash/size mismatch or is missing."""
        problems = []
        for n in self.nodes():
            for f in n.files:
                p = self.root / f.path
                if not p.exists():
                    problems.append((n.id, f.path, "missing"))
                    continue
                if p.stat().st_size != f.size:
                    problems.append((n.id, f.path, "size changed"))
                    continue
                if sha256_file(p) != f.sha256:
                    problems.append((n.id, f.path, "content changed"))
        return problems

    def unlinked(self) -> list[Node]:
        """Non-raw nodes with no inputs — results that cannot be traced."""
        return [n for n in self.nodes() if n.type != "raw" and not n.inputs]

    def orphans(self) -> list[Node]:
        """Raw nodes nobody has used yet."""
        used = {i for n in self.nodes() for i in n.inputs}
        return [n for n in self.nodes() if n.type == "raw" and n.id not in used]

    # ------------------------------------------------------------------ git
    def _git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        return subprocess.run(["git", *args], cwd=self.root, capture_output=True, text=True,
                              check=check, encoding="utf-8", errors="replace")

    def _git_identity_args(self) -> list[str]:
        try:
            name = self._git("config", "user.name", check=False).stdout.strip()
            email = self._git("config", "user.email", check=False).stdout.strip()
        except FileNotFoundError:
            return []
        args = []
        if not name:
            args += ["-c", "user.name=labnote"]
        if not email:
            args += ["-c", "user.email=labnote@localhost"]
        return args

    def _maybe_ignore_large(self, path: Path) -> None:
        limit = float(self.config.get("git_max_file_mb", 100)) * 1024 * 1024
        if path.stat().st_size > limit:
            rel = path.relative_to(self.root).as_posix()
            gi = self.root / ".gitignore"
            existing = gi.read_text(encoding="utf-8") if gi.exists() else ""
            if rel not in existing.splitlines():
                with open(gi, "a", encoding="utf-8") as fh:
                    fh.write(f"{rel}\n")

    def commit(self, message: str) -> Optional[str]:
        if not self.config.get("git_autocommit", True) or not (self.root / ".git").exists():
            return None
        try:
            self._git("add", "-A")
            status = self._git("status", "--porcelain").stdout.strip()
            if not status:
                return None
            r = subprocess.run(["git", *self._git_identity_args(), "commit", "-q", "-m", message],
                               cwd=self.root, capture_output=True, text=True, encoding="utf-8",
                               errors="replace")
            if r.returncode != 0:
                return None
            return self._git("rev-parse", "--short", "HEAD").stdout.strip()
        except (subprocess.CalledProcessError, FileNotFoundError):
            return None

    def history(self, limit: int = 50) -> list[dict]:
        if not (self.root / ".git").exists():
            return []
        r = self._git("log", f"-{limit}", "--date=iso-strict",
                      "--pretty=format:%h%x1f%ad%x1f%s", check=False)
        out = []
        for line in r.stdout.splitlines():
            parts = line.split("\x1f")
            if len(parts) == 3:
                out.append({"commit": parts[0], "date": parts[1], "message": parts[2]})
        return out

    def file_history(self, node_id: str, limit: int = 30) -> list[dict]:
        r = self._git("log", f"-{limit}", "--date=iso-strict", "--pretty=format:%h%x1f%ad%x1f%s",
                      "--", f"nodes/{node_id}.json", check=False)
        return [dict(zip(("commit", "date", "message"), l.split("\x1f")))
                for l in r.stdout.splitlines() if l.count("\x1f") == 2]

    def abs_path(self, rel: str) -> Path:
        return self.root / rel


AGENTS_MD = """# Lab data vault — instructions for AI agents

This folder is a **provenance vault** managed by the `labnote` tool. Do not edit
files under `raw/` (they are immutable originals) and do not hand-edit
`nodes/*.json` unless asked; use the CLI so hashes and git history stay correct.

## Layout
- `inbox/`            drop zone; `inbox/<experiment>/file` sets the experiment name
- `raw/<date>/`       immutable originals, named `<ID>_<original name>`
- `derived/<ID>/`     processed data, figures, conclusion markdown
- `nodes/<ID>.json`   one metadata record per node (see schema below)
- `thumbs/`           previews
- `.labnote/`         config and id counters

## Node schema
```
id, type (raw|processed|figure|conclusion|note), title, created, updated,
experiment, assay, tags[], description, files[{path, sha256, size,
original_path, original_mtime, host}], inputs[] (parent ids), method, params{},
supersedes, status (draft|final|deprecated), meta{}, text
```
IDs: R#### raw, P#### processed, F#### figure, C#### conclusion, N#### note.

## CLI (run from the app folder, `python -m labnote.cli --vault <this folder> ...`)
- `inbox`                                   import everything in inbox/
- `import <file>... --experiment E --assay A --tags t1,t2`
- `derive --type figure --title T --inputs R0001,P0002 --method "..." --file plot.png`
- `derive --type conclusion --title T --inputs F0003 --text "claim"`
- `edit <ID> --title ... --tags ... --inputs ... --status final`
- `list [--type ..] [--experiment ..] [--search ..]`,  `show <ID>`
- `lineage <ID>` (ancestors + descendants),  `report <ID>` (markdown provenance)
- `verify` (hash check),  `graph [ID]` (DOT output)

## Typical agent tasks
1. User drops files in inbox → run `inbox`, then inspect each new raw node and
   `edit` it with a good title, experiment, assay and tags based on the file's
   contents (open it read-only).
2. User made a figure from some data → `derive --type figure ... --inputs <raw/processed ids>`.
3. Before writing a paper → `report <figure id>` to list every original file.
"""
