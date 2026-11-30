"""Lab Note — provenance-tracked lab data vault (Streamlit UI).

Run:  streamlit run app.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

import pandas as pd
import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parent))
from labnote.core import Vault, VaultError, Node, NODE_TYPES, ASSAYS  # noqa: E402
from labnote import extract, ai, sample  # noqa: E402
from labnote.cli import default_vault  # noqa: E402

APP_DIR = Path(__file__).resolve().parent
APP_CONFIG = APP_DIR / "labnote.config.json"
TYPE_ICON = {"raw": "🧫", "processed": "🧮", "figure": "📊", "conclusion": "💡", "note": "📝"}

st.set_page_config(page_title="Lab Note", page_icon="🧬", layout="wide")


# --------------------------------------------------------------------------- helpers
def get_vault() -> Vault:
    root = Path(st.session_state.get("sample_vault", default_vault())).resolve()
    v = st.session_state.get("_vault")
    if v is None or v.root != root:
        v = Vault(root)
        st.session_state["_vault"] = v
    if not v.exists:
        v.init()
    # CLI edits can arrive between reruns. Stat the files without reparsing JSON.
    revision = tuple(sorted((p.name, p.stat().st_mtime_ns) for p in v.nodes_dir.glob("*.json")))
    if revision != st.session_state.get("_revision"):
        v.reload()
        st.session_state["_revision"] = revision
    return v


def rerun_with(msg: str, kind: str = "success"):
    st.session_state["flash"] = (kind, msg)
    st.rerun()


def show_flash():
    f = st.session_state.pop("flash", None)
    if f:
        getattr(st, f[0])(f[1])


def node_label(n) -> str:
    return f"{n.id} · {TYPE_ICON.get(n.type, '')} {n.title}"


def node_options(vault, exclude: str = "", types: tuple | None = None) -> dict[str, str]:
    """label -> id, newest first."""
    out = {}
    for n in reversed(vault.nodes()):
        if n.id == exclude:
            continue
        if types and n.type not in types:
            continue
        out[node_label(n)] = n.id
    return out


def nodes_df(nodes) -> pd.DataFrame:
    rows = []
    for n in nodes:
        rows.append({"id": n.id, "type": n.type, "title": n.title, "experiment": n.experiment,
                     "assay": n.assay, "status": n.status, "date": n.date,
                     "inputs": ", ".join(n.inputs), "tags": ", ".join(n.tags),
                     "files": len(n.files), "summary": extract.summary_line(n.meta)})
    return pd.DataFrame(rows, columns=["id", "type", "title", "experiment", "assay", "status",
                                       "date", "inputs", "tags", "files", "summary"])


def parse_params(text: str) -> dict:
    text = text.strip()
    if not text:
        return {}
    if text.startswith("{"):
        return json.loads(text)
    out = {}
    for line in text.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            v = v.strip()
            try:
                v = json.loads(v)
            except json.JSONDecodeError:
                pass
            out[k.strip()] = v
    return out


def params_text(params: dict) -> str:
    return "\n".join(f"{k} = {json.dumps(v, ensure_ascii=False) if not isinstance(v, str) else v}"
                     for k, v in params.items())


def save_uploads(uploaded) -> list[tuple[Path, str]]:
    """Persist streamlit uploads to a temp dir. Returns (path, original_name)."""
    out = []
    if not uploaded:
        return out
    tmp = Path(tempfile.mkdtemp(prefix="labnote_up_"))
    for up in uploaded:
        p = tmp / up.name
        p.write_bytes(up.getbuffer())
        out.append((p, f"upload:{up.name}"))
    return out


def expand_paths(text: str) -> list[Path]:
    files = []
    for line in text.splitlines():
        line = line.strip().strip('"')
        if not line:
            continue
        p = Path(line)
        if p.is_dir():
            files += sorted(x for x in p.rglob("*") if x.is_file())
        elif p.is_file():
            files.append(p)
        else:
            st.warning(f"Not found: {line}")
    return files


def open_in_explorer(path: Path):
    try:
        if os.name == "nt":
            if path.is_file():
                subprocess.Popen(["explorer", "/select,", str(path)])
            else:
                os.startfile(str(path))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path)])
    except Exception as e:
        st.error(f"Could not open: {e}")


def render_preview(vault: Vault, n):
    thumb = n.meta.get("thumbnail")
    if thumb and vault.abs_path(thumb).exists():
        st.image(str(vault.abs_path(thumb)), caption=n.files[0].path if n.files else None)
    m = n.meta
    if "sheets" in m:
        for name, s in list(m["sheets"].items())[:3]:
            st.caption(f"Sheet **{name}** — {s['cols']} cols, {s['rows_sampled']} rows sampled")
            if s.get("head"):
                st.dataframe(pd.DataFrame(s["head"]), hide_index=True, height=180)
    elif "preview" in m:
        st.code(m["preview"][:1500], language=None)
    if n.text:
        st.markdown(n.text)


@st.cache_data(ttl=60, show_spinner=False)
def _backends_cached() -> list[str]:
    return ai.available_backends()


def ai_available(vault) -> bool:
    b = vault.config.get("ai_backend", "auto")
    if b in ("none", ""):
        return False
    if b == "custom":
        return bool(vault.config.get("ai_custom_command"))
    found = _backends_cached()
    return bool(found) if b == "auto" else b in found


def edit_form(vault: Vault, n, key: str):
    """Edit metadata for a node. Returns True if saved."""
    with st.form(f"edit_{key}_{n.id}"):
        c1, c2 = st.columns([2, 1])
        title = c1.text_input("Title", n.title)
        status = c2.selectbox("Status", ["draft", "final", "deprecated"],
                              index=["draft", "final", "deprecated"].index(n.status))
        c1, c2, c3 = st.columns(3)
        exps = vault.experiments()
        experiment = c1.selectbox("Experiment", [""] + exps + ["➕ new…"],
                                  index=(exps.index(n.experiment) + 1) if n.experiment in exps else 0)
        new_exp = c1.text_input("New experiment name", "", placeholder="only if ➕ new…")
        assay = c2.selectbox("Assay", [""] + ASSAYS, index=([""] + ASSAYS).index(n.assay) if n.assay in ASSAYS else 0)
        tags = c3.text_input("Tags (comma separated)", ", ".join(n.tags))
        description = st.text_area("Description", n.description, height=90)
        inputs_sel, method, params_txt, text, supersedes = n.inputs, n.method, params_text(n.params), n.text, n.supersedes
        if n.type != "raw":
            opts = node_options(vault, exclude=n.id)
            inv = {v: k for k, v in opts.items()}
            inputs_sel = st.multiselect("Inputs (what this was made from)", list(opts.keys()),
                                        default=[inv[i] for i in n.inputs if i in inv])
            inputs_sel = [opts[k] for k in inputs_sel]
            method = st.text_input("Method (how it was made)", n.method,
                                   placeholder="e.g. ddCt vs GAPDH in Excel; ImageJ max projection; GraphPad t-test")
            params_txt = st.text_area("Parameters (key = value per line, or JSON)", params_text(n.params), height=80)
            if n.type in ("conclusion", "note"):
                text = st.text_area("Text", n.text, height=140)
            sup_opts = node_options(vault, exclude=n.id, types=(n.type,))
            sup_inv = {v: k for k, v in sup_opts.items()}
            sup = st.selectbox("Supersedes (older version this replaces)", [""] + list(sup_opts.keys()),
                               index=(list(sup_opts.keys()).index(sup_inv[n.supersedes]) + 1)
                               if n.supersedes in sup_inv else 0)
            supersedes = sup_opts.get(sup, "")
        if st.form_submit_button("💾 Save", type="primary"):
            try:
                exp_val = new_exp.strip() if experiment == "➕ new…" else experiment
                vault.update(n.id, title=title, status=status, experiment=exp_val, assay=assay,
                             tags=[t.strip() for t in tags.split(",") if t.strip()],
                             description=description, inputs=inputs_sel, method=method,
                             params=parse_params(params_txt), text=text, supersedes=supersedes)
                rerun_with(f"Saved {n.id}")
            except (VaultError, json.JSONDecodeError) as e:
                st.error(str(e))


def ai_buttons(vault: Vault, n):
    if not ai_available(vault):
        st.caption("AI assist: no local agent detected (install Local Agent Bridge + Codex CLI, or Claude Code; "
                   "see Settings).")
        return
    c1, c2 = st.columns(2)
    if c1.button("✨ AI: suggest metadata", key=f"ai_meta_{n.id}",
                 help="Asks your local agent (Codex/Claude) to read the file and propose title, experiment, assay, tags, description"):
        with st.spinner("Asking local agent… (it will open the file read-only)"):
            try:
                sugg, raw = ai.suggest_metadata(vault, n)
                st.session_state[f"sugg_{n.id}"] = (sugg, raw)
            except Exception as e:
                st.error(f"AI failed: {e}")
    if n.type != "raw" and c2.button("🔗 AI: suggest inputs", key=f"ai_link_{n.id}",
                                      help="Guess which existing nodes this result was made from"):
        with st.spinner("Asking local agent…"):
            try:
                ids, raw = ai.suggest_links(vault, n)
                st.session_state[f"links_{n.id}"] = (ids, raw)
            except Exception as e:
                st.error(f"AI failed: {e}")
    if f"sugg_{n.id}" in st.session_state:
        sugg, raw = st.session_state[f"sugg_{n.id}"]
        if sugg:
            st.json(sugg)
            if st.button("Apply suggestion", key=f"apply_{n.id}", type="primary"):
                vault.update(n.id, **sugg)
                del st.session_state[f"sugg_{n.id}"]
                rerun_with(f"Applied AI metadata to {n.id}")
        else:
            st.warning("Agent did not return usable JSON.")
            st.code(raw[-2000:])
    if f"links_{n.id}" in st.session_state:
        ids, raw = st.session_state[f"links_{n.id}"]
        if ids:
            st.write("Suggested inputs:", ", ".join(ids))
            if st.button("Add these inputs", key=f"apply_links_{n.id}", type="primary"):
                vault.update(n.id, inputs=sorted(set(n.inputs) | set(ids)))
                del st.session_state[f"links_{n.id}"]
                rerun_with(f"Linked {n.id} to {', '.join(ids)}")
        else:
            st.warning("Agent could not identify inputs.")
            st.code(raw[-1500:])


def node_detail(vault: Vault, node_id: str, key: str = "d"):
    n = vault.get(node_id)
    st.subheader(f"{TYPE_ICON.get(n.type, '')} {n.id} — {n.title}")
    badge = {"draft": "🟡 draft", "final": "🟢 final", "deprecated": "⚫ deprecated"}[n.status]
    st.caption(f"{n.type} · {badge} · created {n.created[:16]} · experiment: {n.experiment or '—'} · "
               f"assay: {n.assay or '—'} · tags: {', '.join(n.tags) or '—'}")
    left, right = st.columns([1, 1])
    with left:
        render_preview(vault, n)
        if n.files:
            st.markdown("**Files**")
            for i, f in enumerate(n.files):
                p = vault.abs_path(f.path)
                c1, c2 = st.columns([4, 1])
                c1.code(f"{f.path}\nsha256 {f.sha256}\n{f.size:,} bytes · file date {f.original_mtime}\n"
                        f"from: {f.original_path} ({f.host})", language=None)
                if c2.button("📂 Show", key=f"open_{key}_{n.id}_{i}"):
                    open_in_explorer(p)
                if p.exists() and p.stat().st_size < 50 * 1024 * 1024:
                    c2.download_button("⬇", data=p.read_bytes(), file_name=p.name, key=f"dl_{key}_{n.id}_{i}")
        if n.meta:
            with st.expander("Extracted metadata"):
                st.json({k: v for k, v in n.meta.items() if k != "thumbnail"})
    with right:
        parents = vault.parents(n.id)
        children = vault.children(n.id)
        c1, c2 = st.columns(2)
        with c1:
            st.markdown("**⬅ Made from**")
            for p in parents:
                if st.button(node_label(p), key=f"p_{key}_{n.id}_{p.id}"):
                    st.session_state["selected"] = p.id
                    st.rerun()
            if not parents:
                st.caption("— raw original —" if n.type == "raw" else "⚠ no inputs: untraceable")
        with c2:
            st.markdown("**➡ Used by**")
            for c in children:
                if st.button(node_label(c), key=f"c_{key}_{n.id}_{c.id}"):
                    st.session_state["selected"] = c.id
                    st.rerun()
            if not children:
                st.caption("— nothing yet —")
        if n.method:
            st.markdown(f"**Method:** {n.method}")
        if n.params:
            st.markdown("**Parameters:** `" + json.dumps(n.params, ensure_ascii=False) + "`")
        if n.description:
            st.markdown(n.description)
        if n.supersedes:
            st.caption(f"Supersedes {n.supersedes}")
        with st.expander("✏️ Edit metadata", expanded=False):
            edit_form(vault, n, key)
        with st.expander("✨ AI assist"):
            ai_buttons(vault, n)
        with st.expander("🕘 Change history"):
            for h in vault.file_history(n.id):
                st.caption(f"`{h['commit']}` {h['date'][:19]} — {h['message']}")


# ----------------------------------------------------------------------------- pages
def page_overview():
    vault = get_vault()
    show_flash()
    nodes = vault.nodes()
    if not nodes:
        st.caption("WORKSPACE / OVERVIEW")
        st.title("Your first experiment")
        st.markdown("Build a record from the original measurement to the figure that uses it.")
        for col, (step, desc) in zip(st.columns(3), [
            ("1 · Import raw data", "Drop a file in the inbox. Its experiment folder sets the name."),
            ("2 · Add a processed result", "Choose the raw file as an input and record your method."),
            ("3 · Link a figure", "Trace the figure back to its source and download the provenance report."),
        ]):
            with col.container(border=True):
                st.markdown(f"**{step}**")
                st.write(desc)
        if st.button("Open raw data inbox", type="primary"):
            st.switch_page(PAGES["import"])
        if st.button("Try a sample qPCR experiment"):
            sample_dir = tempfile.TemporaryDirectory(prefix="labnote_sample_", ignore_cleanup_errors=True)
            st.session_state["_sample_directory"] = sample_dir
            demo = Vault(sample_dir.name)
            demo.init()
            exp = sample.populate(demo)
            st.session_state.update(sample_vault=str(demo.root), experiment=exp)
            st.rerun()
        return
    if "experiment" not in st.session_state:
        latest = max((n for n in nodes if n.experiment), key=lambda n: n.updated, default=None)
        st.session_state["experiment"] = latest.experiment if latest else ""
    exp = st.session_state.get("experiment")
    if exp and exp in vault.experiments():
        experiment_board(vault, exp)
        return
    st.title("Vault overview")
    st.caption(str(vault.root))
    counts = {t: sum(1 for n in nodes if n.type == t) for t in NODE_TYPES}
    cols = st.columns(len(NODE_TYPES) + 1)
    for c, (t, k) in zip(cols, counts.items()):
        c.metric(f"{TYPE_ICON[t]} {t}", k)
    pending = [p for p in vault.inbox_dir.rglob("*") if p.is_file() and p.name != "README.txt"
               and "_duplicates" not in p.parts]
    cols[-1].metric("📥 inbox", len(pending))
    if pending:
        if st.button(f"Process {len(pending)} inbox file(s) now", type="primary"):
            res = vault.process_inbox()
            rerun_with(f"Imported {sum(1 for _, c, _ in res if c)} new, {sum(1 for _, c, _ in res if not c)} duplicates")
    c1, c2 = st.columns(2)
    with c1:
        st.markdown("#### ⚠ Results with no inputs (untraceable)")
        un = vault.unlinked()
        if un:
            st.dataframe(nodes_df(un)[["id", "type", "title", "date"]], hide_index=True)
            st.caption("Open them in Explore → Edit and add their inputs, or use AI: suggest inputs.")
        else:
            st.success("Every result can be traced to its inputs.")
    with c2:
        st.markdown("#### 🧫 Raw files not used by anything yet")
        orp = vault.orphans()
        if orp:
            st.dataframe(nodes_df(orp)[["id", "title", "experiment", "assay", "date"]], hide_index=True)
        else:
            st.info("All raw files feed into something.")
    st.markdown("#### Recent activity")
    for h in vault.history(12):
        st.caption(f"`{h['commit']}` {h['date'][:19]} — {h['message']}")
    if nodes:
        full = st.toggle("Show the full vault graph") if len(nodes) > 30 else True
        st.markdown("#### Vault graph" if full else "#### Latest 30 nodes")
        st.graphviz_chart(vault.to_dot(nodes if full else nodes[-30:]), width="stretch")


def experiment_board(vault, exp):
    nodes = vault.search(experiment=exp)
    st.caption("EXPERIMENTS / WORKSPACE")
    st.title(exp)
    results = [n for n in nodes if n.type not in ("raw", "note")]
    missing = [n for n in results if not vault.root_sources(n.id)]
    unused = [n for n in nodes if n.type == "raw" and not vault.children(n.id)]
    a, b, c = st.columns(3)
    a.metric("Results traceable to raw data", f"{len(results)-len(missing)} of {len(results)}", border=True)
    b.metric("Needs attention", len(missing), border=True)
    c.metric("Unused raw files", len(unused), border=True)
    selected = st.session_state.get("board_node", "")
    related = {n.id for n in vault.lineage_subgraph(selected)} if any(n.id == selected for n in nodes) else set()
    if st.button("Add a result", type="primary"):
        st.session_state["result_drawer"] = True
    board = st.container()
    if st.session_state.get("result_drawer"):
        board, drawer = st.columns([2, 1])
        with drawer.container(border=True):
            st.subheader("Add a result")
            result_form(vault, exp)
            if st.button("Close result panel"):
                st.session_state["result_drawer"] = False
                st.rerun()
    with board:
        lanes = [("raw","🟠 Raw data"), ("processed","🔵 Processed"), ("figure","🟢 Figures"), ("conclusion","🟣 Conclusions")]
        for col, (kind, label) in zip(st.columns(4), lanes):
            with col:
                st.markdown(f"**{label}**")
                for n in nodes:
                    if n.type == kind:
                        status = "Unused" if n in unused else "Needs inputs" if n in missing else n.status.title()
                        if st.button(f"{n.id} · {status}\n\n{n.title}", key=f"card_{n.id}", width="stretch",
                                     type="primary" if n.id in related else "secondary"):
                            st.session_state.update(board_node=n.id, board_edit="")
                            st.rerun()
                        if n in missing and st.button("Fix inputs", key=f"fix_inputs_{n.id}"):
                            st.session_state.update(board_node=n.id, board_edit=n.id)
                            st.rerun()
        notes = [n for n in nodes if n.type == "note"]
        if notes:
            with st.expander("Experiment notes", expanded=True):
                for n in notes:
                    if st.button(node_label(n), key=f"note_card_{n.id}"):
                        st.session_state.update(board_node=n.id, board_edit="")
                        st.rerun()
        if related:
            record = vault.get(selected)
            st.subheader(record.title)
            if record.type == "note":
                render_preview(vault, record)
            st.graphviz_chart(vault.to_dot(vault.lineage_subgraph(selected), highlight=selected), width="stretch")
            st.download_button("Export provenance", vault.provenance_report(selected), file_name=f"{selected}-provenance.md")
            if vault.get(selected).type in ("figure", "conclusion"):
                figure_package(vault, selected)
            with st.expander("Edit metadata and inputs", expanded=st.session_state.get("board_edit") == selected):
                edit_form(vault, vault.get(selected), "board")


def figure_package(vault, selected):
    if st.button("Prepare figure package", help="Include upstream figures, processed files, raw hashes, and the provenance report."):
        nodes = [*vault.ancestors(selected), vault.get(selected)]
        with tempfile.SpooledTemporaryFile(max_size=8*1024*1024) as stream:
            with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as archive:
                archive.writestr("provenance.md", vault.provenance_report(selected))
                originals = [{"id": n.id, "path": f.path, "sha256": f.sha256} for n in nodes if n.type == "raw" for f in n.files]
                archive.writestr("raw-hashes.json", json.dumps(originals, indent=2, ensure_ascii=False))
                for n in nodes:
                    if n.type != "raw":
                        for f in n.files:
                            archive.write(vault.abs_path(f.path), f.path)
            stream.seek(0)
            st.download_button("Download figure package", stream.read(), file_name=f"{selected}-figure-package.zip",
                               mime="application/zip", on_click="ignore")


def page_import():
    vault = get_vault()
    show_flash()
    st.title("📥 Import raw data")
    st.markdown("Raw files are copied into the vault, hashed (SHA-256), made read-only and committed. "
                "Identical files are detected and never duplicated.")
    tab_inbox, tab_upload, tab_path = st.tabs(["Inbox folder", "Upload", "From path on disk"])
    with tab_inbox:
        st.code(str(vault.inbox_dir), language=None)
        st.markdown("Drop files here any time — put them inside a sub-folder to set the experiment name "
                    "(e.g. `inbox/KO_qPCR_2026-11/run3.xlsx`).")
        c1, c2 = st.columns(2)
        if c1.button("📂 Open inbox folder"):
            open_in_explorer(vault.inbox_dir)
        if c2.button("⚙ Process inbox", type="primary"):
            res = vault.process_inbox()
            if not res:
                st.info("Inbox is empty.")
            else:
                st.session_state["last_import"] = [n.id for n, c, _ in res if c]
                for n, created, name in res:
                    (st.success if created else st.warning)(
                        f"{'NEW' if created else 'DUPLICATE of'} {n.id} — {name}")
    with tab_upload:
        ups = st.file_uploader("Choose files", accept_multiple_files=True, key="raw_up")
        c1, c2, c3 = st.columns(3)
        exps = vault.experiments()
        exp = c1.selectbox("Experiment", [""] + exps + ["➕ new…"], key="up_exp")
        exp_new = c1.text_input("New experiment", key="up_exp_new") if exp == "➕ new…" else ""
        assay = c2.selectbox("Assay (blank = auto-guess)", [""] + ASSAYS, key="up_assay")
        tags = c3.text_input("Tags", key="up_tags")
        if st.button("Import uploaded files", type="primary", disabled=not ups):
            ids = []
            for p, label in save_uploads(ups):
                n, created = vault.import_raw(p, experiment=exp_new or (exp if exp != "➕ new…" else ""),
                                              assay=assay, tags=[t.strip() for t in tags.split(",") if t.strip()],
                                              move=True, original_path=label)
                (st.success if created else st.warning)(f"{'NEW' if created else 'DUPLICATE of'} {n.id} — {p.name}")
                if created:
                    ids.append(n.id)
            st.session_state["last_import"] = ids
    with tab_path:
        st.markdown("Paste file or folder paths (one per line). Folders are imported recursively. "
                    "Use this for large microscopy files — nothing goes through the browser.")
        paths = st.text_area("Paths", height=120, placeholder=r"D:\sample-data\image.lif")
        c1, c2, c3, c4 = st.columns(4)
        exp = c1.selectbox("Experiment", [""] + vault.experiments() + ["➕ new…"], key="path_exp")
        exp_new = c1.text_input("New experiment", key="path_exp_new") if exp == "➕ new…" else ""
        assay = c2.selectbox("Assay (blank = auto-guess)", [""] + ASSAYS, key="path_assay")
        tags = c3.text_input("Tags", key="path_tags")
        move = c4.checkbox("Move (delete source after copy)", value=False)
        if st.button("Import from paths", type="primary", disabled=not paths.strip()):
            files = expand_paths(paths)
            ids = []
            prog = st.progress(0.0)
            for i, f in enumerate(files):
                try:
                    n, created = vault.import_raw(f, experiment=exp_new or (exp if exp != "➕ new…" else ""),
                                                  assay=assay, tags=[t.strip() for t in tags.split(",") if t.strip()],
                                                  move=move)
                    (st.success if created else st.warning)(f"{'NEW' if created else 'DUPLICATE of'} {n.id} — {f.name}")
                    if created:
                        ids.append(n.id)
                except VaultError as e:
                    st.error(f"{f}: {e}")
                prog.progress((i + 1) / max(len(files), 1))
            st.session_state["last_import"] = ids

    ids = st.session_state.get("last_import") or []
    if ids:
        st.divider()
        st.markdown(f"#### Just imported ({len(ids)}) — add details now")
        if ai_available(vault) and st.button("✨ AI: suggest metadata for all just-imported files"):
            prog = st.progress(0.0)
            for i, nid in enumerate(ids):
                try:
                    sugg, _ = ai.suggest_metadata(vault, vault.get(nid))
                    if sugg:
                        vault.update(nid, **sugg)
                        st.success(f"{nid}: {sugg.get('title', '')}")
                    else:
                        st.warning(f"{nid}: no usable suggestion")
                except Exception as e:
                    st.error(f"{nid}: {e}")
                prog.progress((i + 1) / len(ids))
        for nid in ids:
            if vault.has(nid):
                with st.expander(node_label(vault.get(nid)), expanded=len(ids) == 1):
                    node_detail(vault, nid, key="imp")


def page_derive():
    vault = get_vault()
    show_flash()
    st.title("🧮 Add a result")
    st.markdown("Record something you made **from** existing nodes: normalized data, a figure, a conclusion. "
                "Linking the inputs is what makes it traceable later.")
    choices = [""] + vault.experiments()
    initial = st.session_state.get("experiment", "")
    exp = st.selectbox("Experiment (blank = inherit from inputs)", choices,
                       index=choices.index(initial) if initial in choices else 0)
    result_form(vault, exp)


def result_form(vault, exp):
    ntype = st.radio("Type", ["processed", "figure", "conclusion", "note"], horizontal=True,
                     format_func=lambda t: f"{TYPE_ICON[t]} {t}")
    opts = node_options(vault)
    local_only = exp and not st.toggle("Include inputs from other experiments")
    if local_only:
        opts = {label: nid for label, nid in opts.items() if vault.get(nid).experiment == exp}
    previous = max((n for n in vault.search(experiment=exp) if exp and n.type == ntype and (n.method or n.params)),
                   key=lambda n: n.updated, default=None)
    if previous:
        st.caption(f"Method and parameters reused from {previous.id}. Edit them for this result.")
    default_inputs = [k for k, v in opts.items() if v in st.session_state.get("prefill_inputs", [])]
    draft = f"derive_{exp}_{ntype}_{st.session_state.get('draft_number', 0)}"
    title = st.text_input("Title *", key=draft+"_title", placeholder="e.g. Fig 2a — relative expression")
    input_key = draft+"_inputs"
    if ai_available(vault) and st.button("Suggest inputs from title", disabled=not title.strip()):
        with st.spinner("Checking candidate inputs…"):
            try:
                allowed = set(opts.values())
                ids, _ = ai.suggest_links(vault, Node("draft", ntype, title, experiment=exp), allowed=allowed)
                labels = [label for label, nid in opts.items() if nid in ids]
                manual = st.session_state.get(input_key, default_inputs)
                st.session_state[input_key] = list(dict.fromkeys([*manual, *labels]))
                st.caption(f"{len(labels)} suggested inputs. Review the selection before creating the result.")
            except Exception as e:
                st.error(f"Input suggestions unavailable: {e}")
    with st.form(draft):
        inputs = st.multiselect("Inputs * (what you used to make this)", list(opts.keys()),
                                default=default_inputs if input_key not in st.session_state else None, key=input_key)
        method = st.text_input("Method", value=previous.method if previous else "", placeholder="Describe how this result was made")
        params_txt = st.text_area("Parameters (key = value per line, or JSON)", value=params_text(previous.params) if previous else "", height=70,
                                  placeholder="ref_gene = GAPDH\nthreshold = 0.2")
        text = st.text_area("Text (conclusion / note body)", height=100) if ntype in ("conclusion", "note") else ""
        c1, c2 = st.columns(2)
        ups = c1.file_uploader("Result file(s) — figure image, processed table, script…", accept_multiple_files=True)
        paths = c2.text_area("…or paths on disk (one per line)", height=100)
        c2, c3, c4 = st.columns(3)
        assay = c2.selectbox("Assay", [""] + ASSAYS)
        tags = c3.text_input("Tags")
        status = c4.selectbox("Status", ["draft", "final"])
        sup_opts = node_options(vault, types=(ntype,))
        sup = st.selectbox("Supersedes (optional: older version this replaces)", [""] + list(sup_opts.keys()))
        submitted = st.form_submit_button("➕ Create", type="primary")
    if submitted:
        if not title.strip():
            st.error("Title is required.")
            return
        if not inputs:
            st.error("Pick at least one input — otherwise this result cannot be traced.")
            return
        try:
            files: list = save_uploads(ups)
            files += [(p, "") for p in expand_paths(paths)]
            node = vault.derive(ntype, title.strip(), [opts[k] for k in inputs], method=method,
                                params=parse_params(params_txt), files=files, text=text,
                                experiment=exp, assay=assay,
                                tags=[t.strip() for t in tags.split(",") if t.strip()],
                                supersedes=sup_opts.get(sup, ""), status=status, move=False)
            st.session_state.pop("prefill_inputs", None)
            st.session_state["selected"] = node.id
            st.session_state["board_node"] = node.id
            st.session_state["draft_number"] = st.session_state.get("draft_number", 0) + 1
            st.session_state["result_drawer"] = False
            rerun_with(f"Created {node.id} — {node.title}")
        except (VaultError, json.JSONDecodeError) as e:
            st.error(str(e))


def page_explore():
    vault = get_vault()
    show_flash()
    st.title("🔎 Explore")
    with st.container(border=True):
        c1, c2, c3, c4, c5, c6 = st.columns([2, 1, 1, 1, 1, 1])
        q = c1.text_input("Search (id, title, description, file name, original path…)")
        ntype = c2.selectbox("Type", [""] + list(NODE_TYPES))
        exp = c3.selectbox("Experiment", [""] + vault.experiments())
        assay = c4.selectbox("Assay", [""] + ASSAYS)
        tag = c5.selectbox("Tag", [""] + vault.all_tags())
        status = c6.selectbox("Status", ["", "draft", "final", "deprecated"])
    nodes = vault.search(q, ntype, exp, assay, tag, status)
    st.caption(f"{len(nodes)} node(s)")
    df = nodes_df(list(reversed(nodes)))
    ev = st.dataframe(df, hide_index=True, on_select="rerun", selection_mode="single-row",
                      width="stretch", height=min(400, 40 + 35 * max(len(df), 1)),
                      column_config={"summary": st.column_config.TextColumn(width="large")})
    if ev.selection.rows:
        st.session_state["selected"] = df.iloc[ev.selection.rows[0]]["id"]
    if nodes and st.toggle("Show graph of filtered nodes", value=len(nodes) <= 60):
        st.graphviz_chart(vault.to_dot(nodes, highlight=st.session_state.get("selected", "")),
                          width="stretch")
    sel = st.session_state.get("selected")
    if sel and vault.has(sel):
        st.divider()
        c1, c2 = st.columns([5, 1])
        if c2.button("➕ Make result from this"):
            st.session_state["prefill_inputs"] = [sel]
            st.switch_page(PAGES["derive"])
        node_detail(vault, sel, key="x")
    else:
        st.info("Select a row to see details, lineage links, and edit metadata.")


def page_trace():
    vault = get_vault()
    show_flash()
    st.title("🧭 Trace back to the original data")
    opts = node_options(vault)
    if not opts:
        st.info("Vault is empty.")
        return
    inv = {v: k for k, v in opts.items()}
    sel = st.session_state.get("selected")
    pick = st.selectbox("Pick a result (figure / conclusion / anything)", list(opts.keys()),
                        index=list(opts.keys()).index(inv[sel]) if sel in inv else 0)
    nid = opts[pick]
    st.session_state["selected"] = nid
    n = vault.get(nid)
    raws = vault.root_sources(nid)
    anc = vault.ancestors(nid)
    desc = vault.descendants(nid)
    c1, c2, c3 = st.columns(3)
    c1.metric("Raw source files", len(raws))
    c2.metric("Processing steps", len([a for a in anc if a.type != "raw"]))
    c3.metric("Downstream results", len(desc))
    if n.type != "raw" and not raws:
        st.error("This result has no raw file in its lineage — it cannot be traced to original data. "
                 "Edit it (Explore page) and add inputs.")
    st.graphviz_chart(vault.to_dot(vault.lineage_subgraph(nid), highlight=nid), width="stretch")
    if raws:
        st.markdown("#### 🧫 Original files behind this result")
        for r in raws:
            with st.container(border=True):
                a, b = st.columns([1, 3])
                with a:
                    th = r.meta.get("thumbnail")
                    if th and vault.abs_path(th).exists():
                        st.image(str(vault.abs_path(th)))
                    else:
                        st.markdown(f"### {TYPE_ICON['raw']}")
                with b:
                    st.markdown(f"**{r.id} — {r.title}**  \n{r.experiment or ''} · {r.assay or ''} · {r.date}")
                    for f in r.files:
                        st.code(f"{f.path}\nsha256 {f.sha256}\noriginal: {f.original_path}\n"
                                f"instrument file date: {f.original_mtime}", language=None)
                    cc1, cc2 = st.columns(2)
                    if cc1.button("📂 Show file", key=f"tr_open_{r.id}"):
                        open_in_explorer(vault.abs_path(r.files[0].path))
                    if cc2.button("🔎 Details", key=f"tr_det_{r.id}"):
                        st.session_state["selected"] = r.id
                        st.switch_page(PAGES["explore"])
    md = vault.provenance_report(nid)
    st.markdown("#### 📄 Provenance report (paste into your methods / data availability)")
    st.download_button("⬇ Download report (.md)", data=md, file_name=f"provenance_{nid}.md", mime="text/markdown")
    with st.expander("Preview report"):
        st.markdown(md)


def page_history():
    vault = get_vault()
    st.title("🕘 History")
    st.caption("Every import, link and edit is a git commit inside the vault — nothing is ever silently lost.")
    hist = vault.history(300)
    if hist:
        st.dataframe(pd.DataFrame(hist), hide_index=True, width="stretch")
    else:
        st.info("No commits yet.")
    st.markdown("#### 🔏 Integrity check")
    if st.button("Verify all stored files against their recorded hashes"):
        probs = vault.verify()
        if probs:
            st.error(f"{len(probs)} problem(s)")
            st.dataframe(pd.DataFrame(probs, columns=["node", "file", "problem"]), hide_index=True)
        else:
            st.success("All files match their recorded SHA-256. Your originals are intact.")


def page_settings():
    vault = get_vault()
    show_flash()
    st.title("⚙ Settings")
    st.markdown("#### Vault location")
    cur = vault.root.relative_to(APP_DIR).as_posix() if vault.root.is_relative_to(APP_DIR) else str(vault.root)
    new_root = st.text_input("Vault folder (a git repo is created here; can be on an external drive or synced folder)", cur,
                             help="Relative paths such as vault are relative to the app folder and move with it.")
    if st.button("Use this folder") and new_root.strip() and new_root.strip() != cur:
        path = Path(new_root.strip()).expanduser()
        path = (APP_DIR / path).resolve()
        saved = path.relative_to(APP_DIR).as_posix() if path.is_relative_to(APP_DIR) else new_root.strip()
        APP_CONFIG.write_text(json.dumps({"vault": saved}, indent=2), encoding="utf-8")
        rerun_with(f"Vault set to {saved}")
    cfg = vault.config
    st.markdown("#### Git")
    c1, c2, c3 = st.columns(3)
    autocommit = c1.checkbox("Auto-commit every change", cfg.get("git_autocommit", True))
    maxmb = c2.number_input("Do not commit files larger than (MB)", 1, 100000, int(cfg.get("git_max_file_mb", 100)),
                            help="Large files stay in the vault folder and are hash-verified, but are excluded from git to keep the repo small.")
    lock = c3.checkbox("Make raw files read-only", cfg.get("lock_raw_files", True))
    st.markdown("#### AI assist (optional)")
    found = ai.available_backends()
    st.caption("Available: " + (", ".join(ai.backend_label(b) for b in found) or "none"))
    choices = ["auto", "bridge", "codex", "claude", "custom", "none"]
    backend = st.selectbox("Backend", choices, format_func=ai.backend_label,
                           index=choices.index(cfg.get("ai_backend", "auto")) if cfg.get("ai_backend") in choices else 0)
    if backend in ("auto", "bridge"):
        if ai.bridge_installed():
            if st.button("🩺 Check Codex via Local Agent Bridge (free, no usage)"):
                d = ai.bridge_diagnose(vault)
                (st.success if d.get("ok") else st.error)(
                    f"{d.get('message')} — {d.get('version') or ''} · auth: {d.get('authentication_method') or '-'} "
                    f"· billing: {d.get('billing_kind') or '-'}" + (f" · code: {d.get('failure_code')}" if d.get("failure_code") else ""))
            st.caption("Runs in Codex's read-only sandbox on a small staging copy of the node's files "
                       "(≤ 60 MB each) under `.labnote/ai/`; your originals and the rest of the vault are never exposed. "
                       "Uses your ChatGPT subscription, never an API key.")
        else:
            st.warning("Local Agent Bridge is not installed in this Python. Install with:  "
                       f"`{ai.bridge_install_hint()}`")
    c1, c2 = st.columns(2)
    model = c1.text_input("Model override (optional; blank = agent default)", cfg.get("ai_model", ""))
    timeout = c2.number_input("Timeout per request (s)", 30, 3600, int(cfg.get("ai_timeout_seconds", 300)))
    custom = st.text_input("Custom command (reads prompt on stdin, prints answer)", cfg.get("ai_custom_command", ""),
                           disabled=backend != "custom")
    if st.button("Save settings", type="primary"):
        vault.set_config(git_autocommit=autocommit, git_max_file_mb=int(maxmb), lock_raw_files=lock,
                         ai_backend=backend, ai_model=model, ai_custom_command=custom,
                         ai_timeout_seconds=int(timeout))
        _backends_cached.clear()
        rerun_with("Settings saved")
    st.markdown("#### Working with a local agent directly")
    st.markdown(f"Open the vault folder in Cursor / Codex / Claude Code — it contains an `AGENTS.md` describing the "
                f"schema and CLI, so you can say things like *\"import everything in inbox and fill in good titles\"* "
                f"or *\"link F0007 to the qPCR runs from November\"*.\n\n"
                f"CLI: `python -m labnote.cli --vault \"{vault.root}\" --help`")


PAGES = {
    "overview": st.Page(page_overview, title="Overview", icon="🏠", default=True),
    "import": st.Page(page_import, title="Import raw", icon="📥"),
    "derive": st.Page(page_derive, title="Add result", icon="🧮"),
    "explore": st.Page(page_explore, title="Explore", icon="🔎"),
    "trace": st.Page(page_trace, title="Trace", icon="🧭"),
    "history": st.Page(page_history, title="History", icon="🕘"),
    "settings": st.Page(page_settings, title="Settings", icon="⚙️"),
}

pg = st.navigation(list(PAGES.values()))
with st.sidebar:
    st.subheader("Experiments")
    v = get_vault()
    def open_experiment(name):
        st.session_state.update(experiment=name, board_node="", board_edit="", result_drawer=False)
        st.switch_page(PAGES["overview"])
    if st.button("All experiments", width="stretch"):
        open_experiment("")
    for name in v.experiments():
        if st.button(name, key=f"experiment_{name}", width="stretch"):
            open_experiment(name)
    pending = sum(p.is_file() and p.name != "README.txt" and "_duplicates" not in p.parts for p in v.inbox_dir.rglob("*"))
    if pending and st.button(f"Inbox · {pending} new"):
        st.switch_page(PAGES["import"])
    if "sample_vault" in st.session_state:
        st.caption("Sample vault · separate from your data")
        if st.button("Return to my vault"):
            del st.session_state["sample_vault"]
            st.session_state.pop("_sample_directory").cleanup()
            open_experiment("")
pg.run()
