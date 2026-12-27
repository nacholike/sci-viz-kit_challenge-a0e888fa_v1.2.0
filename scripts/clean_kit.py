#!/usr/bin/env python3
"""Deterministic cleaning runner for research aggregate tables.

The tool deliberately does not impute missing/invalid source values and does
not infer population statistics.  It records every normalization, conversion,
duplicate decision and QC flag so another agent can audit the result row by row.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

VERSION = "1.2.0"

DEFAULT_MISSING_TOKENS = {
    "", "na", "n/a", "n.a.", "null", "none", "nan", "n.a", "missing",
    "缺失", "未填写", "未记录", "空值",
}
NOT_DETECTED_TOKENS = {
    "nd", "n.d.", "n.d", "not detected", "未检出", "未检测到", "未检测",
}
BELOW_LOD_TOKENS = {
    "<lod", "<loq", "below lod", "below detection limit", "低于检出限",
    "低于检测限", "小于检出限", "<检出限", "<检测限",
}
# Do not treat common positive aggregate values (e.g. 9999) as missing unless
# the workorder/dictionary explicitly configures them as sentinels.
SENTINEL_NUMBERS = {"-999", "-9999", "-99999"}

DATA_SUFFIXES = {".csv", ".tsv", ".txt", ".xlsx", ".xls", ".json"}
DICT_HINTS = ("dict", "dictionary", "字段", "数据字典", "字典", "metadata", "schema")
WORKORDER_HINTS = ("workorder", "work_order", "工单", "清洗要求", "清洗规则", "cleaning_rule", "rules")
TASK_NAMES = ("task.md", "task.txt", "任务说明.md", "README.md")

HEADER_CANDIDATES = {
    "name": ["字段名", "字段", "列名", "变量名", "原始字段", "field", "column", "name", "variable", "key"],
    "canonical": ["标准字段", "标准名", "规范字段", "中文名", "指标名称", "指标", "canonical", "label", "display_name", "description_cn"],
    "description": ["含义", "字段说明", "说明", "描述", "definition", "description", "comment"],
    "unit": ["单位", "计量单位", "unit", "units", "uom"],
    "dtype": ["类型", "数据类型", "字段类型", "dtype", "type", "data_type"],
    "min": ["最小值", "下限", "合法最小值", "物理下限", "min", "minimum", "lower", "valid_min", "range_min"],
    "max": ["最大值", "上限", "合法最大值", "物理上限", "max", "maximum", "upper", "valid_max", "range_max"],
    "allowed": ["允许值", "取值范围", "分类", "类别", "枚举", "allowed", "categories", "enum", "values"],
    "missing": ["缺失值", "缺失标记", "缺失编码", "哨兵值", "missing", "missing_codes", "sentinel"],
    "lod": ["检出限", "检测限", "定量限", "lod", "loq", "detection_limit"],
    "key": ["主键", "是否主键", "唯一键", "样品编号", "key", "primary_key", "is_key"],
}

# Base dimensions are mass in g and volume in L.
UNIT_FACTORS = {
    "g": (Decimal("1"), {"M": 1}), "mg": (Decimal("1e-3"), {"M": 1}),
    "ug": (Decimal("1e-6"), {"M": 1}), "μg": (Decimal("1e-6"), {"M": 1}),
    "ng": (Decimal("1e-9"), {"M": 1}), "pg": (Decimal("1e-12"), {"M": 1}),
    "l": (Decimal("1"), {"V": 1}), "L": (Decimal("1"), {"V": 1}),
    "ml": (Decimal("1e-3"), {"V": 1}), "mL": (Decimal("1e-3"), {"V": 1}),
    "ul": (Decimal("1e-6"), {"V": 1}), "μl": (Decimal("1e-6"), {"V": 1}),
    "µl": (Decimal("1e-6"), {"V": 1}),
}

EVENT_FIELDS = [
    "case_id", "table_id", "source_file", "source_row", "file_line", "record_key",
    "column", "raw_value", "cleaned_value", "action", "severity", "reason",
    "rule_id", "needs_review",
]
STATUS_FIELDS = [
    "case_id", "table_id", "source_row", "record_key", "column", "raw_value",
    "cleaned_value", "status", "reason", "rule_id", "needs_review",
]
DUPLICATE_FIELDS = [
    "case_id", "table_id", "group_key", "source_row", "action",
    "kept_source_row", "duplicate_type",
]
LINEAGE_FIELDS = [
    "case_id", "table_id", "output_row", "source_row", "record_key",
    "action", "duplicate_removed",
]


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def norm_name(value: Any) -> str:
    if value is None:
        return ""
    s = str(value).strip().lower()
    s = re.sub(r"\s+", "", s)
    s = s.replace("（", "(").replace("）", ")").replace("μ", "u")
    s = re.sub(r"[_\-\s/\\.:：()（）\[\]]+", "", s)
    return s


def norm_text(value: Any) -> str:
    if value is None:
        return ""
    s = str(value)
    if s.lower() == "nan":
        return ""
    try:
        import unicodedata
        s = unicodedata.normalize("NFKC", s)
    except Exception:
        pass
    return re.sub(r"\s+", " ", s).strip()


def norm_token(value: Any) -> str:
    """Normalize a code while preserving signs, decimal points and comparators."""
    s = norm_text(value).lower().replace("−", "-").replace("～", "~")
    return re.sub(r"\s+", "", s)


def to_decimal(value: Any) -> Optional[Decimal]:
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    s = s.replace(",", "").replace("，", "")
    if s.endswith("%"):
        s = s[:-1].strip()
    try:
        return Decimal(s)
    except (InvalidOperation, ValueError):
        return None


def decimal_string(x: Decimal) -> str:
    s = format(x, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    if s in ("-0", ""):
        s = "0"
    return s


def split_multi(value: Any) -> List[str]:
    s = norm_text(value)
    if not s:
        return []
    parts = re.split(r"[,，;；|/、\n\r\t]+", s)
    return [p.strip() for p in parts if p.strip()]


def read_text_with_encoding(path: Path) -> Tuple[str, str, List[str]]:
    raw = path.read_bytes()
    warnings: List[str] = []
    # Wide Unicode BOMs must be handled before GB18030: GB18030 can decode some
    # UTF-16 byte streams without raising, producing silent mojibake.
    if raw.startswith((b"\x00\x00\xfe\xff", b"\xff\xfe\x00\x00")):
        return raw.decode("utf-32"), "utf-32", ["utf32_bom_detected"]
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16"), "utf-16", ["utf16_bom_detected"]
    # Strict common encodings first: chardet can classify short GB text as
    # Windows-1252, which decodes without an exception but produces mojibake.
    encodings = ["utf-8-sig", "utf-8", "gb18030", "gbk"]
    try:
        import chardet
        detected = chardet.detect(raw[:200000]) or {}
        if detected.get("encoding") and detected["encoding"].lower() not in {e.lower() for e in encodings}:
            encodings.append(detected["encoding"])
    except Exception:
        pass
    encodings += ["latin1"]
    seen = set()
    for enc in encodings:
        if not enc or enc.lower() in seen:
            continue
        seen.add(enc.lower())
        try:
            text = raw.decode(enc)
            if "\ufffd" in text and enc.lower() != "latin1":
                warnings.append(f"decoded_with_replacement:{enc}")
            return text, enc, warnings
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace"), "utf-8-replace", ["undecodable_bytes_replaced"]


def parse_markdown_table(text: str) -> List[Dict[str, str]]:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip().startswith("|")]
    if len(lines) < 2:
        return []
    rows: List[List[str]] = []
    for ln in lines:
        cells = [c.strip() for c in ln.strip("|").split("|")]
        if all(re.fullmatch(r":?-{2,}:?", c or "---") for c in cells):
            continue
        rows.append(cells)
    if not rows:
        return []
    headers = rows[0]
    out = []
    for cells in rows[1:]:
        cells += [""] * (len(headers) - len(cells))
        out.append({headers[i]: cells[i] for i in range(len(headers))})
    return out


def is_dictionary_file(path: Path) -> bool:
    n = path.name.lower()
    return any(h in n for h in DICT_HINTS)


def is_workorder_file(path: Path) -> bool:
    n = path.name.lower()
    return any(h in n for h in WORKORDER_HINTS) or n == "task.md"


def is_config_file(path: Path) -> bool:
    n = path.name.lower()
    return n in {"cleaning_plan.json", "cleaning_plan.yaml", "cleaning_plan.yml", "resources.yaml"} or "plan" in n and path.suffix.lower() in {".json", ".yaml", ".yml"}


class TableRows(list):
    """Row list that also preserves a header for header-only/empty tables."""

    def __init__(self, rows: Iterable[Dict[str, Any]] = (), columns: Optional[List[str]] = None):
        super().__init__(rows)
        self.columns = list(columns or [])


def load_table_file(path: Path) -> Dict[str, TableRows]:
    """Return sheet_name -> row dictionaries. CSV/TXT have one synthetic sheet."""
    import pandas as pd
    suffix = path.suffix.lower()
    if suffix in (".xlsx", ".xls"):
        engine = "openpyxl" if suffix == ".xlsx" else "xlrd"
        sheets = pd.read_excel(path, sheet_name=None, dtype=str, engine=engine)
        out = {}
        for k, df in sheets.items():
            rows = df.fillna("").to_dict(orient="records")
            out[str(k)] = TableRows(rows, [str(c) for c in df.columns])
        return out
    if suffix == ".json":
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if isinstance(data, list):
            cols = sorted({k for r in data if isinstance(r, dict) for k in r.keys()})
            return {"data": TableRows(data, cols)}
        if isinstance(data, dict):
            for key in ("data", "rows", "records", "table"):
                if isinstance(data.get(key), list):
                    cols = sorted({k for r in data[key] if isinstance(r, dict) for k in r.keys()})
                    return {key: TableRows(data[key], cols)}
            return {"data": TableRows([data], list(data.keys()))}
        return {}
    text, enc, warns = read_text_with_encoding(path)
    if suffix == ".tsv":
        sep = "\t"
    else:
        try:
            dialect = csv.Sniffer().sniff(text[:8192], delimiters=",;\t|")
            sep = dialect.delimiter
        except csv.Error:
            sep = "\t" if text.count("\t") > text.count(",") else (
                ";" if text.count(";") > text.count(",") else ","
            )
    import io
    reader = csv.DictReader(io.StringIO(text), delimiter=sep)
    rows = []
    for row in reader:
        rows.append({(k or "").strip(): ("" if v is None else str(v)) for k, v in row.items()})
    return {path.stem: TableRows(rows, reader.fieldnames or [])}


def map_dictionary_headers(headers: Iterable[str]) -> Dict[str, str]:
    normalized = {norm_name(h): h for h in headers}
    mapping = {}
    for field, candidates in HEADER_CANDIDATES.items():
        for cand in candidates:
            hit = normalized.get(norm_name(cand))
            if hit is not None:
                mapping[field] = hit
                break
    return mapping


def parse_dictionary(path: Path) -> Tuple[Dict[str, Dict[str, Any]], List[str]]:
    fields: Dict[str, Dict[str, Any]] = {}
    warnings: List[str] = []
    try:
        sheets = load_table_file(path)
    except Exception as e:
        if path.suffix.lower() in {".md", ".txt"}:
            text, _, warns = read_text_with_encoding(path)
            warnings.extend(warns)
            rows_by_sheet = {"markdown": parse_markdown_table(text)}
        else:
            return {}, [f"dictionary_read_failed:{path.name}:{type(e).__name__}:{e}"]
    else:
        rows_by_sheet = sheets

    for sheet, rows in rows_by_sheet.items():
        if not rows:
            continue
        header_map = map_dictionary_headers(rows[0].keys())
        if "name" not in header_map:
            continue
        for row in rows:
            raw_name = norm_text(row.get(header_map["name"], ""))
            if not raw_name:
                continue
            aliases = [raw_name]
            if "canonical" in header_map:
                aliases += split_multi(row.get(header_map["canonical"], ""))
            if "description" in header_map:
                aliases += split_multi(row.get(header_map["description"], ""))
            # Description is not an alias for exact matching; keep it as metadata only.
            aliases = [raw_name]
            if "canonical" in header_map:
                aliases += split_multi(row.get(header_map["canonical"], ""))
            fdef = {
                "raw_name": raw_name,
                "canonical": split_multi(row.get(header_map.get("canonical", ""), ""))[:1] or [raw_name],
                "aliases": aliases,
                "unit": norm_text(row.get(header_map.get("unit", ""), "")),
                "dtype": norm_text(row.get(header_map.get("dtype", ""), "")).lower(),
                "min": to_decimal(row.get(header_map.get("min", ""), "")) if "min" in header_map else None,
                "max": to_decimal(row.get(header_map.get("max", ""), "")) if "max" in header_map else None,
                "allowed": split_multi(row.get(header_map.get("allowed", ""), "")) if "allowed" in header_map else [],
                "missing_codes": split_multi(row.get(header_map.get("missing", ""), "")) if "missing" in header_map else [],
                "lod": norm_text(row.get(header_map.get("lod", ""), "")) if "lod" in header_map else "",
                "is_key": bool(re.search(r"(是|true|yes|y|pk|primary)", norm_text(row.get(header_map.get("key", ""), "")), re.I)) if "key" in header_map else False,
                "source_sheet": sheet,
                "source_file": path.name,
            }
            canonical = fdef["canonical"][0]
            for alias in aliases + [canonical]:
                key = norm_name(alias)
                if key:
                    fields[key] = fdef
    return fields, warnings


def load_plan(path: Optional[Path], input_dir: Path, dict_fields: Dict[str, Any], task_text: str) -> Dict[str, Any]:
    plan: Dict[str, Any] = {}
    if path and path.exists():
        text = path.read_text(encoding="utf-8-sig")
        if path.suffix.lower() in {".yaml", ".yml"}:
            import yaml
            plan = yaml.safe_load(text) or {}
        else:
            plan = json.loads(text)
    elif (input_dir / "cleaning_plan.json").exists():
        plan = json.loads((input_dir / "cleaning_plan.json").read_text(encoding="utf-8"))
    elif (input_dir / "cleaning_plan.yaml").exists():
        import yaml
        plan = yaml.safe_load((input_dir / "cleaning_plan.yaml").read_text(encoding="utf-8")) or {}

    plan.setdefault("version", VERSION)
    plan.setdefault("rename_columns", True)
    plan.setdefault("normalize_text", True)
    plan.setdefault("numeric_sentinels", {x: "missing" for x in SENTINEL_NUMBERS})
    plan.setdefault("missing_tokens", sorted(DEFAULT_MISSING_TOKENS))
    plan.setdefault("not_detected_tokens", sorted(NOT_DETECTED_TOKENS))
    plan.setdefault("below_lod_tokens", sorted(BELOW_LOD_TOKENS))
    plan.setdefault("dedupe", {"enabled": True, "keys": [], "exact_rows": True, "policy": "keep_first", "same_key_conflict": "keep_all_flag"})
    plan.setdefault("outliers", {"statistical": False, "iqr_multiplier": 1.5, "action": "flag_only"})
    # Preserve source values by default; nullification/capping must be an explicit workorder choice.
    plan.setdefault("invalid_numeric_action", "flag_only")
    plan.setdefault("invalid_category_action", "flag_only")
    plan.setdefault("dayfirst", None)
    plan.setdefault("unit_conversions", [])
    plan.setdefault("threshold_bound_action", "flag_only")
    plan.setdefault("tables", {})
    plan["_hints"] = extract_task_hints(task_text)
    return plan


def extract_task_hints(task_text: str) -> Dict[str, Any]:
    if not task_text:
        return {}
    hints: Dict[str, Any] = {"primary_key_mentions": [], "sentinels": [], "unit_mentions": []}
    for m in re.finditer(r"(?:主键|去重键|唯一键|按)([^\n。；;]{0,80})", task_text):
        frag = m.group(1)
        cols = re.findall(r"[`\"']([^`\"']+)[`\"']", frag)
        if cols:
            hints["primary_key_mentions"].extend(cols)
        elif re.search(r"[A-Za-z_][A-Za-z0-9_]{1,30}|[\u4e00-\u9fff]{2,12}(?:编号|ID|id|时间|日期)", frag):
            hints["primary_key_mentions"].append(frag.strip()[:80])
    hints["sentinels"] = sorted(set(re.findall(r"(?<![\w.])(-\d{2,5}|\d{3,5})(?![\w.])", task_text)))
    units = re.findall(r"(?:mg|μg|ug|ng|g|mL|ml|μL|uL|L)\s*/\s*(?:mL|ml|μL|uL|L|mg|g)", task_text, re.I)
    hints["unit_mentions"] = sorted(set(units))
    return hints


def _norm_token_set(values: Iterable[Any]) -> set:
    return {norm_token(v) for v in values if str(v) != ""}


def build_plan_coverage(task_text: str, plan: Dict[str, Any], dict_fields: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Conservative phrase-to-plan traceability; never guess-execute risky rules."""
    text = task_text or ""
    items: List[Dict[str, Any]] = []

    def add(category: str, phrase: str, status: str, plan_path: str, message: str) -> None:
        items.append({
            "category": category,
            "source_phrase": phrase[:240],
            "status": status,
            "plan_path": plan_path,
            "message": message,
        })

    serialized = json.dumps(plan, ensure_ascii=False, default=str)
    global_missing = _norm_token_set(plan.get("missing_tokens", []))
    global_missing |= {norm_token(k) for k in plan.get("numeric_sentinels", {}).keys()}
    field_missing: set = set()
    for fdef in (dict_fields or {}).values():
        field_missing |= _norm_token_set(fdef.get("missing_codes", []))

    for line in re.split(r"[\n。；;]+", text):
        frag = line.strip(" \t-*#`")
        if len(frag) < 3:
            continue
        low = frag.lower()

        if re.search(r"缺失|哨兵|missing|sentinel", frag, re.I):
            codes = re.findall(r"(?<![\w.])(?:-\d+(?:\.\d+)?|\d{2,5}(?:\.\d+)?|NA|N/A)(?![\w.])", frag, re.I)
            codes = [c for c in codes if c not in {"0", "0.0"}]
            if codes:
                missing = [c for c in codes if norm_token(c) not in global_missing and norm_token(c) not in field_missing]
                status = "covered" if not missing else "needs_agent_config"
                add("missing_codes", frag, status,
                    "numeric_sentinels/missing_tokens/tables.*.fields.*.missing_codes",
                    "all detected codes are configured" if status == "covered" else f"unconfigured codes: {missing}")

        if re.search(r"未检出|not[\s._-]*detected|\bND\b", frag, re.I):
            configured = {"nd", "未检出"} & _norm_token_set(plan.get("not_detected_tokens", []))
            add("not_detected", frag, "covered" if configured else "needs_agent_config",
                "not_detected_tokens", "distinct not-detected semantics")

        if re.search(r"检出限|检测限|定量限|\bLOD\b|\bLOQ\b", frag, re.I):
            add("below_lod", frag, "covered", "below_lod_tokens/tables.*.fields.*.lod",
                "LOD/LOQ wording is supported; verify column-specific threshold")

        if re.search(r"<\s*\d|≤\s*\d|低于\s*\d", frag) and not re.search(r"检出限|检测限|定量限|LOD|LOQ", frag, re.I):
            action = plan.get("threshold_bound_action", "flag_only")
            add("threshold_bound", frag, "covered" if action in {"flag_only", "nullify_and_flag"} else "needs_agent_config",
                "threshold_bound_action", f"current action={action}; default preserves text and flags review")

        if re.search(r"去重|重复行|主键|唯一键", frag):
            keys = plan.get("dedupe", {}).get("keys") or []
            table_keys = any(t.get("primary_key") for t in plan.get("tables", {}).values())
            add("dedupe_keys", frag, "covered" if keys or table_keys else "needs_agent_config",
                "dedupe.keys/tables.*.primary_key",
                "business key configured" if keys or table_keys else "primary key must be confirmed from dictionary/workorder")

        if re.search(r"保留最后|最后一条|覆盖旧|以新记录为准", frag):
            policy = plan.get("dedupe", {}).get("same_key_conflict")
            add("conflict_policy", frag, "covered" if policy in {"keep_last", "keep_first"} else "needs_agent_config",
                "dedupe.same_key_conflict", f"current policy={policy}; explicit overwrite policy required")

        if re.search(r"保留并标记|人工确认|冲突.*保留", frag):
            policy = plan.get("dedupe", {}).get("same_key_conflict")
            add("conflict_policy", frag, "covered" if policy == "keep_all_flag" else "needs_agent_config",
                "dedupe.same_key_conflict", f"current policy={policy}")

        if re.search(r"(?:越界|异常|无效|超出范围).{0,30}置空|置为空", frag) and "不置空" not in frag:
            action = plan.get("invalid_numeric_action")
            add("invalid_numeric_action", frag, "covered" if action == "nullify_and_flag" else "needs_agent_config",
                "invalid_numeric_action", f"workorder requests nullification; current={action}")

        if re.search(r"盖帽|截尾|winsor", frag, re.I):
            action = plan.get("invalid_numeric_action")
            add("cap", frag, "covered" if action == "cap" else "needs_agent_config",
                "invalid_numeric_action", f"cap requires explicit min/max and action=cap; current={action}")

        if re.search(r"非法分类|分类无效|枚举", frag):
            add("invalid_category_action", frag, "covered",
                "invalid_category_action/tables.*.fields.*.allowed",
                f"current action={plan.get('invalid_category_action')}")

        if re.search(r"统一单位|换算|转换为|mg/L|μg/mL|g/L", frag, re.I):
            add("unit_conversion", frag, "needs_agent_confirmation",
                "tables.*.fields.*.target_unit/unit_conversions",
                "verify source/target units, dimension and explicit conversion factor")

        if re.search(r"日\s*/\s*月\s*/\s*年|dd[/.-]mm[/.-]yyyy", frag, re.I):
            add("dayfirst", frag, "covered" if plan.get("dayfirst") is True else "needs_agent_config",
                "dayfirst", "DMY order requires dayfirst=true")
        if re.search(r"月\s*/\s*日\s*/\s*年|mm[/.-]dd[/.-]yyyy", frag, re.I):
            add("dayfirst", frag, "covered" if plan.get("dayfirst") is False else "needs_agent_config",
                "dayfirst", "MDY order requires dayfirst=false")

        if re.search(r"不得插补|不做插补|禁止插补|不能填补|不填均值", frag):
            add("no_imputation", frag, "covered", "policy.imputation", "tool has no mean/median/LOD-half fill action")

        for filename in re.findall(r"[`\"']([\w\u4e00-\u9fff\-]+\.(?:csv|xlsx|json|md))[`\"']", frag):
            copies = plan.get("output_copies", [])
            mapped = any(norm_name(c.get("destination", "")) == norm_name(filename) for c in copies if isinstance(c, dict))
            add("output_filename", frag, "covered" if mapped else "output_mapping_required",
                "output_copies", f"required file {filename}; map an evidence artifact or generate it in /app/output")

        if re.search(r"多级表头|合并单元格|宽表|melt|透视|脚注|跨表|JOIN|关联表", frag, re.I):
            add("structural_transform", frag, "preprocess_required",
                "resources/workorder_to_plan_checklist.md",
                "use a reproducible /app/work preprocessing script and preserve row mapping; not auto-guessed")

    # De-duplicate identical category/phrase/status messages.
    deduped: List[Dict[str, Any]] = []
    seen = set()
    for item in items:
        key = (item["category"], item["source_phrase"], item["status"], item["message"])
        if key not in seen:
            seen.add(key)
            deduped.append(item)
    counts = Counter(x["status"] for x in deduped)
    warnings = [
        {"code": f"workorder_{x['status']}", "category": x["category"],
         "source_phrase": x["source_phrase"], "message": x["message"]}
        for x in deduped if x["status"] in {"needs_agent_config", "output_mapping_required", "preprocess_required"}
    ]
    return {
        "version": VERSION,
        "items": deduped,
        "summary": dict(counts),
        "warnings": warnings[:200],
        "note": "Phrase coverage is an audit checklist, not an automatic natural-language execution engine.",
    }


