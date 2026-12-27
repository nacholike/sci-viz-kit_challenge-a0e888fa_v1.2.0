#!/usr/bin/env python3
"""Offline end-to-end checks for clean_kit. No network or hidden cases used."""
from __future__ import annotations

import csv
import hashlib
import json
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
KIT = HERE / "clean_kit.py"
sys.path.insert(0, str(HERE))
import clean_kit as ck  # noqa: E402


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def write_csv(path: Path, header: list[str], rows: list[list[object]], encoding: str = "gb18030") -> None:
    import io
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(header)
    w.writerows(rows)
    path.write_bytes(buf.getvalue().encode(encoding))


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="clean-kit-test-") as td:
        root = Path(td)
        inp = root / "input"; out = root / "output"; work = root / "work"
        inp.mkdir(); work.mkdir()

        (inp / "case.json").write_text(json.dumps({"case_id": "synthetic-clean-001"}, ensure_ascii=False), encoding="utf-8")
        (inp / "task.md").write_text(
            "# 清洗工单\n按样品编号 sample_id 识别重复；-999 是缺失哨兵；不得插补；浓度范围 0–100 mg/L；统一单位。\n",
            encoding="utf-8",
        )
        write_csv(
            inp / "data_dictionary.csv",
            ["字段名", "标准名", "单位", "数据类型", "最小值", "最大值", "允许值", "缺失值", "检出限", "是否主键"],
            [
                ["sample_id", "样品编号", "", "id", "", "", "", "", "", "是"],
                ["group", "处理组", "", "category", "", "", "对照;A;B;C;D", "", "", ""],
                ["measure_date", "测定日期", "", "date", "", "", "", "", "", ""],
                ["conc_mgL", "浓度", "mg/L", "numeric", "0", "100", "", "-999;-9999", "0.01", ""],
                ["count", "计数", "次", "integer", "0", "1000", "", "", "", ""],
            ],
            encoding="utf-8-sig",
        )
        rows = [
            ["S001", "A", "2026/01/01", "12.5", "3"],
            [" s001 ", "A", "2026-01-01", "12.5", "3"],
            ["S002", "A", "2026-01-02", "-999", "4"],
            ["S003", "B", "2026-01-03", "未检出", "5"],
            ["S004", "B", "2026-01-04", "<0.01", "6"],
            ["S005", "B", "2026-01-05", "999", "7"],
            ["S006", "C", "bad-date", "8.0", "8"],
            ["S007", "C", "2026-01-07", "10 mg/L", "9"],
            ["S008", "C", "2026-01-08", "0.02 g/L", "10"],
            ["S009", "D", "2026-01-09", "11.0", "11"],
            ["S009", "D", "2026-01-09", "13.0", "11"],
            ["S010", "D", "2026-01-10", "14.0", "12"],
        ]
        write_csv(inp / "dirty_aggregate.csv", ["sample_id", "group", "measure_date", "conc_mgL", "count"], rows)
        plan = {
            "case_id": "synthetic-clean-001",
            "dedupe": {"enabled": True, "keys": ["sample_id"], "policy": "keep_first", "same_key_conflict": "keep_all_flag"},
            "tables": {
                "dirty_aggregate.csv": {
                    "primary_key": ["sample_id"],
                    "fields": {"conc_mgL": {"target_unit": "mg/L"}},
                }
            },
        }
        (inp / "cleaning_plan.json").write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")

        cmd = [sys.executable, str(KIT), "run", "--input", str(inp), "--output", str(out), "--work", str(work)]
        p = subprocess.run(cmd, text=True, capture_output=True)
        if p.returncode != 0:
            print("STDOUT", p.stdout); print("STDERR", p.stderr)
            raise AssertionError("clean_kit run failed")
        result = json.loads((out / "result.json").read_text(encoding="utf-8"))
        report = json.loads((out / "quality_report.json").read_text(encoding="utf-8"))
        assert result["case_id"] == "synthetic-clean-001"
        assert result["outcome"] == "success", result
        s = result["summary"]
        assert s["rows_in"] == 12 and s["rows_out"] == 11 and s["duplicate_rows_removed"] == 1, s
        sc = s["status_counts"]
        for status in ["missing_sentinel", "not_detected", "below_lod", "out_of_range", "invalid_date"]:
            assert sc.get(status, 0) >= 1, (status, sc)
        actions = s["action_counts"]
        assert actions.get("duplicate_removed") == 1, actions
        assert actions.get("key_conflict_flagged") == 2, actions
        assert actions.get("convert_unit", 0) >= 1, actions
        assert all(x["passed"] for x in result["reconciliation"]), result["reconciliation"]

        cleaned_path = out / "cleaned" / "dirty_aggregate.csv"
        with cleaned_path.open(encoding="utf-8-sig", newline="") as f:
            cleaned = list(csv.DictReader(f))
        by_id = {r["样品编号"]: r for r in cleaned}
        # First duplicate kept once; sentinel/invalid/censored values are blank, never filled.
        assert len([r for r in cleaned if r["样品编号"].upper() == "S001"]) == 1
        assert by_id["S002"]["浓度"] == ""
        assert by_id["S003"]["浓度"] == ""
        assert by_id["S004"]["浓度"] == ""
        # Default QC policy preserves an out-of-range numeric value and flags it;
        # explicit nullify_and_flag is tested separately through the plan contract.
        assert by_id["S005"]["浓度"] == "999", by_id["S005"]
        assert by_id["S008"]["浓度"] == "20", by_id["S008"]
        # Conflicting same-key records are both retained.
        assert len([r for r in cleaned if r["样品编号"] == "S009"]) == 2

        changes = list(csv.DictReader((out / "changes" / "all_changes.csv").open(encoding="utf-8-sig")))
        assert len(changes) == s["cell_events"]
        assert any(e["action"] == "convert_unit" and "g/L->mg/L" in e["reason"] for e in changes)
        qc_events = [e for e in changes if e["action"] == "flag_out_of_range"]
        assert qc_events and all(e["record_key"] for e in qc_events), qc_events
        assert (out / "raw_snapshot" / "dirty_aggregate.csv").exists()
        manifest = json.loads((out / "raw_snapshot" / "manifest.json").read_text(encoding="utf-8"))
        assert any(x["relative_path"] == "dirty_aggregate.csv" and len(x["sha256"]) == 64 for x in manifest)

        hash1 = sha(cleaned_path)
        out2 = root / "output2"
        p2 = subprocess.run([sys.executable, str(KIT), "run", "--input", str(inp), "--output", str(out2), "--work", str(work)],
                            text=True, capture_output=True)
        assert p2.returncode == 0, p2.stderr
        assert sha(out2 / "cleaned" / "dirty_aggregate.csv") == hash1, "cleaning is not deterministic"

        runner_text = (out / "reproduce.sh").read_text(encoding="utf-8")
        assert "--plan" in runner_text and "cleaning_plan.resolved.json" in runner_text
        reproduce = subprocess.run(
            ["bash", str(out / "reproduce.sh")],
            env={**__import__("os").environ, "INPUT_DIR": str(inp), "OUTPUT_DIR": str(out), "WORK_DIR": str(work)},
            text=True, capture_output=True,
        )
        assert reproduce.returncode == 0, reproduce.stderr
        assert sha(out / "cleaned" / "dirty_aggregate.csv") == hash1, "reproduce.sh changed cleaned output"

        detect = subprocess.run([sys.executable, str(KIT), "detect", "--input", str(inp)], text=True, capture_output=True)
        assert detect.returncode == 0 and "dirty_aggregate.csv" in detect.stdout

        init_plan_path = work / "init_plan.json"
        init_cmd = [sys.executable, str(KIT), "init-plan", "--input", str(inp),
                    "--output", str(init_plan_path), "--case-id", "init-case"]
        init_p = subprocess.run(init_cmd, text=True, capture_output=True)
        assert init_p.returncode == 0, init_p.stderr
        initialized = json.loads(init_plan_path.read_text(encoding="utf-8"))
        init_table = initialized["tables"]["dirty_aggregate.csv"]
        assert init_table["primary_key"] == ["sample_id"], init_table
        assert init_table["fields"]["conc_mgL"]["unit"] == "mg/L", init_table
        assert init_table["fields"]["conc_mgL"]["min"] == 0
        assert init_table["fields"]["conc_mgL"]["max"] == 100
        assert init_table["fields"]["conc_mgL"]["lod"] == "0.01"
        assert init_table["generated_from_dictionary"] is True

        # CLI end-to-end: the generated plan must run without Decimal/str QC errors.
        init_out = root / "output_from_init"
        init_run = subprocess.run(
            [sys.executable, str(KIT), "run", "--input", str(inp), "--output", str(init_out),
             "--work", str(work), "--plan", str(init_plan_path)],
            text=True, capture_output=True,
        )
        assert init_run.returncode == 0, init_run.stderr
        init_result = json.loads((init_out / "result.json").read_text(encoding="utf-8"))
        assert init_result["status"] == "success", init_result
        assert init_result["summary"]["tables"] == 1, init_result
        assert not json.loads((init_out / "quality_report.json").read_text())["read_errors"]
        assert (init_out / "cleaned" / "dirty_aggregate.csv").exists()
        assert (init_out / "rules" / "plan_coverage.json").exists()
        assert (init_out / "output_manifest.json").exists()
        verify_run = subprocess.run(
            [sys.executable, str(KIT), "verify", "--output", str(init_out)],
            text=True, capture_output=True,
        )
        assert verify_run.returncode == 0, verify_run.stdout + verify_run.stderr

        # Re-running init must preserve manually confirmed/workorder overrides.
        initialized["invalid_numeric_action"] = "cap"
        init_table["fields"]["conc_mgL"]["target_unit"] = "μg/mL"
        init_plan_path.write_text(json.dumps(initialized, ensure_ascii=False), encoding="utf-8")
        init_p2 = subprocess.run(init_cmd, text=True, capture_output=True)
        assert init_p2.returncode == 0, init_p2.stderr
        preserved = json.loads(init_plan_path.read_text(encoding="utf-8"))
        assert preserved["invalid_numeric_action"] == "cap"
        assert preserved["tables"]["dirty_aggregate.csv"]["fields"]["conc_mgL"]["target_unit"] == "μg/mL"

    # Mixed exact duplicates and same-key metric conflicts in one group.
    plan = ck.load_plan(None, Path("/tmp"), {}, "")
    plan["dedupe"].update({"keys": ["id"], "policy": "keep_first", "same_key_conflict": "keep_all_flag"})
    mixed_rows = [
        {"id": " s1 ", "date": "2026/01/01", "v": "12"},
        {"id": "S1", "date": "2026-01-01", "v": "12"},
        {"id": "S1", "date": "2026-01-01", "v": "13"},
    ]
    mixed = ck.process_table(Path("mixed.csv"), "mixed", mixed_rows, {"primary_key": ["id"]}, {}, plan, "mixed-case")
    assert mixed["rows_in"] == 3 and mixed["rows_out"] == 2 and mixed["rows_removed"] == 1, mixed
    mixed_actions = Counter(e["action"] for e in mixed["events"])
    assert mixed_actions["duplicate_removed"] == 1, mixed_actions
    assert mixed_actions["key_conflict_flagged"] == 2, mixed_actions

    # Censored-value transcription variants and true zero.
    variant_rows = [
        {"x": "低于检出限（0.01 mg/L）"},
        {"x": "LOD=0.01 mg/L"},
        {"x": "未检出 ND"},
        {"x": "0"},
    ]
    variants = ck.process_table(Path("variants.csv"), "variants", variant_rows, {}, {}, plan, "variant-case")
    by_raw = {r["raw_value"]: r["status"] for r in variants["status_rows"]}
    assert by_raw["低于检出限（0.01 mg/L）"] == "below_lod", by_raw
    assert by_raw["LOD=0.01 mg/L"] == "below_lod", by_raw
    assert by_raw["未检出 ND"] == "not_detected", by_raw
    zero_rows = [r for r in variants["cleaned_rows"] if r["x"] == "0"]
    assert len(zero_rows) == 1
    assert ck.classify_censored("<0.01", "<0.01", {"lod": ""}, {}) == "below_threshold"
    assert ck.classify_censored("<0.01", "<0.01", {"lod": "0.01"}, {}) == "below_lod"
    threshold_res = ck.process_table(
        Path("threshold.csv"), "threshold", [{"id": "1", "x": "<0.01 mg/L"}],
        {"primary_key": ["id"]}, {}, plan, "threshold-case",
    )
    threshold_status = threshold_res["status_rows"][0]
    assert threshold_status["status"] == "below_threshold", threshold_status
    assert threshold_status["needs_review"] is True
    assert threshold_res["cleaned_rows"][0]["x"] == "<0.01 mg/L"
    nullify_threshold_plan = ck.load_plan(None, Path("/tmp"), {}, "")
    nullify_threshold_plan["threshold_bound_action"] = "nullify_and_flag"
    nullified_threshold = ck.process_table(
        Path("threshold.csv"), "threshold", [{"id": "1", "x": "<0.01 mg/L"}],
        {"primary_key": ["id"]}, {}, nullify_threshold_plan, "threshold-null-case",
    )
    assert nullified_threshold["cleaned_rows"][0]["x"] == ""

    # Ambiguous day/month dates are preserved and flagged when dayfirst is null.
    date_dict = {
        "d": {"raw_name": "d", "canonical": ["d"], "aliases": ["d"], "unit": "",
              "dtype": "date", "min": None, "max": None, "allowed": [],
              "missing_codes": [], "lod": "", "is_key": False}
    }
    amb_res = ck.process_table(
        Path("dates.csv"), "dates", [{"id": "1", "d": "03/04/2026"}],
        {"primary_key": ["id"]}, date_dict, plan, "date-case",
    )
    amb_status = amb_res["status_rows"][0]
    assert amb_status["status"] == "ambiguous_date", amb_status
    assert amb_res["cleaned_rows"][0]["d"] == "03/04/2026"
    explicit_date_plan = ck.load_plan(None, Path("/tmp"), {}, "")
    explicit_date_plan["dayfirst"] = True
    dmy_res = ck.process_table(
        Path("dates.csv"), "dates", [{"id": "1", "d": "03/04/2026"}],
        {"primary_key": ["id"]}, date_dict, explicit_date_plan, "date-case",
    )
    assert dmy_res["cleaned_rows"][0]["d"] == "2026-04-03"

    # Incompatible units retain the original value and request review.
    enzyme_dict = {
        "enzyme": {"raw_name": "enzyme", "canonical": ["enzyme"], "aliases": ["enzyme"],
                   "unit": "IU/mL", "dtype": "numeric", "min": "0", "max": "100",
                   "allowed": [], "missing_codes": [], "lod": "", "is_key": False}
    }
    unit_fail_res = ck.process_table(
        Path("enzyme.csv"), "enzyme", [{"id": "1", "enzyme": "999 mg/L"}],
        {"primary_key": ["id"]}, enzyme_dict, plan, "unit-fail-case",
    )
    unit_fail_status = unit_fail_res["status_rows"][0]
    assert unit_fail_status["status"] == "unknown_unit", unit_fail_status
    assert unit_fail_status["needs_review"] is True
    assert unit_fail_res["cleaned_rows"][0]["enzyme"] == "999 mg/L"
    assert any(e["action"] == "unit_conversion_skipped" for e in unit_fail_res["events"])

    # Removed duplicate lineage retains a non-empty business/row key.
    removed_lineage = [x for x in mixed["lineage"] if x["action"] == "removed_duplicate"]
    assert removed_lineage and all(x["record_key"] for x in removed_lineage), mixed["lineage"]

    # Dictionary unit is the default target_unit even without a plan override.
    unit_dict = {
        "conc": {
            "raw_name": "conc", "canonical": ["conc"], "aliases": ["conc"],
            "unit": "mg/L", "dtype": "numeric", "min": None, "max": None,
            "allowed": [], "missing_codes": [], "lod": "", "is_key": False,
        }
    }
    unit_plan = ck.load_plan(None, Path("/tmp"), {}, "")
    unit_res = ck.process_table(
        Path("unit.csv"), "unit", [{"id": "1", "conc": "0.02 g/L"}],
        {"primary_key": ["id"]}, unit_dict, unit_plan, "unit-case",
    )
    assert unit_res["cleaned_rows"][0]["conc"] == "20", unit_res["cleaned_rows"]
    assert any(e["action"] == "convert_unit" for e in unit_res["events"])

    # Positive 9999 is not a default sentinel without dictionary/workorder config.
    count_dict = {
        "count": {
            "raw_name": "count", "canonical": ["count"], "aliases": ["count"],
            "unit": "", "dtype": "integer", "min": None, "max": None,
            "allowed": [], "missing_codes": [], "lod": "", "is_key": False,
        }
    }
    sentinel_res = ck.process_table(
        Path("count.csv"), "count", [{"id": "1", "count": "9999"}],
        {"primary_key": ["id"]}, count_dict, unit_plan, "sentinel-case",
    )
    assert sentinel_res["cleaned_rows"][0]["count"] == "9999"
    assert not any(r["status"] == "missing_sentinel" for r in sentinel_res["status_rows"])

    # Composite key columns after the flagged field are still fully recorded.
    qc_dict = {
        "v": {
            "raw_name": "v", "canonical": ["v"], "aliases": ["v"],
            "unit": "", "dtype": "numeric", "min": ck.Decimal("0"), "max": ck.Decimal("100"),
            "allowed": [], "missing_codes": [], "lod": "", "is_key": False,
        }
    }
    key_res = ck.process_table(
        Path("composite.csv"), "composite",
        [{"v": "999", "region": " BJ ", "year": "2026"}],
        {"primary_key": ["region", "year"]}, qc_dict, unit_plan, "composite-case",
    )
    assert key_res["status_rows"][0]["record_key"] == "bj|2026", key_res["status_rows"]

    with tempfile.TemporaryDirectory(prefix="clean-kit-io-") as td:
        td_path = Path(td)
        utf16 = td_path / "utf16.csv"
        utf16.write_text("id,x\n1,浓度\n", encoding="utf-16")
        text, encoding, warnings = ck.read_text_with_encoding(utf16)
        assert encoding == "utf-16" and "浓度" in text, (encoding, warnings)

        header_only = td_path / "empty_status.csv"
        ck.write_csv(header_only, [], ck.STATUS_FIELDS)
        with header_only.open(encoding="utf-8-sig", newline="") as f:
            assert next(csv.reader(f)) == ck.STATUS_FIELDS

        empty_in = td_path / "empty_input"
        empty_out = td_path / "empty_output"
        empty_work = td_path / "empty_work"
        empty_in.mkdir(); empty_out.mkdir(); empty_work.mkdir()
        empty_run = subprocess.run(
            [sys.executable, str(KIT), "run", "--input", str(empty_in),
             "--output", str(empty_out), "--work", str(empty_work)],
            text=True, capture_output=True,
        )
        assert empty_run.returncode == 0, empty_run.stderr
        empty_result = json.loads((empty_out / "result.json").read_text(encoding="utf-8"))
        assert empty_result["status"] == "partial"
        assert any(w.get("code") == "no_data_tables" for w in empty_result["processing_warnings"])

    print("PASS: clean_kit v1.2.0 checks (typed init plan, CLI e2e, verify, threshold preservation, event keys, coverage/manifest)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
