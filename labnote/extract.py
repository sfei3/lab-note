"""Best-effort metadata extraction and thumbnails for common lab file types.

Everything here is optional: failures are swallowed and recorded as a note so
import never fails because a file could not be parsed.
"""

from __future__ import annotations

import csv
import gzip
import io
import json
from pathlib import Path
from typing import Optional

IMAGE_EXT = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".gif", ".webp"}
TABLE_EXT = {".csv", ".tsv", ".txt", ".xls", ".xlsx", ".xlsm"}
SEQ_EXT = {".fasta", ".fa", ".fastq", ".fq", ".ab1", ".gb", ".gbk", ".sam", ".bam", ".vcf"}
MICROSCOPY_EXT = {".lif", ".czi", ".nd2", ".oib", ".oif", ".lsm", ".ims"}
DOC_EXT = {".pdf", ".docx", ".pptx", ".md"}

PREVIEW_BYTES = 64 * 1024


def _ext(path: Path) -> str:
    name = path.name.lower()
    if name.endswith(".fastq.gz") or name.endswith(".fq.gz"):
        return ".fastq"
    if name.endswith(".fasta.gz") or name.endswith(".fa.gz"):
        return ".fasta"
    return path.suffix.lower()


def extract_metadata(path: Path) -> dict:
    meta: dict = {"ext": _ext(path), "size": path.stat().st_size}
    try:
        ext = meta["ext"]
        if ext in IMAGE_EXT:
            meta.update(_image_meta(path))
        elif ext in {".xls", ".xlsx", ".xlsm"}:
            meta.update(_excel_meta(path))
        elif ext in {".csv", ".tsv", ".txt"}:
            meta.update(_text_table_meta(path))
        elif ext in {".fasta", ".fa", ".fastq", ".fq"}:
            meta.update(_seq_meta(path, ext))
        elif ext == ".ab1":
            meta["kind"] = "sanger_trace"
        elif ext in MICROSCOPY_EXT:
            meta["kind"] = "proprietary_microscopy"
            meta["note"] = "Proprietary format; open with the vendor software or bioformats."
        elif ext in {".json"}:
            meta.update(_json_meta(path))
        elif ext == ".md":
            meta["preview"] = path.read_text(encoding="utf-8", errors="replace")[:2000]
    except Exception as e:  # pragma: no cover - defensive
        meta["extract_error"] = f"{type(e).__name__}: {e}"
    return meta


def _image_meta(path: Path) -> dict:
    from PIL import Image
    Image.MAX_IMAGE_PIXELS = None
    out: dict = {"kind": "image"}
    with Image.open(path) as im:
        out["width"], out["height"] = im.size
        out["mode"] = im.mode
        out["format"] = im.format
        n = getattr(im, "n_frames", 1)
        if n and n > 1:
            out["frames"] = n
        try:
            exif = im.getexif()
            if exif:
                picked = {}
                for tag, name in ((271, "make"), (272, "model"), (306, "datetime"),
                                  (305, "software"), (270, "image_description")):
                    if tag in exif:
                        picked[name] = str(exif[tag])[:200]
                if picked:
                    out["exif"] = picked
        except Exception:
            pass
        info = {k: str(v)[:300] for k, v in (im.info or {}).items()
                if isinstance(v, (str, int, float)) and k not in ("icc_profile", "exif")}
        if info:
            out["info"] = info
    return out


def _excel_meta(path: Path) -> dict:
    import pandas as pd
    out: dict = {"kind": "spreadsheet", "sheets": {}}
    xls = pd.ExcelFile(path)
    for name in xls.sheet_names[:20]:
        df = xls.parse(name, header=None, nrows=200)
        rows, cols = df.shape
        head = df.head(6).fillna("").astype(str).values.tolist()
        out["sheets"][name] = {"rows_sampled": int(rows), "cols": int(cols),
                               "head": [[c[:40] for c in r[:12]] for r in head]}
    out["sheet_names"] = xls.sheet_names
    return out