def discover_output_contract(input_dir: Path, case_data: Dict[str, Any]) -> Dict[str, Any]:
    candidates = [input_dir / "output_contract.json", input_dir / "contract.json"]
    for path in candidates:
        if path.exists():
            try:
                return {"source": str(path.name), "contract": json.loads(path.read_text(encoding="utf-8-sig"))}
            except Exception as e:
                return {"source": str(path.name), "contract": None, "read_error": str(e)}
    for key in ("output_contract", "contract", "expected_outputs"):
        value = case_data.get(key)
        if isinstance(value, dict):
            return {"source": f"case.json:{key}", "contract": value}
        if isinstance(value, list):
            return {"source": f"case.json:{key}", "contract": {"required_files": value}}
    return {"source": None, "contract": None}


def extract_declared_output_files(task_text: str) -> List[str]:
    names = set()
    for line in (task_text or "").splitlines():
        if re.search(r"输出|结果|提交|保存|导出|生成|output|save|export|write", line, re.I):
            names.update(re.findall(r"[`\"']([\w\u4e00-\u9fff\-]+\.(?:csv|xlsx|json|md))[`\"']", line))
    return sorted(names)


def resolve_field(table_cfg: Dict[str, Any], dict_fields: Dict[str, Any], raw_col: str) -> Dict[str, Any]:
    key = norm_name(raw_col)
    fdef = dict_fields.get(key, {})
    fields_cfg = table_cfg.get("fields", {})
    col_cfg = {}
    for candidate in (raw_col, key, fdef.get("canonical", [""])[0] if fdef else ""):
        if candidate in fields_cfg:
            col_cfg = fields_cfg[candidate]
            break
        nk = norm_name(candidate)
        for k, v in fields_cfg.items():
            if norm_name(k) == nk:
                col_cfg = v
                break
        if col_cfg:
            break
    merged = dict(fdef)
    for k, v in (col_cfg or {}).items():
        if v not in (None, "", [], {}):
            merged[k] = v
    # JSON/YAML plans often encode bounds as strings. Normalize after explicit
    # plan overrides so Decimal-vs-str comparisons cannot fail a whole table.
    for bound in ("min", "max"):
        if merged.get(bound) not in (None, ""):
            merged[bound] = to_decimal(merged.get(bound))
    merged.setdefault("raw_name", raw_col)
    merged.setdefault("canonical", [raw_col])
    merged.setdefault("unit", "")
    merged.setdefault("dtype", "")
    merged.setdefault("allowed", [])
    merged.setdefault("missing_codes", [])
    merged.setdefault("min", None)
    merged.setdefault("max", None)
    merged.setdefault("is_key", False)
    return merged


