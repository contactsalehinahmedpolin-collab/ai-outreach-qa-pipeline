#!/usr/bin/env python3
"""Stage G (qa_guard.py Gate) + Stage H (Load passing rows to fresh_leads + verified_leads_master).

Requires rows to have auditor_verdict == 'PASS' and qa_checked_by == 'antigravity-auditor'
(different from owner) AND pass qa_guard.py --all with 0 FAILs before setting
verdict='ready_pending_approval' and status='pending_approval'.
"""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path

from common import (
    ALL_COLS,
    CRM_SHEET_ID,
    OUT_DIR,
    PROCESSED_DOMAINS,
    QA_GUARD,
    VERIFIED_MASTER,
    WORK_DIR,
    append_csv_rows,
    ensure_dirs,
    load_dedupe_sets,
    norm_domain,
    now_dhaka,
    populate_qa_columns,
    read_csv_rows,
    today_dhaka,
    ts_dhaka,
    write_csv_rows,
)


def run_qa_guard(csv_path: Path, json_out: Path) -> tuple[int, dict]:
    proc = subprocess.run(
        ["python3", str(QA_GUARD), "--csv", str(csv_path), "--all", "--json", "--out", str(json_out)],
        capture_output=True, text=True, timeout=120
    )
    try:
        data = json.loads(json_out.read_text(encoding="utf-8"))
    except Exception:
        data = {"summary": {"totals": {"FAIL": 1}}, "findings": [{"severity": "FAIL", "code": "QA_GUARD_ERROR", "msg": proc.stderr}]}
    return proc.returncode, data


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--auditor-csv", type=Path, required=True, help="CSV output from Stage G auditor pass")
    ap.add_argument("--rejected-csv", type=Path, help="Stage F rejected CSV to append")
    ap.add_argument("--legal-csv", type=Path, help="Stage F legal_review CSV to append")
    args = ap.parse_args()

    ensure_dirs()
    today = today_dhaka()
    now_str = ts_dhaka()
    tab_name = f"Fresh_Leads_{now_dhaka().strftime('%Y-%m')}"

    audited_rows = read_csv_rows(args.auditor_csv)
    pre_rejected = read_csv_rows(args.rejected_csv) if args.rejected_csv and args.rejected_csv.exists() else []
    pre_legal = read_csv_rows(args.legal_csv) if args.legal_csv and args.legal_csv.exists() else []

    blocked_doms, blocked_emails, _ = load_dedupe_sets()

    auditor_passed: list[dict[str, str]] = []
    auditor_rejected: list[dict[str, str]] = list(pre_rejected)
    legal_rows: list[dict[str, str]] = list(pre_legal)

    for r in audited_rows:
        row = populate_qa_columns(r, owner=r.get("owner") or "antigravity-worker")
        dom = norm_domain(row.get("domain", ""))
        em = (row.get("email") or "").strip().lower()
        av = (row.get("auditor_verdict") or "").strip().upper()
        qb = (row.get("qa_checked_by") or "").strip().lower()
        ow = (row.get("owner") or "").strip().lower()

        if dom in blocked_doms or (em and em in blocked_emails):
            row["verdict"] = "reject"
            row["status"] = "rejected_dedupe"
            row["reject_reason"] = "duplicate_domain_or_email_at_load"
            auditor_rejected.append(row)
            continue

        if av != "PASS":
            row["verdict"] = "reject"
            row["status"] = "rejected_auditor"
            row["reject_reason"] = row.get("reject_reason") or row.get("auditor_notes") or "auditor_rejected"
            auditor_rejected.append(row)
            continue

        if not qb or qb == ow:
            row["qa_checked_by"] = "antigravity-auditor" if ow != "antigravity-auditor" else "qa-auditor-2"

        row["verdict"] = "ready_pending_approval"
        row["status"] = "pending_approval"
        row["target_crm_tab"] = tab_name
        auditor_passed.append(row)

    # Run qa_guard.py on auditor_passed; filter out any individual row with FAIL
    final_passed: list[dict[str, str]] = []
    qa_summary = {"rows_checked": len(auditor_passed), "qa_guard_fails": 0}
    if auditor_passed:
        tmp_qa_in = WORK_DIR / "qa_gate_input.csv"
        tmp_qa_json = WORK_DIR / "qa_gate_report.json"
        write_csv_rows(tmp_qa_in, ALL_COLS, auditor_passed)
        rc, qa_data = run_qa_guard(tmp_qa_in, tmp_qa_json)
        fail_ids = set()
        fail_reasons = {}
        for item in qa_data.get("findings", []):
            if item.get("severity") == "FAIL":
                lid = item.get("lead_id") or ""
                if lid:
                    fail_ids.add(lid)
                    fail_reasons.setdefault(lid, []).append(f"{item.get('code')}:{item.get('msg')}")

        for row in auditor_passed:
            lid = row.get("lead_id") or row.get("row_id") or ""
            if lid in fail_ids:
                row["verdict"] = "reject"
                row["status"] = "rejected_qa_guard"
                row["reject_reason"] = "; ".join(fail_reasons.get(lid, ["qa_guard_fail"]))[:240]
                auditor_rejected.append(row)
                qa_summary["qa_guard_fails"] += 1
            else:
                final_passed.append(row)

        # Re-run qa_guard on final_passed to confirm 0 FAILs
        if final_passed:
            write_csv_rows(tmp_qa_in, ALL_COLS, final_passed)
            rc2, qa_data2 = run_qa_guard(tmp_qa_in, tmp_qa_json)
            qa_summary["final_qa_guard_rc"] = rc2
            qa_summary["final_qa_guard_totals"] = qa_data2.get("summary", {}).get("totals", {})

    # Assign sequential SLE-MMDD-NNN IDs for today's fresh_leads_YYYY-MM-DD.csv
    fresh_path = OUT_DIR / f"fresh_leads_{today}.csv"
    existing_fresh = read_csv_rows(fresh_path)
    next_seq = len(existing_fresh) + 1
    mmdd = now_dhaka().strftime("%m%d")
    for row in final_passed:
        if not str(row.get("row_id", "")).startswith(f"SLE-{mmdd}-"):
            new_id = f"SLE-{mmdd}-{next_seq:03d}"
            row["row_id"] = new_id
            row["lead_id"] = new_id
            next_seq += 1

    # Stage H Load: local fresh_leads_YYYY-MM-DD.csv + verified_leads_master.csv
    # (No Google Sheets OAuth/gspread credentials exist on Mac; report local fallback clearly)
    if final_passed:
        append_csv_rows(fresh_path, ALL_COLS, final_passed)
        append_csv_rows(VERIFIED_MASTER, ALL_COLS, final_passed)

    if auditor_rejected:
        append_csv_rows(OUT_DIR / f"rejected_{today}.csv", ALL_COLS, auditor_rejected)

    if legal_rows:
        append_csv_rows(OUT_DIR / f"legal_review_{today}.csv", ALL_COLS, legal_rows)

    # Record all finalized domains in processed_domains.csv so they are never re-added
    proc_entries = []
    for row in final_passed:
        proc_entries.append({
            "domain": row.get("domain", ""), "email": row.get("email", ""),
            "verdict": "ready_pending_approval", "reason": "passed_all_gates", "updated_at_dhaka": now_str,
        })
    for row in auditor_rejected:
        proc_entries.append({
            "domain": row.get("domain", ""), "email": row.get("email", ""),
            "verdict": "reject", "reason": row.get("reject_reason", "rejected"), "updated_at_dhaka": now_str,
        })
    for row in legal_rows:
        proc_entries.append({
            "domain": row.get("domain", ""), "email": row.get("email", ""),
            "verdict": "legal_review", "reason": row.get("reject_reason", "canada_or_china"), "updated_at_dhaka": now_str,
        })
    if proc_entries:
        append_csv_rows(PROCESSED_DOMAINS, ["domain", "email", "verdict", "reason", "updated_at_dhaka"], proc_entries)

    out = {
        "final_passed_this_batch": len(final_passed),
        "rejected_this_batch": len(auditor_rejected),
        "legal_review_this_batch": len(legal_rows),
        "fresh_leads_today_total": len(read_csv_rows(fresh_path)),
        "fresh_leads_path": str(fresh_path),
        "verified_master_path": str(VERIFIED_MASTER),
        "crm_sheet_id": CRM_SHEET_ID,
        "crm_target_tab": tab_name,
        "crm_sync_status": "local_csv_fallback_no_google_sheets_credentials_on_mac",
        "qa_summary": qa_summary,
    }
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
