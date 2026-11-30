"""Command line interface. Usable by humans and by local AI agents.

    python -m labnote.cli --vault ./vault init
    python -m labnote.cli inbox
    python -m labnote.cli import data.xlsx --experiment "KO_qPCR" --assay qPCR
    python -m labnote.cli derive --type figure --title "Fig 2a" --inputs R0001,P0001 --file fig2a.png
    python -m labnote.cli report F0001
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .core import Vault, VaultError, NODE_TYPES
from . import extract


def default_vault() -> Path:
    """Resolve saved relative paths beside the app, independent of launch folder."""
    env = os.environ.get("LABNOTE_VAULT")
    if env:
        return Path(env)
    cfg = Path(__file__).resolve().parent.parent / "labnote.config.json"
    if cfg.exists():
        try:
            v = json.loads(cfg.read_text(encoding="utf-8")).get("vault")
            if v:
                path = Path(v).expanduser()
                return path if path.is_absolute() else cfg.parent / path
        except json.JSONDecodeError:
            pass
    return Path(__file__).resolve().parent.parent / "vault"


def _split(s: str | None) -> list[str]:
    return [x.strip() for x in (s or "").split(",") if x.strip()]


def _print_node(n, verbose=False):
    files = ", ".join(f.path for f in n.files)
    print(f"{n.id:6} {n.type:10} {n.status:10} {n.date}  {n.title}")
    if verbose:
        print(f"       experiment: {n.experiment or '-'} | assay: {n.assay or '-'} | tags: {', '.join(n.tags) or '-'}")
        print(f"       inputs: {', '.join(n.inputs) or '-'}")
        if n.method:
            print(f"       method: {n.method}")
        if n.params:
            print(f"       params: {json.dumps(n.params, ensure_ascii=False)}")
        if n.description:
            print(f"       {n.description}")
        if n.text:
            print(f"       text: {n.text[:500]}")
        for f in n.files:
            print(f"       file: {f.path} | sha256 {f.sha256[:16]}… | {f.size:,} B | from {f.original_path}")
        if n.meta:
            print(f"       meta: {extract.summary_line(n.meta)}")


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(prog="labnote", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--vault", default=None, help="vault folder (default: ./vault or $LABNOTE_VAULT)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="create a new vault")
    sub.add_parser("inbox", help="import everything in inbox/")

    p = sub.add_parser("import", help="import raw files")
    p.add_argument("files", nargs="+")
    p.add_argument("--title")
    p.add_argument("--experiment", default="")
    p.add_argument("--assay", default="")
    p.add_argument("--tags", default="")
    p.add_argument("--description", default="")
    p.add_argument("--move", action="store_true", help="move instead of copy")

    p = sub.add_parser("derive", help="add a processed/figure/conclusion/note node")
    p.add_argument("--type", required=True, choices=[t for t in NODE_TYPES if t != "raw"])
    p.add_argument("--title", required=True)
    p.add_argument("--inputs", default="", help="comma separated parent ids")
    p.add_argument("--method", default="")
    p.add_argument("--params", default="", help="JSON object")
    p.add_argument("--file", action="append", default=[], help="file to attach (repeatable)")
    p.add_argument("--text", default="")
    p.add_argument("--experiment", default="")
    p.add_argument("--assay", default="")
    p.add_argument("--tags", default="")
    p.add_argument("--description", default="")
    p.add_argument("--supersedes", default="")
    p.add_argument("--status", default="draft", choices=["draft", "final", "deprecated"])

    p = sub.add_parser("attach", help="attach a file to an existing derived node")
    p.add_argument("id")
    p.add_argument("file")

    p = sub.add_parser("edit", help="edit node fields")
    p.add_argument("id")
    for f in ("title", "experiment", "assay", "method", "description", "text", "supersedes"):
        p.add_argument(f"--{f}")
    p.add_argument("--tags", help="comma separated (replaces)")
    p.add_argument("--inputs", help="comma separated (replaces)")
    p.add_argument("--params", help="JSON object (replaces)")
    p.add_argument("--status", choices=["draft", "final", "deprecated"])

    p = sub.add_parser("list", help="list nodes")
    p.add_argument("--type", default="")
    p.add_argument("--experiment", default="")
    p.add_argument("--assay", default="")
    p.add_argument("--tag", default="")
    p.add_argument("--search", default="")
    p.add_argument("-v", action="store_true")

    p = sub.add_parser("show", help="show one node")
    p.add_argument("id")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("lineage", help="ancestors and descendants")
    p.add_argument("id")

    p = sub.add_parser("report", help="markdown provenance report")
    p.add_argument("id")
    p.add_argument("-o", "--out")

    p = sub.add_parser("graph", help="DOT graph (whole vault or lineage of one node)")
    p.add_argument("id", nargs="?")

    sub.add_parser("verify", help="check every stored file against its hash")
    sub.add_parser("audit", help="list untraceable results and unused raw files")
    sub.add_parser("history", help="git log")

    p = sub.add_parser("ai-suggest", help="ask local AI agent for metadata and apply it")
    p.add_argument("id")
    p.add_argument("--dry-run", action="store_true")

    p = sub.add_parser("ai-links", help="ask local AI agent which nodes a result was made from")
    p.add_argument("id")
    p.add_argument("--apply", action="store_true")

    sub.add_parser("ai-check", help="free health check of the AI backends (no model usage)")

    args = ap.parse_args(argv)
    vault = Vault(args.vault or default_vault())

    if args.cmd == "init":
        vault.init()
        print(f"Vault ready at {vault.root}")
        return 0
    if not vault.exists:
        print(f"No vault at {vault.root}. Run: labnote --vault <dir> init", file=sys.stderr)
        return 2

    try:
        if args.cmd == "inbox":
            res = vault.process_inbox()
            for node, created, name in res:
                print(f"{'NEW' if created else 'DUP'} {node.id}  {name}")
            if not res:
                print("inbox is empty")
        elif args.cmd == "import":
            for f in args.files:
                node, created = vault.import_raw(f, title=args.title or "", experiment=args.experiment,
                                                 assay=args.assay, tags=_split(args.tags),
                                                 description=args.description, move=args.move)
                print(f"{'NEW' if created else 'DUP'} {node.id}  {f}")
        elif args.cmd == "derive":
            params = json.loads(args.params) if args.params else {}
            node = vault.derive(args.type, args.title, _split(args.inputs), method=args.method,
                                params=params, files=args.file, text=args.text,
                                experiment=args.experiment, assay=args.assay, tags=_split(args.tags),
                                description=args.description, supersedes=args.supersedes,
                                status=args.status)
            print(f"NEW {node.id}  {node.title}")
        elif args.cmd == "attach":
            node = vault.add_file(args.id, args.file)
            print(f"attached to {node.id}: {node.files[-1].path}")
        elif args.cmd == "edit":
            fields = {k: getattr(args, k) for k in
                      ("title", "experiment", "assay", "method", "description", "text", "supersedes", "status")}
            if args.tags is not None:
                fields["tags"] = _split(args.tags)
            if args.inputs is not None:
                fields["inputs"] = _split(args.inputs)
            if args.params is not None:
                fields["params"] = json.loads(args.params)
            node = vault.update(args.id, **fields)
            _print_node(node, verbose=True)
        elif args.cmd == "list":
            for n in vault.search(args.search, args.type, args.experiment, args.assay, args.tag):
                _print_node(n, verbose=args.v)
        elif args.cmd == "show":
            n = vault.get(args.id)
            if args.json:
                print(json.dumps(n.to_dict(), indent=2, ensure_ascii=False))
            else:
                _print_node(n, verbose=True)
        elif args.cmd == "lineage":
            n = vault.get(args.id)
            print("== ancestors (raw first) ==")
            for a in vault.ancestors(n.id):
                _print_node(a)
            print("== this ==")
            _print_node(n)
            print("== descendants ==")
            for d in vault.descendants(n.id):
                _print_node(d)
        elif args.cmd == "report":
            md = vault.provenance_report(args.id)
            if args.out:
                Path(args.out).write_text(md, encoding="utf-8")
                print(f"wrote {args.out}")
            else:
                print(md)
        elif args.cmd == "graph":
            nodes = vault.lineage_subgraph(args.id) if args.id else None
            print(vault.to_dot(nodes, highlight=args.id or ""))
        elif args.cmd == "verify":
            probs = vault.verify()
            for nid, path, why in probs:
                print(f"PROBLEM {nid} {path}: {why}")
            print("all files verified OK" if not probs else f"{len(probs)} problem(s)")
            return 1 if probs else 0
        elif args.cmd == "audit":
            print("== results without inputs (untraceable) ==")
            for n in vault.unlinked():
                _print_node(n)
            print("== raw files not used by anything ==")
            for n in vault.orphans():
                _print_node(n)
        elif args.cmd == "history":
            for h in vault.history(100):
                print(f"{h['commit']}  {h['date'][:19]}  {h['message']}")
        elif args.cmd == "ai-suggest":
            from . import ai
            node = vault.get(args.id)
            sugg, raw = ai.suggest_metadata(vault, node)
            print(json.dumps(sugg, indent=2, ensure_ascii=False))
            if not sugg:
                print("--- raw agent output ---\n" + raw[-2000:])
            elif not args.dry_run:
                vault.update(node.id, **sugg)
                print(f"applied to {node.id}")
        elif args.cmd == "ai-links":
            from . import ai
            node = vault.get(args.id)
            ids, raw = ai.suggest_links(vault, node)
            print("suggested inputs:", ", ".join(ids) or "(none)")
            if not ids:
                print("--- raw agent output ---\n" + raw[-2000:])
            elif args.apply:
                vault.update(node.id, inputs=sorted(set(node.inputs) | set(ids)))
                print(f"linked {node.id} <- {', '.join(ids)}")
        elif args.cmd == "ai-check":
            from . import ai
            print("configured backend:", vault.config.get("ai_backend", "auto"))
            print("available:", ", ".join(ai.available_backends()) or "none")
            if ai.bridge_installed():
                d = ai.bridge_diagnose(vault)
                print(f"bridge: {'OK' if d.get('ok') else 'FAIL'} — {d.get('message')} "
                      f"[{d.get('version') or ''}; auth={d.get('authentication_method')}; "
                      f"billing={d.get('billing_kind')}]")
                return 0 if d.get("ok") else 1
            print("bridge: not installed —", ai.bridge_install_hint())
    except VaultError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