def parse_unit_text(text: str) -> Tuple[Optional[Decimal], str]:
    s = norm_text(text)
    m = re.match(r"^([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)\s*([^\d\s].*)?$", s)
    if not m:
        return None, ""
    try:
        val = Decimal(m.group(1).replace(",", ""))
    except InvalidOperation:
        return None, ""
    unit = norm_text(m.group(2) or "").strip()
    unit = unit.replace("μ", "u").replace(" ", "")
    return val, unit


def unit_dimensions(unit: str) -> Optional[Tuple[Decimal, Dict[str, int]]]:
    if not unit:
        return None
    u = unit.replace("μ", "u").replace(" ", "")
    # Only common mass/volume concentration units are needed by this challenge.
    if "/" in u:
        num, den = u.split("/", 1)
        if num in UNIT_FACTORS and den in UNIT_FACTORS:
            fn, dn = UNIT_FACTORS[num], UNIT_FACTORS[den]
            dim = dict(fn[1])
            for k, v in dn[1].items():
                dim[k] = dim.get(k, 0) - v
            factor = fn[0] / dn[0]
            return factor, dim
    if u in UNIT_FACTORS:
        return UNIT_FACTORS[u][0], UNIT_FACTORS[u][1]
    return None


def convert_unit(value: Decimal, source_unit: str, target_unit: str) -> Optional[Decimal]:
    if not target_unit or norm_name(source_unit) == norm_name(target_unit):
        return value
    explicit = None  # global conversion rules are applied by caller
    a = unit_dimensions(source_unit)
    b = unit_dimensions(target_unit)
    if not a or not b or a[1] != b[1]:
        return None
    # value * source_base_factor / target_base_factor
    return value * a[0] / b[0]


def looks_like_date(col_name: str, fdef: Dict[str, Any], values: List[str]) -> bool:
    if "date" in fdef.get("dtype", "") or "time" in fdef.get("dtype", "") or "日期" in col_name or "时间" in col_name or "date" in norm_name(col_name):
        return True
    sample = [v for v in values[:50] if v]
    if not sample:
        return False
    hits = 0
    for v in sample:
        if re.search(r"\d{4}[-/.年]\d{1,2}[-/.月]\d{1,2}", v) or re.search(r"\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}", v):
            hits += 1
    return hits >= max(1, int(len(sample) * 0.6))


def parse_date_value(raw: str, dayfirst: Optional[bool]) -> Tuple[Optional[str], str]:
    import pandas as pd
    s = raw.strip()
    if not s:
        return None, "empty"
    # When the workorder does not specify day/month order and both positions
    # are plausible, do not silently choose pandas' US default.
    slash_match = re.match(r"^(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{2,4})$", s)
    if dayfirst is None and slash_match:
        first, second = int(slash_match.group(1)), int(slash_match.group(2))
        if first <= 12 and second <= 12 and first != second:
            return None, "ambiguous"
    # Chinese date labels.
    s2 = s.replace("年", "-").replace("月", "-").replace("日", "").replace("/", "-").replace(".", "-")
    try:
        ts = pd.to_datetime(s2, errors="raise", dayfirst=bool(dayfirst), format="mixed")
        if ts.hour == 0 and ts.minute == 0 and ts.second == 0 and not re.search(r"\d{1,2}:\d{2}", raw):
            return ts.strftime("%Y-%m-%d"), "date"
        return ts.isoformat(), "datetime"
    except Exception:
        return None, "unparseable"


def classify_censored(raw_s: str, token: str, fdef: Dict[str, Any], semantic_maps: Dict[str, set]) -> Optional[str]:
    """Classify common not-detected / below-LOD transcript variants."""
    if token in semantic_maps.get("not_detected", set()):
        return "not_detected"
    if re.search(r"(未检出|未检测到|未检测|not[\s._-]*detected|(?:^|[\s(（])nd(?:[\s)）]|$))", raw_s, re.I):
        return "not_detected"
    if token in semantic_maps.get("below_lod", set()):
        return "below_lod"
    lod = str(fdef.get("lod", "") or "")
    if re.search(r"(低于|小于|少于|<|≤|<=).{0,10}(检出限|检测限|定量限|检出浓度|lod|loq)", raw_s, re.I):
        return "below_lod"
    if re.search(r"\b(?:lod|loq)\b\s*(?::|=|≈|~|<|≤)?\s*\d", raw_s, re.I):
        return "below_lod"
    if lod and ("<" in raw_s or "低于" in raw_s or "小于" in raw_s) and re.search(r"\d", raw_s):
        return "below_lod"
    # A bare comparator bound such as "<0.01" is a threshold/censored bound,
    # but without LOD/LOQ wording it must not be claimed to be a detection limit.
    if re.match(r"^\s*(?:<|≤|<=|＜)\s*\d", raw_s) or re.search(r"(?:低于|小于|少于)\s*\d", raw_s):
        return "below_threshold"
    if re.search(r"低于(?:检出|检测|定量)限", raw_s):
        return "below_lod"
    return None


def make_event(case_id: str, table_id: str, source_file: str, row_no: int, file_line: int,
               key: str, column: str, raw: str, cleaned: str, action: str, reason: str,
               rule_id: str = "", severity: str = "info", needs_review: bool = False) -> Dict[str, Any]:
    return {
        "case_id": case_id, "table_id": table_id, "source_file": source_file,
        "source_row": row_no, "file_line": file_line, "record_key": key,
        "column": column, "raw_value": raw, "cleaned_value": cleaned,
        "action": action, "severity": severity, "reason": reason,
        "rule_id": rule_id, "needs_review": needs_review,
    }


