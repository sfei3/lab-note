"""Optional AI assistance through locally installed agents.

Backends (no API keys are handled here; we reuse whatever you are logged into):

- ``bridge``  Local Agent Bridge -> Codex CLI (ChatGPT subscription). Preferred.
              Sandboxed, ignores your personal ~/.codex/config.toml (so a bad model
              setting there cannot break it), machine-wide serialized, strict JSON
              output via schema. The node's files are copied into a small staging
              workspace under ``<vault>/.labnote/ai/`` so the agent never sees the
              whole vault and never touches the originals.
- ``codex``   plain ``codex exec`` (uses your own Codex config).
- ``claude``  Claude Code ``claude -p``.
- ``custom``  any shell command that reads the prompt on stdin and prints an answer.

Everything degrades gracefully when nothing is available.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path
from typing import Optional

from .core import Vault, Node, ASSAYS
from . import extract

APP_ID = "labnote"
BRIDGE_MAX_FILE_BYTES = 60_000_000      # bridge hard limit is 64 MB per workspace file
BRIDGE_MAX_TOTAL_BYTES = 200_000_000    # bridge hard limit is 256 MB per workspace
TRANSIENT_FAILURES = {"backend_busy", "resource_limit"}

METADATA_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "experiment": {"type": "string"},
        "assay": {"type": "string"},
        "tags": {"type": "array", "items": {"type": "string"}},
        "description": {"type": "string"},
    },
    "required": ["title", "experiment", "assay", "tags", "description"],
    "additionalProperties": False,
}
LINKS_SCHEMA = {
    "type": "object",
    "properties": {
        "inputs": {"type": "array", "items": {"type": "string"}},
        "reason": {"type": "string"},
    },
    "required": ["inputs", "reason"],
    "additionalProperties": False,
}

# --------------------------------------------------------------------------- bridge
try:  # the bridge is an optional in-process library (stdlib only)
    from local_agent_bridge import (  # type: ignore
        AgentRunRequest, CodexCLIBackend, LocalAgentBridge, LocalAgentBridgeError,
    )
    HAVE_BRIDGE = True
except ImportError:  # pragma: no cover
    HAVE_BRIDGE = False


def bridge_installed() -> bool:
    return HAVE_BRIDGE


def bridge_install_hint() -> str:
    return ('python -m pip install -e "../local-agent-bridge"'
            "  (run from the app folder, or use the path where local-agent-bridge lives)")


def _ai_root(vault: Vault) -> Path:
    """Staging root for bridge workspaces; git-ignored inside the vault."""
    root = vault.meta_dir / "ai"
    root.mkdir(parents=True, exist_ok=True)
    gi = vault.root / ".gitignore"
    line = ".labnote/ai/"
    existing = gi.read_text(encoding="utf-8") if gi.exists() else ""
    if line not in existing.splitlines():
        with open(gi, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    return root


def _make_bridge(vault: Vault):
    cfg = vault.config
    model = cfg.get("ai_model") or None
    backend = CodexCLIBackend(model=model, allowed_workspace_roots=[_ai_root(vault)],
                              timeout_seconds=float(cfg.get("ai_timeout_seconds", 300)),
                              busy_timeout_seconds=90.0)
    return LocalAgentBridge([backend])


def bridge_diagnose(vault: Vault) -> dict:
    """Free check (no model usage): is Codex installed and signed in with ChatGPT?"""
    if not HAVE_BRIDGE:
        return {"ok": False, "failure_code": "not_installed",
                "message": "local-agent-bridge is not importable. " + bridge_install_hint()}
    try:
        return _make_bridge(vault).diagnose("codex_cli").to_dict()
    except Exception as e:  # pragma: no cover - defensive
        return {"ok": False, "failure_code": "diagnose_error", "message": f"{type(e).__name__}: {e}"}


def _stage_workspace(vault: Vault, node: Node, extra: dict) -> tuple[Path, list[str], list[str]]:
    """Copy the node's files (within limits) + metadata into a fresh workspace.

    Returns (workspace, staged_names, skipped_descriptions).
    """
    ws = _ai_root(vault) / f"{node.id}-{uuid.uuid4().hex[:8]}"
    ws.mkdir(parents=True)
    staged, skipped, total = [], [], 0
    for f in node.files:
        src = vault.abs_path(f.path)
        if not src.exists():
            skipped.append(f"{f.path} (missing)")
            continue
        size = src.stat().st_size
        if size > BRIDGE_MAX_FILE_BYTES or total + size > BRIDGE_MAX_TOTAL_BYTES:
            skipped.append(f"{Path(f.path).name} ({size:,} bytes; too large to stage, see metadata.json)")
            continue
        dest = ws / Path(f.path).name
        shutil.copyfile(src, dest)
        total += size
        staged.append(dest.name)
    meta = {k: v for k, v in node.meta.items() if k != "thumbnail"}
    (ws / "metadata.json").write_text(json.dumps(
        {"node": {"id": node.id, "type": node.type, "title": node.title, "experiment": node.experiment,
                  "assay": node.assay, "tags": node.tags, "description": node.description,
                  "method": node.method, "inputs": node.inputs},
         "files": [{"name": Path(f.path).name, "original_path": f.original_path, "size": f.size,
                    "file_date": f.original_mtime} for f in node.files],
         "staged_files": staged, "skipped_files": skipped,
         "extracted_metadata": meta, **extra},
        indent=1, ensure_ascii=False, default=str), encoding="utf-8")
    return ws, staged, skipped


def _run_bridge(vault: Vault, node: Node, prompt: str, schema: dict, extra: dict) -> tuple[dict, str]:
    ws, staged, skipped = _stage_workspace(vault, node, extra)
    try:
        bridge = _make_bridge(vault)
        full_prompt = (prompt + "\n\nFiles available in the current directory (read-only): "
                       + (", ".join(staged) or "none") + ". `metadata.json` holds auto-extracted metadata"
                       + (f" and describes files that were too large to copy here: {'; '.join(skipped)}" if skipped else "")
                       + ".")
        last = None
        for attempt in range(2):
            req = AgentRunRequest(app_id=APP_ID, prompt=full_prompt, workspace=ws, sandbox="read-only",
                                  output_schema=schema,
                                  timeout_seconds=float(vault.config.get("ai_timeout_seconds", 300)),
                                  request_id=f"{node.id}-{uuid.uuid4().hex[:8]}",
                                  metadata={"node_id": node.id, "vault": str(vault.root)})
            res = bridge.run(req, backend_id="codex_cli")
            last = res
            if res.ok or res.failure_code not in TRANSIENT_FAILURES:
                break
        assert last is not None
        raw = json.dumps(last.to_dict(), indent=1, default=str)
        if not last.ok:
            raise RuntimeError(f"Codex via Local Agent Bridge failed [{last.failure_code}]: {last.error_message}")
        data = last.structured_output if isinstance(last.structured_output, dict) else _last_json(last.final_text or "")
        return (data or {}), raw
    finally:
        shutil.rmtree(ws, ignore_errors=True)


# --------------------------------------------------------------------- legacy CLIs
def available_backends() -> list[str]:
    out = []
    if HAVE_BRIDGE and shutil.which("codex"):
        out.append("bridge")
    for name in ("codex", "claude"):
        if shutil.which(name):
            out.append(name)
    return out


def backend_label(name: str) -> str:
    return {"bridge": "Local Agent Bridge → Codex (ChatGPT subscription)",
            "codex": "Codex CLI (direct)", "claude": "Claude Code", "custom": "Custom command",
            "auto": "Auto (bridge → codex → claude)", "none": "Disabled"}.get(name, name)


def _run_cli(backend: str, prompt: str, cwd: Path, custom_cmd: str = "", model: str = "",
             timeout: int = 300) -> str:
    if backend == "codex":
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as tf:
            out_file = Path(tf.name)
        cmd = ["codex", "exec", "--skip-git-repo-check", "--ephemeral", "-s", "read-only",
               "-C", str(cwd), "-o", str(out_file), "--color", "never"]
        if model:
            cmd += ["-m", model]
        cmd.append("-")
        r = subprocess.run(cmd, input=prompt, text=True, capture_output=True, timeout=timeout,
                           encoding="utf-8", errors="replace", shell=True)
        text = out_file.read_text(encoding="utf-8", errors="replace") if out_file.exists() else ""
        out_file.unlink(missing_ok=True)
        if not text.strip():
            errs = "\n".join(l for l in (r.stdout + "\n" + r.stderr).splitlines()
                             if "ERROR" in l or "error" in l.lower())
            raise RuntimeError("Codex returned no answer. " + (errs[-800:] or "Check `codex exec` works in a terminal."))
        return text
    if backend == "claude":
        cmd = ["claude", "-p", "--output-format", "text", "--permission-mode", "plan"]
        if model:
            cmd += ["--model", model]
        r = subprocess.run(cmd, input=prompt, text=True, capture_output=True, timeout=timeout,
                           cwd=cwd, encoding="utf-8", errors="replace", shell=True)
        if not r.stdout.strip():
            raise RuntimeError("Claude returned no answer. " + r.stderr[-800:])
        return r.stdout
    if backend == "custom" and custom_cmd:
        r = subprocess.run(custom_cmd, input=prompt, text=True, capture_output=True,
                           timeout=timeout, cwd=cwd, shell=True, encoding="utf-8", errors="replace")
        return r.stdout
    raise RuntimeError(f"No usable AI backend ({backend!r}).")


def _last_json(text: str) -> Optional[dict]:
    """Extract the last JSON object from free-form model output."""
    fence = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.S)
    candidates = fence[::-1] + re.findall(r"\{.*\}", text, flags=re.S)[::-1]
    for c in candidates:
        try:
            d = json.loads(c)
            if isinstance(d, dict):
                return d
        except json.JSONDecodeError:
            continue
    return None


# ------------------------------------------------------------------------ dispatch
def ask(vault: Vault, node: Node, prompt: str, schema: dict, extra: dict | None = None) -> tuple[dict, str]:
    """Run a node-centred question; returns (parsed_json, raw_output).

    ``prompt`` must not mention file paths; the dispatcher appends how to reach
    the files for the chosen backend.
    """
    cfg = vault.config
    preferred = cfg.get("ai_backend", "auto")
    if preferred in ("none", ""):
        raise RuntimeError("AI assist is disabled in Settings.")
    if preferred == "auto":
        backends = available_backends()
    else:
        backends = [preferred]
    if not backends:
        raise RuntimeError("No local agent found. Install Local Agent Bridge + Codex CLI, Codex CLI, "
                           "or Claude Code; or set a custom command in Settings.")
    errors = []
    for b in backends:
        try:
            if b == "bridge":
                if not HAVE_BRIDGE:
                    raise RuntimeError("local-agent-bridge not importable. " + bridge_install_hint())
                return _run_bridge(vault, node, prompt, schema, extra or {})
            files = "\n".join(f"- {f.path}  (original: {f.original_path}, {f.size:,} bytes, "
                              f"file date {f.original_mtime})" for f in node.files)
            meta = {k: v for k, v in node.meta.items() if k != "thumbnail"}
            full = (prompt + "\n\nWorking directory is the vault; you may READ these files (do not modify anything):\n"
                    + files + "\n\nAutomatically extracted metadata:\n"
                    + json.dumps(meta, indent=1, ensure_ascii=False)[:6000]
                    + (("\n\nAdditional context:\n" + json.dumps(extra, indent=1, ensure_ascii=False)[:8000]) if extra else "")
                    + "\n\nReply with ONLY a JSON object matching this schema:\n" + json.dumps(schema))
            raw = _run_cli(b, full, vault.root, cfg.get("ai_custom_command", ""), cfg.get("ai_model", ""),
                           int(cfg.get("ai_timeout_seconds", 300)))
            return (_last_json(raw) or {}), raw
        except (RuntimeError, subprocess.TimeoutExpired, OSError) as e:
            errors.append(f"[{b}] {e}")
        except Exception as e:  # bridge validation errors etc.
            if HAVE_BRIDGE and isinstance(e, LocalAgentBridgeError):
                errors.append(f"[{b}] {e}")
            else:
                raise
    raise RuntimeError("All AI backends failed:\n" + "\n".join(errors))


# -------------------------------------------------------------------- public tasks
def suggest_metadata(vault: Vault, node: Node) -> tuple[dict, str]:
    """Propose title/experiment/assay/tags/description. Returns (suggestion, raw_output)."""
    prompt = f"""You are helping a PhD student catalogue lab data in a provenance vault.

