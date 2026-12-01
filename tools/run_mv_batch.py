#!/usr/bin/env python3
"""Stage F: Verify candidate emails strictly via ~/sapphire-brain/tools/mv_verify.py --agent antigravity.

Never calls MillionVerifier API directly. Respects the shared daily cap in verify/mv_config.json.
Carries over unverified eligible leads to engine/queue/carryover_verify.csv if cap is reached.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
from pathlib import Path

from common import (
    ALL_COLS,
    FREE_MAIL_DOMAINS,
    MV_VERIFY,
    QUEUE_DIR,
    ROLE_LOCALS,
    WORK_DIR,
    append_csv_rows,
    email_domain,
    ensure_dirs,
    get_mv_status,
    norm_domain,
    populate_qa_columns,
    read_csv_rows,
    ts_dhaka,
    write_csv_rows,
)

CARRYOVER_FILE = QUEUE_DIR / "carryover_verify.csv"
EMAIL_RE = re.compile(r"^[a-z0-9._%+\-]+@([a-z0-9\-]+\.)+[a-z]{2,}$")
PLACEHOLDER_RE = re.compile(r"\b(unknown|tbd|placeholder|lorem|none|n/a|test)\b|\{\{|\}\}", re.I)


def is_eligible_for_mv(row: dict[str, str]) -> tuple[bool, str]:
    verdict = (row.get("verdict") or "").strip().lower()
    if verdict == "reject":
        return False, row.get("reject_reason") or "rejected_in_research"
    country = (row.get("country") or "").strip().upper()
    if country in ("CA", "CANADA", "CN", "CHINA", "HK", "HONG KONG", "HK/CHINA"):
        return False, "legal_review_country"
    if country not in ("US", "USA", "UK", "GB", "AU", "AUS", "UNITED STATES", "UNITED KINGDOM", "AUSTRALIA"):
        return False, f"outside_us_uk_au:{country or 'unknown'}"

    for req in ("company", "domain", "decision_maker", "dm_title", "dm_source_url", "dm_proof_quote",
                "the_gap", "gap_evidence_url_1", "gap_evidence_url_2", "hook", "hook_source_url"):
        val = (row.get(req) or "").strip()
        if not val or PLACEHOLDER_RE.search(val):
            return False, f"missing_or_unknown_{req}"

    for url_col in ("dm_source_url", "gap_evidence_url_1", "gap_evidence_url_2", "hook_source_url"):
        if not (row.get(url_col) or "").strip().startswith(("http://", "https://")):
            return False, f"invalid_url_{url_col}"

    try:
        score = int(float(row.get("score") or 0))
    except ValueError:
        score = 0
    if score < 8:
        return False, f"score_below_8:{score}"

    em = (row.get("email") or "").strip().lower()
    if not EMAIL_RE.match(em):
        return False, "invalid_email_format"
    local, edom = em.split("@", 1)
    if edom in FREE_MAIL_DOMAINS:
        return False, "free_mail"
    if local.split("+")[0].replace(".", "") in ROLE_LOCALS:
        return False, "role_address"

    return True, "eligible"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--in", dest="inputs", nargs="*", default=[], help="Input researched CSV files")
    ap.add_argument("--passed-out", type=Path, required=True)
    ap.add_argument("--rejected-out", type=Path, required=True)
    ap.add_argument("--legal-out", type=Path, required=True)
    ap.add_argument("--include-carryover", action="store_true", help="Also verify carryover_verify.csv rows first")
    args = ap.parse_args()

    ensure_dirs()
    all_rows: list[dict[str, str]] = []
    if args.include_carryover and CARRYOVER_FILE.exists():
        all_rows.extend(read_csv_rows(CARRYOVER_FILE))
        CARRYOVER_FILE.unlink()
    for p in args.inputs:
        all_rows.extend(read_csv_rows(Path(p)))

    eligible: list[dict[str, str]] = []
    rejected: list[dict[str, str]] = []
    legal: list[dict[str, str]] = []
    seen_doms: set[str] = set()

    for r in all_rows:
        row = populate_qa_columns(r, owner=r.get("owner") or "antigravity-worker")
        dom = norm_domain(row.get("domain", ""))
        if not dom or dom in seen_doms:
            continue
        seen_doms.add(dom)

        ok, reason = is_eligible_for_mv(row)
        if not ok:
            if reason == "legal_review_country":
                row["verdict"] = "legal_review"
                row["status"] = "legal_review"
                row["reject_reason"] = row.get("reject_reason") or "canada_or_china_legal_review"
                legal.append(row)
            else:
                row["verdict"] = "reject"
                row["status"] = "rejected_quality"
                row["reject_reason"] = reason
                rejected.append(row)
        else:
            eligible.append(row)

    passed_mv: list[dict[str, str]] = []
    carryover: list[dict[str, str]] = []
    mv_stats = {"eligible": len(eligible), "mv_checked": 0, "mv_ok": 0, "mv_rejected": 0, "cap_reached": False, "credits_used_this_run": 0}

    if eligible:
        st = get_mv_status()
        if st.get("remaining", 0) <= 0:
            mv_stats["cap_reached"] = True
            carryover.extend(eligible)
        else:
            tmp_in = WORK_DIR / "mv_input_tmp.csv"
            tmp_out = WORK_DIR / "mv_output_tmp.csv"
            write_csv_rows(tmp_in, ALL_COLS, eligible)
            proc = subprocess.run(
                ["python3", str(MV_VERIFY), "--agent", "antigravity", "--csv", str(tmp_in), "--email-col", "email", "--out", str(tmp_out)],
                capture_output=True, text=True, timeout=600
            )
            try:
                mv_json = json.loads(proc.stdout)
                mv_stats["credits_used_this_run"] = mv_json.get("credits_used_this_run", 0)
                mv_stats["cap_reached"] = bool(mv_json.get("cap_reached", False)) or proc.returncode == 2
            except Exception:
                mv_stats["cap_reached"] = (proc.returncode == 2)

            res_by_email: dict[str, dict[str, str]] = {}
            for mr in read_csv_rows(tmp_out):
                em = (mr.get("email") or "").strip().lower()
                if em:
                    res_by_email[em] = mr

            now_str = ts_dhaka()
            for row in eligible:
                em = (row.get("email") or "").strip().lower()
                mr = res_by_email.get(em)
                if not mr or mr.get("status") == "blocked_cap":
                    carryover.append(row)
                    mv_stats["cap_reached"] = True
                    continue

                mv_stats["mv_checked"] += 1
                is_pass = str(mr.get("pass", "")).strip().lower() == "true"
                mv_res = (mr.get("mv_result") or mr.get("reason") or "").strip()
                is_catch_all = "catch_all" in (mr.get("reason") or "").lower() or mv_res == "catch_all"
                row["mv_result"] = mv_res or ("ok" if is_pass else "fail")
                row["mv_catch_all"] = "true" if is_catch_all else "false"
                row["mv_checked_at"] = now_str
                row["verification_result"] = row["mv_result"]
                row["verified_at"] = now_str

                if is_pass:
                    mv_stats["mv_ok"] += 1
                    row["verdict"] = "mv_ok_pending_qa"
                    row["status"] = "pending_qa"
                    passed_mv.append(row)
                else:
                    mv_stats["mv_rejected"] += 1
                    row["verdict"] = "reject"
                    row["status"] = "rejected_mv"
                    row["reject_reason"] = f"mv_{mr.get('reason') or mv_res}"
                    rejected.append(row)

    if carryover:
        append_csv_rows(CARRYOVER_FILE, ALL_COLS, carryover)
    write_csv_rows(args.passed_out, ALL_COLS, passed_mv)
    write_csv_rows(args.rejected_out, ALL_COLS, rejected)
    write_csv_rows(args.legal_out, ALL_COLS, legal)

    mv_stats["carryover_count"] = len(carryover)
    mv_stats["pre_mv_rejected"] = len(rejected) - mv_stats["mv_rejected"]
    mv_stats["legal_review"] = len(legal)
    mv_stats["mv_status_after"] = get_mv_status()
    print(json.dumps(mv_stats, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