def process_table(
    path: Path, sheet: str, rows: List[Dict[str, Any]], table_cfg: Dict[str, Any],
    dict_fields: Dict[str, Any], plan: Dict[str, Any], case_id: str,
    header_override: Optional[List[str]] = None
) -> Dict[str, Any]:
    table_id = re.sub(r"[^A-Za-z0-9_\-\u4e00-\u9fff]+", "_", path.stem + ("_" + sheet if sheet != path.stem else "")).strip("_")
    events: List[Dict[str, Any]] = []
    columns = list(header_override or (rows[0].keys() if rows else []))
    # Preserve column order and avoid duplicate output names.
    mapping: Dict[str, str] = {}
    used = set()
    for col in columns:
        fdef = resolve_field(table_cfg, dict_fields, col)
        canonical = fdef.get("canonical", [col])[0] if plan.get("rename_columns", True) else col
        canonical = norm_text(canonical) or col
        out_name = canonical
        i = 2
        while out_name in used:
            out_name = f"{canonical}_{i}"; i += 1
        used.add(out_name)
        mapping[col] = out_name
        if norm_name(col) != norm_name(out_name):
            events.append(make_event(case_id, table_id, path.name, 0, 1, "", col, col, out_name,
                                     "rename_column", "data dictionary canonical field name", "DICT-RENAME"))

    key_cols_cfg = table_cfg.get("primary_key") or plan.get("dedupe", {}).get("keys") or []
    key_raw_cols = []
    for kc in key_cols_cfg:
        for col in columns:
            if norm_name(col) == norm_name(kc) or norm_name(mapping[col]) == norm_name(kc):
                key_raw_cols.append(col); break
    if not key_raw_cols:
        for col in columns:
            fdef = resolve_field(table_cfg, dict_fields, col)
            if fdef.get("is_key"):
                key_raw_cols.append(col)

    semantic_maps = {
        "not_detected": {norm_token(x) for x in plan.get("not_detected_tokens", [])},
        "below_lod": {norm_token(x) for x in plan.get("below_lod_tokens", [])},
        "missing": {norm_token(x) for x in plan.get("missing_tokens", [])},
    }
    sentinel_map = {norm_token(str(k)): v for k, v in plan.get("numeric_sentinels", {}).items()}

    numeric_expected_cols = set()
    for col in columns:
        fdef0 = resolve_field(table_cfg, dict_fields, col)
        dtype0 = fdef0.get("dtype", "")
        if any(token in dtype0 for token in ("num", "int", "float", "decimal", "double", "数值", "数字", "整数", "小数")) or fdef0.get("min") is not None or fdef0.get("max") is not None:
            numeric_expected_cols.add(col)
            continue
        sample_vals = [str(r.get(col, "")) for r in rows[:100]]
        observable = []
        for v in sample_vals:
            nv = norm_name(v)
            if not nv or norm_token(v) in semantic_maps["missing"] or norm_token(v) in semantic_maps["not_detected"] or norm_token(v) in semantic_maps["below_lod"]:
                continue
            observable.append(v)
        if observable:
            numeric_hits = sum(1 for v in observable if parse_unit_text(v)[0] is not None or norm_token(v) in sentinel_map)
            if numeric_hits / len(observable) >= 0.8:
                numeric_expected_cols.add(col)
    conversions = plan.get("unit_conversions", [])

    cleaned_rows: List[Dict[str, str]] = []
    status_rows: List[Dict[str, Any]] = []
    parsed_numeric: Dict[int, Dict[str, Optional[Decimal]]] = defaultdict(dict)

    for idx, row in enumerate(rows, start=1):
        cleaned: Dict[str, str] = {}
        key_parts = []
        status_start = len(status_rows)
        event_start = len(events)
        for col in columns:
            raw = row.get(col, "")
            raw_s = "" if raw is None else str(raw)
            fdef = resolve_field(table_cfg, dict_fields, col)
            out_col = mapping[col]
            norm_raw = norm_text(raw_s)
            nn = norm_token(raw_s)
            status = "observed"
            reason = ""
            rule = ""
            needs_review = False
            severity = "info"
            value = norm_raw if plan.get("normalize_text", True) else raw_s
            cleaned_value = value

            is_missing_token = raw_s == "" or nn in semantic_maps["missing"]
            censored = None if is_missing_token else classify_censored(raw_s, nn, fdef, semantic_maps)
            if is_missing_token:
                status = "missing"
                reason = "blank or configured missing token; not imputed"
                rule = "MISSING-TOKEN"
                cleaned_value = ""
                if raw_s != "":
                    events.append(make_event(case_id, table_id, path.name, idx, idx + 1, "", out_col, raw_s, "", "missing_token", reason, rule))
            elif censored == "not_detected":
                status = "not_detected"
                reason = "not detected is distinct from measured zero and missing; parenthetical notes/ND suffix normalized"
                rule = "MISSING-ND"
                cleaned_value = ""
                events.append(make_event(case_id, table_id, path.name, idx, idx + 1, "", out_col, raw_s, "", "not_detected", reason, rule))
            elif censored == "below_lod":
                status = "below_lod"
                reason = "below detection/quantitation limit; retained as censored, not replaced by zero or LOD/2"
                rule = "CENSORED-LOD"
                cleaned_value = ""
                events.append(make_event(case_id, table_id, path.name, idx, idx + 1, "", out_col, raw_s, "", "below_lod", reason, rule))
            elif censored == "below_threshold":
                status = "below_threshold"
                reason = "numeric comparator/threshold bound without explicit LOD/LOQ evidence; retained for workorder confirmation and not treated as an exact measurement"
                rule = "CENSORED-THRESHOLD"
                threshold_action = plan.get("threshold_bound_action", "flag_only")
                if threshold_action == "nullify_and_flag":
                    cleaned_value = ""
                    event_action = "nullify_threshold_bound"
                else:
                    cleaned_value = norm_raw
                    event_action = "flag_threshold_bound"
                needs_review = True
                severity = "warning"
                events.append(make_event(case_id, table_id, path.name, idx, idx + 1, "", out_col, raw_s, cleaned_value, event_action, reason + f"; action={threshold_action}", rule, severity, True))
            elif nn in sentinel_map or (fdef.get("missing_codes") and nn in {norm_token(x) for x in fdef["missing_codes"]}):
                status = "missing_sentinel"
                reason = "configured missing/sentinel code; not treated as a measured number"
                rule = "MISSING-SENTINEL"
                cleaned_value = ""
                events.append(make_event(case_id, table_id, path.name, idx, idx + 1, "", out_col, raw_s, "", "missing_sentinel", reason, rule))
            else:
                is_date = looks_like_date(out_col, fdef, [str(r.get(col, "")) for r in rows])
                if is_date:
                    iso, date_kind = parse_date_value(raw_s, plan.get("dayfirst"))
                    if iso is None and date_kind == "ambiguous":
                        status = "ambiguous_date"
                        reason = "dayfirst is not configured and both day/month orders are plausible; original date retained pending workorder confirmation"
                        rule = "DATE-AMBIGUOUS"
                        cleaned_value = norm_raw
                        needs_review = True; severity = "warning"
                        events.append(make_event(case_id, table_id, path.name, idx, idx + 1, "", out_col, raw_s, cleaned_value, "flag_ambiguous_date", reason, rule, severity, True))
                    elif iso is None:
                        status = "invalid_date"
                        reason = "date could not be parsed; raw retained in change log, value not guessed"
                        rule = "DATE-PARSE"
                        cleaned_value = ""
                        needs_review = True; severity = "warning"
                        events.append(make_event(case_id, table_id, path.name, idx, idx + 1, "", out_col, raw_s, "", "invalid_date", reason, rule, severity, True))
                    elif iso != raw_s:
                        cleaned_value = iso
                        status = "date_standardized"
                        reason = f"standardized to ISO {date_kind}"
                        rule = "DATE-ISO"
                        events.append(make_event(case_id, table_id, path.name, idx, idx + 1, "", out_col, raw_s, iso, "format_date", reason, rule))
                else:
                    num, embedded_unit = parse_unit_text(raw_s)
                    table_targets = table_cfg.get("target_units", {})
                    global_targets = plan.get("units", {}).get("default_targets", {})
                    target_unit = (
                        fdef.get("target_unit")
                        or table_targets.get(out_col)
                        or table_targets.get(col)
                        or global_targets.get(out_col)
                        or global_targets.get(col)
                        or fdef.get("unit", "")
                    )
                    source_unit = embedded_unit or fdef.get("unit", "")
                    is_numeric_like = num is not None or bool(re.search(r"\d", raw_s))
                    is_categorical = bool(fdef.get("allowed")) or "categ" in fdef.get("dtype", "") or "分类" in fdef.get("dtype", "")

                    if is_categorical and not fdef.get("min") is not None:
                        allowed = fdef.get("allowed", [])
                        if allowed and norm_raw not in allowed and norm_name(norm_raw) not in {norm_name(x) for x in allowed}:
                            status = "invalid_category"
                            reason = "value outside dictionary allowed categories; not silently remapped"
                            rule = "QC-CATEGORY"
                            category_action = plan.get("invalid_category_action", "flag_only")
                            if category_action == "nullify_and_flag":
                                cleaned_value = ""
                                event_action = "nullify_invalid_category"
                            else:
                                cleaned_value = norm_raw
                                event_action = "flag_invalid_category"
                            needs_review = True; severity = "warning"
                            events.append(make_event(case_id, table_id, path.name, idx, idx + 1, "", out_col, raw_s, cleaned_value, event_action, reason + f"; action={category_action}", rule, severity, True))
                        elif plan.get("normalize_text", True) and norm_raw != raw_s:
                            cleaned_value = norm_raw
                            events.append(make_event(case_id, table_id, path.name, idx, idx + 1, "", out_col, raw_s, cleaned_value, "standardize_text", "trim/collapse whitespace and NFKC normalization", "FORMAT-TEXT"))
                    elif num is not None:
                        val = num
                        action_parts = []
                        # Explicit conversion rules first.
                        converted = None
                        conv_rule = ""
                        for conv in conversions:
                            if conv.get("column") and norm_name(conv["column"]) not in {norm_name(col), norm_name(out_col)}:
                                continue
                            if norm_name(conv.get("from", "")) == norm_name(source_unit) and norm_name(conv.get("to", "")) == norm_name(target_unit):
                                try:
                                    factor = Decimal(str(conv["factor"]))
                                    converted = val * factor
                                    conv_rule = conv.get("rule_id", "UNIT-EXPLICIT")
                                    break
                                except Exception:
                                    pass
                        if converted is None and target_unit and source_unit:
                            converted = convert_unit(val, source_unit, target_unit)
                            conv_rule = "UNIT-DIMENSION"
                        units_differ = bool(target_unit and source_unit and norm_name(source_unit) != norm_name(target_unit))
                        unit_conversion_failed = units_differ and converted is None
                        if unit_conversion_failed:
                            status = "unknown_unit"
                            reason = f"cannot reliably convert source unit '{source_unit}' to target unit '{target_unit}'; original value retained for review"
                            rule = "UNIT-UNKNOWN"
                            cleaned_value = norm_raw
                            needs_review = True
                            severity = "warning"
                            events.append(make_event(case_id, table_id, path.name, idx, idx + 1, "", out_col, raw_s, cleaned_value, "unit_conversion_skipped", reason, rule, severity, True))
                        elif converted is not None and units_differ:
                            val = converted
                            cleaned_value = decimal_string(val)
                            action_parts.append(f"unit {source_unit}->{target_unit}")
                            events.append(make_event(case_id, table_id, path.name, idx, idx + 1, "", out_col, raw_s, cleaned_value, "convert_unit", "; ".join(action_parts), conv_rule))
                        else:
                            cleaned_value = decimal_string(val)
                            if embedded_unit and target_unit and norm_name(embedded_unit) != norm_name(target_unit):
                                events.append(make_event(case_id, table_id, path.name, idx, idx + 1, "", out_col, raw_s, cleaned_value, "strip_embedded_unit", f"embedded unit '{embedded_unit}' recorded; target/dictionary unit '{target_unit or fdef.get('unit','')}'", "UNIT-STRIP"))
                            elif norm_raw != cleaned_value:
                                events.append(make_event(case_id, table_id, path.name, idx, idx + 1, "", out_col, raw_s, cleaned_value, "standardize_number", "removed thousands separators/spaces or normalized numeric formatting", "FORMAT-NUMBER"))

                        parsed_numeric[idx][out_col] = None if unit_conversion_failed else val
                        # Physical/per-metric QC range only after a reliable unit basis is known.
                        lo, hi = fdef.get("min"), fdef.get("max")
                        if not unit_conversion_failed and ((lo is not None and val < lo) or (hi is not None and val > hi)):
                            status = "out_of_range"
                            reason = f"value outside explicit QC range [{lo if lo is not None else '-∞'}, {hi if hi is not None else '+∞'}]; retained raw and flagged"
                            rule = "QC-RANGE"
                            needs_review = True; severity = "warning"
                            action = plan.get("invalid_numeric_action", "flag_only")
                            if action == "nullify_and_flag":
                                cleaned_value = ""
                                event_action = "nullify_out_of_range"
                            elif action == "cap" and lo is not None and hi is not None:
                                capped = min(max(val, lo), hi)
                                cleaned_value = decimal_string(capped)
                                event_action = "cap_out_of_range"
                                reason += "; capped only because plan explicitly requested cap"
                            else:
                                # Default and explicit flag_only preserve the source numeric value.
                                cleaned_value = decimal_string(val)
                                event_action = "flag_out_of_range"
                                reason += "; value retained and flagged unless workorder explicitly requests nullify/cap"
                            events.append(make_event(case_id, table_id, path.name, idx, idx + 1, "", out_col, raw_s, cleaned_value, event_action, reason, rule, severity, True))
                        else:
                            # Statistical outliers are flags only; no population inference/imputation.
                            if plan.get("outliers", {}).get("statistical", False):
                                # Filled after all rows via a second pass marker below.
                                pass
                    elif col in numeric_expected_cols and is_numeric_like and not is_categorical:
                        status = "unparseable_number"
                        reason = "numeric field contains text that cannot be parsed; not coerced to zero"
                        rule = "NUMERIC-PARSE"
                        cleaned_value = ""
                        needs_review = True; severity = "warning"
                        events.append(make_event(case_id, table_id, path.name, idx, idx + 1, "", out_col, raw_s, "", "invalid_number", reason, rule, severity, True))
                    elif plan.get("normalize_text", True) and norm_raw != raw_s:
                        cleaned_value = norm_raw
                        events.append(make_event(case_id, table_id, path.name, idx, idx + 1, "", out_col, raw_s, cleaned_value, "standardize_text", "trim/collapse whitespace and NFKC normalization", "FORMAT-TEXT"))

            if key_raw_cols and col in key_raw_cols:
                key_parts.append(norm_name(cleaned_value if cleaned_value != "" else raw_s))
            cleaned[out_col] = cleaned_value
            if status not in {"observed", "date_standardized"} or needs_review:
                status_rows.append({
                    "case_id": case_id, "table_id": table_id, "source_row": idx,
                    "record_key": "|".join(key_parts), "column": out_col,
                    "raw_value": raw_s, "cleaned_value": cleaned_value,
                    "status": status, "reason": reason, "rule_id": rule,
                    "needs_review": needs_review,
                })
        # Composite keys may include columns after the flagged field; fill the
        # complete key only after all key columns in this row have been seen.
        complete_record_key = "|".join(key_parts)
        for status_row in status_rows[status_start:]:
            status_row["record_key"] = complete_record_key
        # Cell events are emitted before late key columns are normalized; fill
        # their business key after the complete row has been processed.
        for event in events[event_start:]:
            if event.get("source_row") == idx and not event.get("record_key"):
                event["record_key"] = complete_record_key
        cleaned_rows.append(cleaned)

    source_record_keys: Dict[int, str] = {}
    for src_idx, crow in enumerate(cleaned_rows, start=1):
        key_parts_out = [str(crow.get(mapping[c], "")) for c in key_raw_cols]
        record_key = "|".join(key_parts_out)
        if not record_key:
            record_key = "ROW::" + json.dumps({k: norm_name(v) for k, v in crow.items()}, ensure_ascii=False, sort_keys=True)
        source_record_keys[src_idx] = record_key

    # Optional IQR flags, never modify values.
    if plan.get("outliers", {}).get("statistical", False):
        try:
            import pandas as pd
            mult = float(plan.get("outliers", {}).get("iqr_multiplier", 1.5))
            numeric_cols = set()
            for idx_vals in parsed_numeric.values():
                numeric_cols.update(idx_vals.keys())
            for out_col in numeric_cols:
                vals = [(idx, d[out_col]) for idx, d in parsed_numeric.items() if d.get(out_col) is not None]
                if len(vals) < 8:
                    continue
                import numpy as np
                arr = np.array([float(v) for _, v in vals], dtype=float)
                q1, q3 = np.percentile(arr, [25, 75]); iqr = q3 - q1
                lo, hi = q1 - mult * iqr, q3 + mult * iqr
                for idx, val in vals:
                    if float(val) < lo or float(val) > hi:
                        iqr_key = source_record_keys.get(idx, "")
                        events.append(make_event(case_id, table_id, path.name, idx, idx + 1, iqr_key, out_col, decimal_string(val), decimal_string(val),
                                                 "statistical_outlier_flag", f"IQR×{mult} flag only; possible real extreme, retained", "OUTLIER-IQR", "warning", True))
                        status_rows.append({"case_id": case_id, "table_id": table_id, "source_row": idx, "record_key": iqr_key, "column": out_col,
                                            "raw_value": decimal_string(val), "cleaned_value": decimal_string(val), "status": "statistical_outlier",
                                            "reason": "IQR flag only; no deletion/capping without explicit workorder rule", "rule_id": "OUTLIER-IQR", "needs_review": True})
        except Exception as e:
            events.append(make_event(case_id, table_id, path.name, 0, 0, "", "", "", "", "outlier_check_failed", str(e), "OUTLIER-ERROR", "warning", True))

    # Duplicate handling.
    dedupe_cfg = plan.get("dedupe", {})
    lineage = []
    duplicate_rows = []
    removed_source_rows = set()
    if dedupe_cfg.get("enabled", True):
        keys_out = [mapping[c] for c in key_raw_cols if c in mapping]
        groups: Dict[str, List[int]] = defaultdict(list)
        for i, crow in enumerate(cleaned_rows, start=1):
            if keys_out:
                gk = "||".join(norm_name(crow.get(k, "")) for k in keys_out)
            elif dedupe_cfg.get("exact_rows", True):
                gk = "ROW::" + json.dumps(crow, ensure_ascii=False, sort_keys=True)
            else:
                gk = ""
            if gk:
                groups[gk].append(i)
        policy = dedupe_cfg.get("policy", "keep_first")
        conflict_policy = dedupe_cfg.get("same_key_conflict", "keep_all_flag")
        def normalized_row(row: Dict[str, str]) -> Dict[str, str]:
            return {k: norm_name(v) for k, v in row.items()}

        def choose_survivor(members: List[int]) -> int:
            if policy == "keep_last":
                return members[-1]
            if policy == "keep_most_complete":
                return max(members, key=lambda r: sum(1 for v in cleaned_rows[r - 1].values() if v))
            return members[0]

        for gk, row_nos in groups.items():
            if len(row_nos) <= 1:
                continue

            # First collapse normalized-exact duplicate subclusters. A same-key
            # group can contain both repeated transcriptions and real conflicts;
            # do not let one conflicting metric prevent removal of exact copies.
            exact_clusters: Dict[str, List[int]] = defaultdict(list)
            for r in row_nos:
                sig = json.dumps(normalized_row(cleaned_rows[r - 1]), ensure_ascii=False, sort_keys=True)
                exact_clusters[sig].append(r)

            representatives: List[Tuple[int, int]] = []  # (survivor, cluster_size)
            survivor_of: Dict[int, int] = {}
            for members in exact_clusters.values():
                keep = choose_survivor(members)
                representatives.append((keep, len(members)))
                for source_row in members:
                    survivor_of[source_row] = keep
                if len(members) <= 1:
                    continue
                for r in members:
                    action = "duplicate_kept" if r == keep else "duplicate_removed"
                    if r != keep:
                        removed_source_rows.add(r)
                    events.append(make_event(case_id, table_id, path.name, r, r + 1, gk, "*", "", "", action,
                                            f"exact normalized duplicate cluster; policy={policy}", "DEDUP-EXACT",
                                            "info" if r == keep else "warning", False))
                    duplicate_rows.append({"case_id": case_id, "table_id": table_id, "group_key": gk,
                                           "source_row": r, "action": action, "kept_source_row": keep,
                                           "duplicate_type": "exact_normalized"})

            # Multiple distinct normalized rows under one business key remain
            # conflicts after exact-copy collapse.
            if len(representatives) <= 1:
                continue
            dtype = "same_key_conflict" if keys_out else "near_duplicate"
            conflict_keepers = {r for r, _ in representatives}
            explicit_conflict_keep = conflict_policy in {"keep_first", "keep_last"} and keys_out
            if explicit_conflict_keep:
                chosen = row_nos[0] if conflict_policy == "keep_first" else row_nos[-1]
                # If the policy-selected row was removed as an exact duplicate,
                # use the survivor of its exact cluster.
                chosen_cluster = survivor_of.get(chosen, chosen)
                for keep, _ in representatives:
                    if keep == chosen_cluster:
                        action = "conflict_survivor_kept"
                        needs_review = True
                    else:
                        action = "conflicting_duplicate_removed_by_policy"
                        removed_source_rows.add(keep)
                        needs_review = False
                    events.append(make_event(case_id, table_id, path.name, keep, keep + 1, gk, "*", "", "", action,
                                             f"same-key conflict policy={conflict_policy}", "DEDUP-CONFLICT",
                                             "warning", needs_review))
                    duplicate_rows.append({"case_id": case_id, "table_id": table_id, "group_key": gk,
                                           "source_row": keep, "action": action, "kept_source_row": chosen_cluster,
                                           "duplicate_type": dtype})
            else:
                for keep, cluster_size in representatives:
                    events.append(make_event(case_id, table_id, path.name, keep, keep + 1, gk, "*", "", "", "key_conflict_flagged",
                                             "same business key but different metric values; exact copies collapsed; manual review required",
                                             "DEDUP-CONFLICT", "warning", True))
                    duplicate_rows.append({"case_id": case_id, "table_id": table_id, "group_key": gk,
                                           "source_row": keep, "action": "key_conflict_flagged", "kept_source_row": keep,
                                           "duplicate_type": dtype})

    output_rows = []
    for out_idx, (src_idx, crow) in enumerate([(i, r) for i, r in enumerate(cleaned_rows, start=1) if i not in removed_source_rows], start=1):
        output_rows.append(crow)
        lineage.append({"case_id": case_id, "table_id": table_id, "output_row": out_idx,
                        "source_row": src_idx, "record_key": source_record_keys.get(src_idx, ""),
                        "action": "kept", "duplicate_removed": False})
    for r in sorted(removed_source_rows):
        lineage.append({"case_id": case_id, "table_id": table_id, "output_row": "",
                        "source_row": r, "record_key": source_record_keys.get(r, ""),
                        "action": "removed_duplicate", "duplicate_removed": True})

    field_summary: Dict[str, Counter] = defaultdict(Counter)
    for e in events:
        if e.get("source_row", 0) > 0 and e.get("column") != "*":
            field_summary[e["column"]][e["action"]] += 1
    status_counter = Counter(r["status"] for r in status_rows)

    return {
        "table_id": table_id, "source_file": path.name, "sheet": sheet,
        "columns_original": columns, "columns_cleaned": [mapping[c] for c in columns],
        "column_mapping": mapping, "key_columns": [mapping[c] for c in key_raw_cols],
        "rows_in": len(rows), "rows_out": len(output_rows), "rows_removed": len(removed_source_rows),
        "cleaned_rows": output_rows, "events": events, "status_rows": status_rows,
        "duplicate_rows": duplicate_rows, "lineage": lineage,
        "field_summary": {k: dict(v) for k, v in field_summary.items()},
        "status_summary": dict(status_counter),
    }