def _text_table_meta(path: Path) -> dict:
    raw = path.read_bytes()[:PREVIEW_BYTES]
    for enc in ("utf-8-sig", "utf-16", "latin-1"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        return {"kind": "binary_or_unknown"}
    lines = text.splitlines()
    out: dict = {"kind": "text", "preview": "\n".join(lines[:15])[:2000]}
    try:
        dialect = csv.Sniffer().sniff("\n".join(lines[:20]), delimiters=",\t;")
        reader = csv.reader(io.StringIO("\n".join(lines[:50])), dialect)
        rows = list(reader)
        if rows and len(rows[0]) > 1:
            out["kind"] = "table"
            out["delimiter"] = dialect.delimiter
            out["columns"] = [c[:40] for c in rows[0][:40]]
            out["n_columns"] = len(rows[0])
    except csv.Error:
        pass
    # count lines if the file is small enough (< 50 MB)
    if path.stat().st_size < 50 * 1024 * 1024:
        with open(path, "rb") as f:
            out["n_lines"] = sum(1 for _ in f)
    # qPCR exports (QuantStudio / Bio-Rad / LightCycler) often have a header block
    low = text.lower()
    for key in ("ct", "cq", "well", "sample name", "target name", "amplification"):
        if key in low:
            out["looks_like"] = "qPCR_export"
            break
    return out


def _seq_meta(path: Path, ext: str) -> dict:
    out: dict = {"kind": "sequence"}
    opener = gzip.open if path.name.lower().endswith(".gz") else open
    n_records, n_lines, first = 0, 0, ""
    limit = 5_000_000  # lines; keep import fast for large fastq
    with opener(path, "rt", encoding="utf-8", errors="replace") as f:
        for line in f:
            n_lines += 1
            if not first and line.strip():
                first = line.strip()[:200]
            if ext in (".fasta", ".fa") and line.startswith(">"):
                n_records += 1
            if n_lines >= limit:
                out["truncated"] = True
                break
    if ext in (".fastq", ".fq"):
        n_records = n_lines // 4
    out["records"] = n_records
    out["first_header"] = first
    return out


def _json_meta(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8", errors="replace")[:200_000])
    return {"kind": "json", "top_keys": list(data.keys())[:30] if isinstance(data, dict) else "list"}


def guess_assay(path: Path, meta: dict) -> str:
    name = path.name.lower()
    ext = meta.get("ext", "")
    if ext in MICROSCOPY_EXT or "confocal" in name or ext in (".lsm",):
        return "confocal"
    if meta.get("looks_like") == "qPCR_export" or "qpcr" in name or "_ct" in name or "cq" in name:
        return "qPCR"
    if ext in SEQ_EXT or ext in (".fasta", ".fastq"):
        return "sequencing"
    if any(k in name for k in ("western", "blot", "wb_", "_wb")):
        return "western"
    if any(k in name for k in ("fcs", "flow", "facs")):
        return "flow"
    if ext in IMAGE_EXT:
        return "microscopy"
    if ext in (".py", ".r", ".m", ".ipynb"):
        return "script"
    return ""


def make_thumbnail(path: Path, dest: Path, size: int = 320) -> Optional[Path]:
    if _ext(path) not in IMAGE_EXT:
        return None
    try:
        from PIL import Image
        Image.MAX_IMAGE_PIXELS = None
        with Image.open(path) as im:
            im.seek(0)
            if im.mode not in ("RGB", "L"):
                try:
                    im = im.convert("RGB")
                except Exception:
                    # 16-bit microscopy TIFF: autoscale to 8-bit
                    import numpy as np
                    arr = np.asarray(im, dtype="float64")
                    lo, hi = arr.min(), arr.max()
                    arr = (arr - lo) / (hi - lo or 1) * 255
                    im = Image.fromarray(arr.astype("uint8"))
            im.thumbnail((size, size))
            dest.parent.mkdir(parents=True, exist_ok=True)
            im.save(dest, "JPEG", quality=85)
        return dest
    except Exception:
        return None


def summary_line(meta: dict) -> str:
    """One-line human summary used in tables and AI prompts."""
    kind = meta.get("kind", meta.get("ext", ""))
    bits = [str(kind)]
    if "width" in meta:
        bits.append(f"{meta['width']}x{meta['height']} {meta.get('mode', '')}")
        if meta.get("frames"):
            bits.append(f"{meta['frames']} frames")
    if "sheet_names" in meta:
        bits.append(f"sheets: {', '.join(meta['sheet_names'][:5])}")
    if "columns" in meta:
        bits.append("cols: " + ", ".join(meta["columns"][:8]))
    if "records" in meta:
        bits.append(f"{meta['records']:,} records")
    if "n_lines" in meta:
        bits.append(f"{meta['n_lines']:,} lines")
    return " · ".join(b for b in bits if b)