Node {node.id} (type {node.type}) is currently titled "{node.title}".
Existing experiments in this vault (reuse one if it fits): {vault.experiments()[:40]}
Existing tags (reuse when sensible): {vault.all_tags()[:60]}
Allowed assay values: {ASSAYS} (or "" if none fits)

Open the file(s), understand what they contain, and propose concise, searchable metadata:
title (<= 80 chars, informative: assay + sample/condition + date if visible),
experiment (short project/experiment name),
assay (one of the allowed values or ""),
tags (3-8 short lowercase tags),
description (2-4 sentences: what the file contains, instrument/export format, samples/conditions/targets you can see, anything a future reader needs to re-use the data)."""
    data, raw = ask(vault, node, prompt, METADATA_SCHEMA)
    clean: dict = {}
    if isinstance(data.get("title"), str) and data["title"].strip():
        clean["title"] = data["title"].strip()[:120]
    if isinstance(data.get("experiment"), str):
        clean["experiment"] = data["experiment"].strip()[:80]
    if isinstance(data.get("assay"), str) and data["assay"] in ASSAYS:
        clean["assay"] = data["assay"]
    if isinstance(data.get("tags"), list):
        clean["tags"] = sorted({str(t).strip().lower()[:30] for t in data["tags"] if str(t).strip()})
    if isinstance(data.get("description"), str):
        clean["description"] = data["description"].strip()[:2000]
    return clean, raw


def suggest_links(vault: Vault, node: Node, allowed: set[str] | None = None) -> tuple[list[str], str]:
    """Guess which existing nodes a derived result was made from."""
    candidates = [n for n in vault.nodes() if n.id != node.id and n.type != "conclusion"
                  and (allowed is None or n.id in allowed)][-200:]
    cand = [{"id": n.id, "type": n.type, "title": n.title, "experiment": n.experiment, "assay": n.assay,
             "date": n.date, "summary": extract.summary_line(n.meta)} for n in candidates]
    prompt = f"""A derived result in a lab-data vault lacks provenance links.

Result node {node.id} [{node.type}] "{node.title}"; method: {node.method or '-'}.
Open the result file(s) if that helps. The candidate source nodes are listed under "candidates"
(in metadata.json for staged runs, or in the additional context below).

Which candidates were most likely used to produce this result? Return their ids in "inputs"
(empty list if unsure) and a one-sentence "reason"."""
    data, raw = ask(vault, node, prompt, LINKS_SCHEMA, extra={"candidates": cand})
    ids = [i for i in data.get("inputs", []) if isinstance(i, str) and vault.has(i) and i != node.id]
    return ids, raw