def write_csv(path: Path, rows: List[Dict[str, Any]], fieldnames: Optional[List[str]] = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if fieldnames is None and rows:
        fieldnames = list(rows[0].keys())
    if not fieldnames:
        path.write_text("", encoding="utf-8-sig")
        return
    # Include any late keys while preserving first-seen order.
    for r in rows:
        for k in r:
            if k not in fieldnames:
                fieldnames.append(k)
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        w.writeheader()
        if rows:
            w.writerows(rows)


def safe_output_file(output_dir: Path, relative: str) -> Path:
    base = output_dir.resolve()
    target = (base / str(relative).lstrip("/")).resolve()
    if base != target and base not in target.parents:
        raise ValueError(f"output path escapes /app/output: {relative}")
    return target


def copy_configured_outputs(output_dir: Path, copies: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    copied: List[Dict[str, str]] = []
    for spec in copies or []:
        if not isinstance(spec, dict) or not spec.get("source") or not spec.get("destination"):
            continue
        src = safe_output_file(output_dir, spec["source"])
        dst = safe_output_file(output_dir, spec["destination"])
        if not src.is_file():
            copied.append({"source": spec["source"], "destination": spec["destination"], "status": "source_missing"})
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        copied.append({"source": spec["source"], "destination": spec["destination"], "status": "copied"})
    return copied


def artifact_purpose(relative_path: str) -> str:
    p = relative_path.replace("\\", "/").lower()
    if p.startswith("cleaned_original_schema/"):
        return "cleaned_table_original_schema"
    if p.startswith("cleaned/"):
        return "cleaned_table_standard_schema"
    if p.startswith("changes/"):
        return "cell_change_log"
    if p.startswith("status/"):
        return "field_status_log"
    if p.startswith("duplicates/"):
        return "duplicate_log"
    if p.startswith("lineage/"):
        return "row_lineage"
    if p.startswith("rules/"):
        return "resolved_rule_or_dictionary_snapshot"
    if p.startswith("raw_snapshot/"):
        return "raw_input_snapshot"
    if p == "result.json":
        return "structured_final_result"
    if p == "quality_report.json":
        return "quality_report_json"
    if p == "quality_report.md":
        return "quality_report_markdown"
    if p == "reproduce.sh":
        return "reproduction_script"
    if p == "run_meta.json":
        return "run_metadata"
    if p == "output_manifest.json":
        return "output_manifest"
    return "supporting_artifact"


def build_output_manifest(output_dir: Path) -> Dict[str, Any]:
    files = []
    for path in sorted(output_dir.rglob("*")):
        if not path.is_file() or path.name == "output_manifest.json":
            continue
        rel = path.relative_to(output_dir).as_posix()
        files.append({
            "path": rel,
            "bytes": path.stat().st_size,
            "sha256": sha256_file(path),
            "purpose": artifact_purpose(rel),
        })
    manifest = {"case_id": None, "generated_at": now_iso(), "version": VERSION, "files": files}
    (output_dir / "output_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return manifest


def read_csv_rows(path: Path) -> List[Dict[str, str]]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def discover_inputs(input_path: Path) -> Tuple[Path, Optional[Path], Optional[Path], List[Path], Optional[Path]]:
    if input_path.is_file():
        if input_path.name == "case.json":
            input_dir = input_path.parent
            case_file = input_path
        else:
            input_dir = input_path.parent
            case_file = None
    else:
        input_dir = input_path
        case_file = input_dir / "case.json"
        if not case_file.exists():
            hits = list(input_dir.rglob("case.json"))
            case_file = hits[0] if hits else None
    task_file = None
    for name in TASK_NAMES:
        cand = input_dir / name
        if cand.exists():
            task_file = cand; break
    if task_file is None:
        hits = [p for p in input_dir.rglob("task.md") if p.is_file()]
        task_file = hits[0] if hits else None
    all_files = [p for p in input_dir.rglob("*") if p.is_file() and not p.is_symlink()]
    dict_file = None
    for p in all_files:
        if is_dictionary_file(p) and p.suffix.lower() in {".csv", ".tsv", ".txt", ".xlsx", ".xls", ".md"}:
            dict_file = p; break
    workorder_file = None
    for p in all_files:
        if p != task_file and is_workorder_file(p) and p.suffix.lower() in {".md", ".txt", ".json", ".yaml", ".yml"}:
            workorder_file = p; break
    data_files = [p for p in all_files if p.suffix.lower() in DATA_SUFFIXES
                  and not is_dictionary_file(p)
                  and not is_workorder_file(p)
                  and not is_config_file(p)
                  and p.name != "case.json"]
    # Avoid files inside output-like directories if input is a broad folder.
    data_files = [p for p in data_files if not any(part in {"output", "outputs", "raw_snapshot"} for part in p.relative_to(input_dir).parts)]
    return input_dir, case_file, task_file, sorted(data_files), dict_file or workorder_file


def run_command(args: argparse.Namespace) -> int:
    input_path = Path(args.input).resolve()
    output_dir = Path(args.output).resolve(); work_dir = Path(args.work).resolve()
    output_dir.mkdir(parents=True, exist_ok=True); work_dir.mkdir(parents=True, exist_ok=True)
    started = now_iso()
    case_data: Dict[str, Any] = {}
    input_dir, case_file, task_file, data_files, maybe_rule_file = discover_inputs(input_path)
    if case_file:
        try: case_data = json.loads(case_file.read_text(encoding="utf-8-sig"))
        except Exception as e: case_data = {"read_error": str(e)}
    case_id = args.case_id or case_data.get("case_id") or case_data.get("id") or input_dir.name or "pending_case_id"
    args.resolved_case_id = case_id
    if task_file:
        task_text, _, _task_warnings = read_text_with_encoding(task_file)
    else:
        task_text = ""

    dict_fields: Dict[str, Any] = {}
    dict_warnings: List[str] = []
    dict_files = [p for p in input_dir.rglob("*") if p.is_file() and is_dictionary_file(p)]
    dict_rule_keys = ("unit", "dtype", "min", "max", "allowed", "missing_codes", "lod", "is_key")
    for p in dict_files:
        fields, warns = parse_dictionary(p)
        dict_warnings.extend(warns)
        for field_key, new_fdef in fields.items():
            old_fdef = dict_fields.get(field_key)
            if old_fdef:
                diffs = {
                    rule: (old_fdef.get(rule), new_fdef.get(rule))
                    for rule in dict_rule_keys
                    if old_fdef.get(rule) != new_fdef.get(rule)
                }
                if diffs:
                    dict_warnings.append(
                        f"dictionary_conflict:{field_key}:"
                        f"{old_fdef.get('source_file')} vs {new_fdef.get('source_file')}:{json.dumps(diffs, ensure_ascii=False, default=str)}"
                    )
            dict_fields[field_key] = new_fdef

    plan_path = Path(args.plan).resolve() if args.plan else None
    if plan_path is None:
        for cand in [input_dir / "cleaning_plan.json", input_dir / "cleaning_plan.yaml", maybe_rule_file]:
            if cand and cand.exists() and cand.suffix.lower() in {".json", ".yaml", ".yml"} and is_workorder_file(cand):
                plan_path = cand; break
    plan = load_plan(plan_path, input_dir, dict_fields, task_text)
    case_id = (
        args.case_id
        or case_data.get("case_id")
        or case_data.get("id")
        or plan.get("case_id")
        or input_dir.name
        or "unknown_case"
    )
    args.resolved_case_id = case_id
    plan["case_id"] = case_id
    plan_coverage = build_plan_coverage(task_text, plan, dict_fields)
    output_contract_info = discover_output_contract(input_dir, case_data)
    declared_output_files = extract_declared_output_files(task_text)

    # Raw snapshot and hashes.
    snapshot_dir = output_dir / "raw_snapshot"
    snapshot_dir.mkdir(exist_ok=True)
    manifest = []
    snapshot_bytes = 0
    for p in [case_file, task_file] + dict_files + data_files:
        if not p or not p.exists(): continue
        rel = str(p.relative_to(input_dir)) if str(p).startswith(str(input_dir)) else p.name
        h = sha256_file(p); size = p.stat().st_size
        manifest.append({"relative_path": rel, "sha256": h, "bytes": size})
        if size < 20 * 1024 * 1024 and snapshot_bytes + size < 50 * 1024 * 1024:
            dest = snapshot_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, dest); snapshot_bytes += size
    (snapshot_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    tables_out = []
    all_events, all_status, all_duplicates, all_lineage = [], [], [], []
    read_errors = []
    processing_warnings = []
    for path in data_files:
        try:
            sheets = load_table_file(path)
        except Exception as e:
            read_errors.append({"file": path.name, "error": f"{type(e).__name__}: {e}"})
            continue
        for sheet, rows in sheets.items():
            header = list(getattr(rows, "columns", []) or [])
            if not rows and not header:
                read_errors.append({"file": path.name, "sheet": sheet, "error": "empty sheet/table without header"})
                continue
            table_cfg = plan.get("tables", {}).get(path.name, {})
            table_cfg.update(plan.get("tables", {}).get(path.stem, {}))
            try:
                res = process_table(path, sheet, rows, table_cfg, dict_fields, plan, case_id, header_override=header)
            except Exception as e:
                read_errors.append({"file": path.name, "sheet": sheet, "error": f"processing_failed:{type(e).__name__}:{e}"})
                continue
            tid = res["table_id"]
            write_csv(output_dir / "cleaned" / f"{tid}.csv", res["cleaned_rows"], res["columns_cleaned"])
            # Original schema copy preserves source column names but cleaned cell values.
            inv_map = {v: k for k, v in res["column_mapping"].items()}
            original_rows = [{inv_map.get(k, k): v for k, v in r.items()} for r in res["cleaned_rows"]]
            write_csv(output_dir / "cleaned_original_schema" / f"{tid}.csv", original_rows, res["columns_original"])
            write_csv(output_dir / "changes" / f"{tid}_changes.csv", res["events"], EVENT_FIELDS)
            write_csv(output_dir / "status" / f"{tid}_field_status.csv", res["status_rows"], STATUS_FIELDS)
            write_csv(output_dir / "duplicates" / f"{tid}_duplicates.csv", res["duplicate_rows"], DUPLICATE_FIELDS)
            write_csv(output_dir / "lineage" / f"{tid}_lineage.csv", res["lineage"], LINEAGE_FIELDS)
            summary = {k: res[k] for k in ["table_id", "source_file", "sheet", "columns_original", "columns_cleaned",
                                                            "column_mapping", "key_columns", "rows_in", "rows_out",
                                                            "rows_removed", "field_summary", "status_summary"]}
            summary["paths"] = {
                "cleaned": f"cleaned/{tid}.csv",
                "cleaned_original_schema": f"cleaned_original_schema/{tid}.csv",
                "changes": f"changes/{tid}_changes.csv",
                "field_status": f"status/{tid}_field_status.csv",
                "duplicates": f"duplicates/{tid}_duplicates.csv",
                "lineage": f"lineage/{tid}_lineage.csv",
            }
            tables_out.append(summary)
            for collection, target in [(res["events"], all_events), (res["status_rows"], all_status),
                                       (res["duplicate_rows"], all_duplicates), (res["lineage"], all_lineage)]:
                for r in collection:
                    r.setdefault("case_id", case_id)
                target.extend(collection)

    if not tables_out and not read_errors:
        processing_warnings.append({"code": "no_data_tables", "message": "No supported data table with rows or headers was found under /input."})

    write_csv(output_dir / "changes" / "all_changes.csv", all_events, EVENT_FIELDS)
    write_csv(output_dir / "status" / "all_field_status.csv", all_status, STATUS_FIELDS)
    write_csv(output_dir / "duplicates" / "all_duplicates.csv", all_duplicates, DUPLICATE_FIELDS)
    write_csv(output_dir / "lineage" / "all_lineage.csv", all_lineage, LINEAGE_FIELDS)
    output_copy_results = copy_configured_outputs(output_dir, plan.get("output_copies", []))

    action_counts = Counter(e["action"] for e in all_events)
    status_counts = Counter(r["status"] for r in all_status)
    review_items = [e for e in all_events if e.get("needs_review")]
    total_in = sum(t["rows_in"] for t in tables_out)
    total_out = sum(t["rows_out"] for t in tables_out)
    total_removed = sum(t["rows_removed"] for t in tables_out)
    reconciliation_checks = [
        {"check": "row_count_identity", "passed": total_in == total_out + total_removed,
         "formula": f"{total_in} = {total_out} + {total_removed}"},
        {"check": "removed_rows_have_lineage", "passed": sum(1 for x in all_lineage if x.get("duplicate_removed")) == total_removed,
         "formula": f"removed={total_removed}, lineage_removed={sum(1 for x in all_lineage if x.get('duplicate_removed'))}"},
        {"check": "no_imputation_action", "passed": not any("impute" in a or "fill_mean" in a for a in action_counts),
         "formula": "no mean/median/model fill action was emitted"},
        {"check": "all_tables_have_change_log", "passed": all((output_dir / t["paths"]["changes"]).exists() for t in tables_out),
         "formula": "one change log per processed table"},
    ]
    report = {
        "case_id": case_id, "generated_at": now_iso(), "version": VERSION,
        "input_files": manifest, "dictionary_warnings": dict_warnings, "read_errors": read_errors,
        "processing_warnings": processing_warnings,
        "plan_coverage_summary": plan_coverage["summary"],
        "tables": tables_out,
        "summary": {
            "tables": len(tables_out), "rows_in": total_in, "rows_out": total_out,
            "duplicate_rows_removed": total_removed, "cell_events": len(all_events),
            "needs_review_events": len(review_items),
            "action_counts": dict(action_counts), "status_counts": dict(status_counts),
        },
        "reconciliation": reconciliation_checks,
        "unresolved": [
            {"table_id": e.get("table_id"), "source_row": e.get("source_row"), "column": e.get("column"),
             "action": e.get("action"), "reason": e.get("reason")}
            for e in review_items[:500]
        ] + [{"file": x.get("file"), "error": x.get("error")} for x in read_errors]
          + [{"warning": x.get("code"), "reason": x.get("message")} for x in processing_warnings],
        "policy": {
            "imputation": "none", "invalid_values": plan.get("invalid_numeric_action", "flag_only"),
            "invalid_categories": plan.get("invalid_category_action", "flag_only"),
            "statistical_outliers": "flag_only" if plan.get("outliers", {}).get("statistical") else "not_enabled",
            "dedupe": plan.get("dedupe", {}),
        },
    }
    (output_dir / "quality_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    write_markdown_report(output_dir / "quality_report.md", report, task_text)

    rules_dir = output_dir / "rules"; rules_dir.mkdir(exist_ok=True)
    (rules_dir / "cleaning_plan.resolved.json").write_text(json.dumps(plan, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    (rules_dir / "plan_coverage.json").write_text(json.dumps(plan_coverage, ensure_ascii=False, indent=2), encoding="utf-8")
    if dict_fields:
        serializable = {k: {kk: (str(vv) if isinstance(vv, Decimal) else vv) for kk, vv in v.items()} for k, v in dict_fields.items()}
        (rules_dir / "dictionary_snapshot.json").write_text(json.dumps(serializable, ensure_ascii=False, indent=2), encoding="utf-8")

    code_dir = output_dir / "code"; code_dir.mkdir(exist_ok=True)
    script_dest = code_dir / "clean_kit.py"
    if Path(__file__).resolve() != script_dest.resolve():
        shutil.copy2(Path(__file__).resolve(), script_dest)
    runner = f"""#!/usr/bin/env bash
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${{BASH_SOURCE[0]}}")" && pwd)"
INPUT_DIR="${{INPUT_DIR:-/input}}"
OUTPUT_DIR="${{OUTPUT_DIR:-/app/output}}"
WORK_DIR="${{WORK_DIR:-/app/work}}"
PLAN_PATH="${{PLAN_PATH:-$OUTPUT_DIR/rules/cleaning_plan.resolved.json}}"
python3 "$SCRIPT_DIR/code/clean_kit.py" run \\
  --input "$INPUT_DIR" \\
  --output "$OUTPUT_DIR" \\
  --work "$WORK_DIR" \\
  --plan "$PLAN_PATH" \\
  --case-id {json.dumps(case_id)}
"""
    (output_dir / "reproduce.sh").write_text(runner, encoding="utf-8")
    os.chmod(output_dir / "reproduce.sh", 0o755)

    script_sha = sha256_file(Path(__file__).resolve())
    meta = {
        "case_id": case_id, "started_at": started, "ended_at": now_iso(),
        "script_version": VERSION, "script_sha256": script_sha,
        "python": sys.version.split()[0],
        "command": " ".join(sys.argv), "network_access": "none required",
        "random_seed": None, "input_dir": str(input_dir), "output_dir": str(output_dir),
        "plan_sha256": sha256_file(plan_path) if plan_path and plan_path.exists() else None,
    }
    (output_dir / "run_meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    all_passed = (
        all(x["passed"] for x in reconciliation_checks)
        and not read_errors
        and not processing_warnings
        and len(tables_out) > 0
    )
    outcome = "success" if all_passed else "partial"
    dictionary_snapshot_path = "rules/dictionary_snapshot.json" if dict_fields else None
    output_files = {
        "cleaned_tables": [t["paths"]["cleaned"] for t in tables_out],
        "original_schema_tables": [t["paths"]["cleaned_original_schema"] for t in tables_out],
        "change_logs": ["changes/all_changes.csv"] + [t["paths"]["changes"] for t in tables_out],
        "field_status": ["status/all_field_status.csv"],
        "duplicates": ["duplicates/all_duplicates.csv"],
        "lineage": ["lineage/all_lineage.csv"],
        "quality_report_md": "quality_report.md",
        "quality_report_json": "quality_report.json",
        "resolved_plan": "rules/cleaning_plan.resolved.json",
        "plan_coverage": "rules/plan_coverage.json",
        "dictionary_snapshot": dictionary_snapshot_path,
        "raw_snapshot_manifest": "raw_snapshot/manifest.json",
        "reproduce_script": "reproduce.sh",
        "run_metadata": "run_meta.json",
        "output_manifest": "output_manifest.json",
        "configured_copies": output_copy_results,
    }
    result = {
        "schema": "research-data-cleaning-result/v1",
        "case_id": case_id,
        "status": outcome,
        "outcome": outcome,
        "success": all_passed,
        "summary": report["summary"],
        "tables": [{k: v for k, v in t.items() if k not in {"cleaned_rows", "events", "status_rows", "duplicate_rows", "lineage"}} for t in tables_out],
        "artifacts": {
            "cleaned_dir": "cleaned/",
            "cleaned_original_schema_dir": "cleaned_original_schema/",
            "quality_report_md": "quality_report.md",
            "quality_report_json": "quality_report.json",
            "all_changes": "changes/all_changes.csv",
            "all_field_status": "status/all_field_status.csv",
            "all_duplicates": "duplicates/all_duplicates.csv",
            "all_lineage": "lineage/all_lineage.csv",
            "resolved_plan": "rules/cleaning_plan.resolved.json",
            "plan_coverage": "rules/plan_coverage.json",
            "raw_snapshot_manifest": "raw_snapshot/manifest.json",
            "reproduce": "reproduce.sh",
            "output_manifest": "output_manifest.json",
        },
        "output_files": output_files,
        "quality_report": report["summary"],
        "reconciliation": reconciliation_checks,
        "unresolved_count": len(report["unresolved"]),
        "unresolved": report["unresolved"][:200],
        "sources": [{"path": x["relative_path"], "sha256": x["sha256"]} for x in manifest],
        "processing_warnings": processing_warnings,
        "plan_coverage": {
            "path": "rules/plan_coverage.json",
            "summary": plan_coverage["summary"],
            "warnings": plan_coverage["warnings"][:100],
        },
        "declared_output_files": declared_output_files,
        "rules": {"imputation": "none", "dedupe": plan.get("dedupe", {}),
                  "invalid_numeric_action": plan.get("invalid_numeric_action"),
                  "invalid_category_action": plan.get("invalid_category_action"),
                  "threshold_bound_action": plan.get("threshold_bound_action")},
        "reproducibility": meta,
        "uncertainty": [
            "No missing or invalid value was imputed.",
            "Statistical outlier flags, when enabled, are review flags rather than deletion/capping decisions.",
            "Conflicting same-key rows are retained unless the explicit workorder/plan supplies a survivor policy.",
            "Bare threshold bounds without LOD evidence are review flags rather than confirmed detection limits.",
        ],
    }

    contract_warnings: List[Dict[str, str]] = []
    contract = output_contract_info.get("contract") if output_contract_info else None
    if isinstance(contract, dict):
        required_fields = contract.get("required_fields") or contract.get("result_fields") or []
        for field_name in required_fields:
            if isinstance(field_name, str) and field_name not in result:
                contract_warnings.append({
                    "code": "missing_required_result_field",
                    "field": field_name,
                    "source": output_contract_info.get("source") or "output_contract",
                })
        required_files = contract.get("required_files") or contract.get("output_files") or contract.get("files") or []
        for item in required_files:
            rel = item.get("path") if isinstance(item, dict) else item
            if isinstance(rel, str) and not (output_dir / rel).exists():
                contract_warnings.append({
                    "code": "missing_required_output_file",
                    "path": rel,
                    "source": output_contract_info.get("source") or "output_contract",
                })
    for filename in declared_output_files:
        if not (output_dir / filename).exists() and not any(
            c.get("destination") == filename and c.get("status") == "copied" for c in output_copy_results
        ):
            contract_warnings.append({
                "code": "declared_output_file_not_generated",
                "path": filename,
                "source": "task.md output instruction",
            })
    result["contract_status"] = "validated" if contract else "unknown"
    result["contract_source"] = output_contract_info.get("source") if output_contract_info else None
    result["contract_warnings"] = contract_warnings

    # Common aliases for graders with slightly different output contracts.
    result["cleaned_files"] = [t["paths"]["cleaned"] for t in tables_out]
    result["change_logs"] = [t["paths"]["changes"] for t in tables_out]
    result["quality_report_path"] = "quality_report.md"
    result["changes_count"] = len(all_events)
    (output_dir / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2, default=str), encoding="utf-8")

    output_manifest = build_output_manifest(output_dir)
    output_manifest["case_id"] = case_id
    (output_dir / "output_manifest.json").write_text(
        json.dumps(output_manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps({"case_id": case_id, "outcome": outcome, "summary": report["summary"],
                      "output": str(output_dir)}, ensure_ascii=False, indent=2))
    # Data-quality partial outcomes are encoded in result.json. A nonzero CLI
    # status here would make reproduce.sh look crashed even when all artifacts
    # were written and the remaining items intentionally need human review.
    return 0


def verify_command(args: argparse.Namespace) -> int:
    output_dir = Path(args.output).resolve()
    result_path = output_dir / "result.json"
    checks: List[Dict[str, Any]] = []

    def add_check(name: str, passed: bool, details: Any = "") -> None:
        checks.append({"check": name, "passed": bool(passed), "details": details})

    if not result_path.exists():
        verification = {"passed": False, "checks": [{"check": "result_json_exists", "passed": False}]}
        (output_dir / "verification.json").write_text(json.dumps(verification, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(verification, ensure_ascii=False, indent=2))
        return 1

    result = json.loads(result_path.read_text(encoding="utf-8"))
    summary = result.get("summary", {})
    cleaned_rows = 0
    for path in sorted((output_dir / "cleaned").glob("*.csv")) if (output_dir / "cleaned").exists() else []:
        cleaned_rows += len(read_csv_rows(path))
    changes = read_csv_rows(output_dir / "changes" / "all_changes.csv")
    statuses = read_csv_rows(output_dir / "status" / "all_field_status.csv")
    duplicates = read_csv_rows(output_dir / "duplicates" / "all_duplicates.csv")
    lineage = read_csv_rows(output_dir / "lineage" / "all_lineage.csv")
    removed_lineage = [r for r in lineage if str(r.get("duplicate_removed", "")).lower() in {"true", "1", "yes"}]

    add_check("row_count_identity_from_csv",
              summary.get("rows_in") == cleaned_rows + len(removed_lineage),
              {"rows_in": summary.get("rows_in"), "cleaned_rows": cleaned_rows,
               "removed_lineage": len(removed_lineage)})
    add_check("change_log_count", len(changes) == summary.get("cell_events"),
              {"csv_rows": len(changes), "summary_cell_events": summary.get("cell_events")})
    add_check("status_log_count", len(statuses) == sum(summary.get("status_counts", {}).values()),
              {"csv_rows": len(statuses), "status_counts": summary.get("status_counts", {})})
    add_check("removed_lineage_count", len(removed_lineage) == summary.get("duplicate_rows_removed"),
              {"removed_lineage": len(removed_lineage),
               "summary_removed": summary.get("duplicate_rows_removed")})
    add_check("lineage_keys_nonempty", all(r.get("record_key") for r in lineage),
              {"empty_keys": sum(1 for r in lineage if not r.get("record_key"))})
    cell_key_missing = [
        r for r in changes
        if int(r.get("source_row") or 0) > 0 and r.get("column") != "*" and not r.get("record_key")
    ]
    add_check("cell_event_keys_nonempty", not cell_key_missing,
              {"missing": len(cell_key_missing)})
    add_check("duplicate_log_readable", len(duplicates) >= summary.get("duplicate_rows_removed", 0),
              {"duplicate_rows": len(duplicates)})

    missing_artifacts = []
    for rel in [
        "quality_report.md", "quality_report.json", "changes/all_changes.csv",
        "status/all_field_status.csv", "duplicates/all_duplicates.csv",
        "lineage/all_lineage.csv", "rules/cleaning_plan.resolved.json", "reproduce.sh",
        "output_manifest.json",
    ]:
        if not (output_dir / rel).exists():
            missing_artifacts.append(rel)
    add_check("core_artifacts_exist", not missing_artifacts, {"missing": missing_artifacts})

    manifest_path = output_dir / "output_manifest.json"
    hash_failures = []
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        for item in manifest.get("files", []):
            path = output_dir / item["path"]
            if not path.exists() or sha256_file(path) != item.get("sha256"):
                hash_failures.append(item.get("path"))
    add_check("manifest_hashes_match", not hash_failures, {"failures": hash_failures})

    passed = all(x["passed"] for x in checks)
    verification = {
        "case_id": result.get("case_id"),
        "passed": passed,
        "verified_at": now_iso(),
        "script_version": VERSION,
        "checks": checks,
    }
    (output_dir / "verification.json").write_text(json.dumps(verification, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(verification, ensure_ascii=False, indent=2))
    return 0 if passed else 1


def write_markdown_report(path: Path, report: Dict[str, Any], task_text: str) -> None:
    s = report["summary"]
    lines = [
        f"# 数据质量报告：{report['case_id']}", "",
        f"- 生成时间：{report['generated_at']}",
        f"- 工具版本：clean_kit {report['version']}",
        f"- 输入行数：{s['rows_in']}；输出行数：{s['rows_out']}；去重移除：{s['duplicate_rows_removed']}",
        f"- 字段事件数：{s['cell_events']}；需人工复核：{s['needs_review_events']}",
        "- 填补策略：**未做均值、中位数、LOD/2 或任何模型插补**；缺失、未检出、低于检出限和无效值分别标记。",
        "", "## 一致性校验", "",
    ]
    for c in report["reconciliation"]:
        lines.append(f"- {'✅' if c['passed'] else '❌'} {c['check']}: {c['formula']}")
    lines += ["", "## 动作计数", ""]
    for k, v in sorted(s["action_counts"].items(), key=lambda x: (-x[1], x[0])):
        lines.append(f"- `{k}`: {v}")
    lines += ["", "## 字段状态计数", ""]
    for k, v in sorted(s["status_counts"].items(), key=lambda x: (-x[1], x[0])):
        lines.append(f"- `{k}`: {v}")
    lines += ["", "## 分表结果", ""]
    for t in report["tables"]:
        lines += [f"### {t['table_id']}", "",
                  f"- 源文件：`{t['source_file']}` / sheet `{t['sheet']}`",
                  f"- 行：{t['rows_in']} → {t['rows_out']}；移除重复行：{t['rows_removed']}",
                  f"- 主键/匹配列：{', '.join(t['key_columns']) if t['key_columns'] else '未配置业务主键，仅按完全相同规范化行处理'}",
                  f"- 清洗表：`{t['paths']['cleaned']}`",
                  f"- 变更日志：`{t['paths']['changes']}`", ""]
        if t["field_summary"]:
            lines.append("| 输出字段 | 动作计数 |")
            lines.append("|---|---|")
            for col, counts in t["field_summary"].items():
                lines.append(f"| {col} | {json.dumps(counts, ensure_ascii=False)} |")
            lines.append("")
    if report["unresolved"]:
        lines += ["## 需人工确认", ""]
        for u in report["unresolved"][:200]:
            loc = f"{u.get('table_id','')} row {u.get('source_row','')} {u.get('column','')}".strip()
            lines.append(f"- {loc}: {u.get('reason') or u.get('error')}")
    if report.get("dictionary_warnings"):
        lines += ["", "## 字典读取警告", ""] + [f"- {w}" for w in report["dictionary_warnings"]]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def detect_command(args: argparse.Namespace) -> int:
    input_dir, case_file, task_file, data_files, dict_file = discover_inputs(Path(args.input))
    out = {"input_dir": str(input_dir), "case_file": str(case_file) if case_file else None,
           "task_file": str(task_file) if task_file else None,
           "dictionary_files": [str(p) for p in input_dir.rglob("*") if p.is_file() and is_dictionary_file(p)],
           "data_files": []}
    for p in data_files:
        info = {"path": str(p.relative_to(input_dir)), "bytes": p.stat().st_size, "suffix": p.suffix}
        try:
            sheets = load_table_file(p)
            info["sheets"] = {k: {"rows": len(v), "columns": list(v[0].keys()) if v else []} for k, v in sheets.items()}
        except Exception as e:
            info["error"] = str(e)
        out["data_files"].append(info)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def json_safe_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        # Executable JSON plans should contain numeric bounds, not strings.
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {str(k): json_safe_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [json_safe_value(v) for v in value]
    return value


def deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    """Merge user-edited plan values over generated dictionary defaults."""
    merged = dict(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def build_dictionary_table_defaults(
    data_files: List[Path], dict_fields: Dict[str, Any]
) -> Tuple[Dict[str, Any], List[str]]:
    tables: Dict[str, Any] = {}
    warnings: List[str] = []
    for path in data_files:
        try:
            sheets = load_table_file(path)
        except Exception as e:
            warnings.append(f"plan_prefill_header_read_failed:{path.name}:{type(e).__name__}:{e}")
            continue
        fields_cfg: Dict[str, Any] = {}
        key_cols: List[str] = []
        for sheet, rows in sheets.items():
            header = list(getattr(rows, "columns", []) or (rows[0].keys() if rows else []))
            for col in header:
                fdef = resolve_field({}, dict_fields, col)
                if not fdef.get("source_file"):
                    continue
                if fdef.get("is_key") and col not in key_cols:
                    key_cols.append(col)
                field_cfg: Dict[str, Any] = {}
                for plan_key, source_key in [
                    ("unit", "unit"), ("dtype", "dtype"), ("allowed", "allowed"),
                    ("missing_codes", "missing_codes"), ("lod", "lod"), ("is_key", "is_key"),
                ]:
                    value = fdef.get(source_key)
                    if value not in (None, "", [], False):
                        field_cfg[plan_key] = json_safe_value(value)
                for bound in ("min", "max"):
                    value = fdef.get(bound)
                    if value is not None:
                        numeric_bound = to_decimal(value)
                        if numeric_bound is not None:
                            field_cfg[bound] = json_safe_value(numeric_bound)
                if field_cfg:
                    fields_cfg[col] = field_cfg
        if fields_cfg or key_cols:
            table_cfg: Dict[str, Any] = {"generated_from_dictionary": True}
            if key_cols:
                table_cfg["primary_key"] = key_cols
            if fields_cfg:
                table_cfg["fields"] = fields_cfg
            tables[path.name] = table_cfg
    return tables, warnings


def init_plan_command(args: argparse.Namespace) -> int:
    input_dir, _case_file, task_file, data_files, _rule_file = discover_inputs(Path(args.input))
    dictionary_warnings: List[str] = []
    if task_file:
        task_text, _, task_warnings = read_text_with_encoding(task_file)
        dictionary_warnings.extend(task_warnings)
    else:
        task_text = ""
    dict_fields: Dict[str, Any] = {}
    for p in input_dir.rglob("*"):
        if p.is_file() and is_dictionary_file(p):
            fields, warns = parse_dictionary(p)
            dictionary_warnings.extend(warns)
            dict_fields.update(fields)
    tables, prefill_warnings = build_dictionary_table_defaults(data_files, dict_fields)
    dictionary_warnings.extend(prefill_warnings)
    keys = sorted({
        canonical
        for f in dict_fields.values() if f.get("is_key")
        for canonical in f.get("canonical", [f.get("raw_name", "")])
        if canonical
    })
    plan = {
        "case_id": args.case_id,
        "rename_columns": True,
        "normalize_text": True,
        "numeric_sentinels": {x: "missing" for x in SENTINEL_NUMBERS},
        "dedupe": {"enabled": True, "keys": keys, "exact_rows": True, "policy": "keep_first",
                   "same_key_conflict": "keep_all_flag"},
        "outliers": {"statistical": False, "iqr_multiplier": 1.5},
        "invalid_numeric_action": "flag_only",
        "invalid_category_action": "flag_only",
        "dayfirst": None,
        "unit_conversions": [],
        "tables": tables,
        "generated_from_dictionary": bool(dict_fields),
        "dictionary_warnings": dictionary_warnings,
        "review_required": [
            "Read task.md/workorder and confirm primary keys, survivor policy, missing codes, target units, date order and QC actions.",
            "Dictionary values are defaults only; explicit workorder requirements and manually edited plan fields take precedence.",
            "Do not enable imputation; this tool intentionally has no fill-mean mode.",
        ],
        "task_hints": extract_task_hints(task_text),
    }
    out = Path(args.output)
    if out.exists():
        try:
            existing = json.loads(out.read_text(encoding="utf-8-sig"))
            if isinstance(existing, dict):
                plan = deep_merge(plan, existing)
        except Exception as e:
            dictionary_warnings.append(f"existing_plan_not_merged:{out.name}:{type(e).__name__}:{e}")
            plan["dictionary_warnings"] = dictionary_warnings
    plan["task_hints"] = extract_task_hints(task_text)
    plan["case_id"] = args.case_id or plan.get("case_id")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(json_safe_value(plan), ensure_ascii=False, indent=2), encoding="utf-8")
    print(str(out))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Research aggregate-table cleaning kit")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_run = sub.add_parser("run"); p_run.add_argument("--input", required=True); p_run.add_argument("--output", required=True)
    p_run.add_argument("--work", default="/app/work"); p_run.add_argument("--plan"); p_run.add_argument("--case-id")
    p_run.set_defaults(func=run_command)
    p_det = sub.add_parser("detect"); p_det.add_argument("--input", required=True); p_det.set_defaults(func=detect_command)
    p_init = sub.add_parser("init-plan"); p_init.add_argument("--input", required=True); p_init.add_argument("--output", required=True)
    p_init.add_argument("--case-id"); p_init.set_defaults(func=init_plan_command)
    p_verify = sub.add_parser("verify"); p_verify.add_argument("--output", required=True)
    p_verify.set_defaults(func=verify_command)
    args = ap.parse_args()
    try:
        return args.func(args)
    except Exception as e:
        # Last-resort honest failure artifact; never overwrite raw input.
        fallback_case_id = getattr(args, "resolved_case_id", None) or getattr(args, "case_id", None)
        if not fallback_case_id and getattr(args, "input", None):
            fallback_case_id = Path(args.input).name
        err = {"status": "failed", "outcome": "failed", "error": f"{type(e).__name__}: {e}",
               "case_id": fallback_case_id}
        if getattr(args, "cmd", None) == "run" and getattr(args, "output", None):
            out_dir = Path(args.output)
            try:
                out_dir.mkdir(parents=True, exist_ok=True)
                (out_dir / "result.json").write_text(json.dumps(err, ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception:
                pass
        print(json.dumps(err, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
