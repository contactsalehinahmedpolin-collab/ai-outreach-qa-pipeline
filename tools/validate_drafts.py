#!/usr/bin/env python3
"""Deterministic validator for Stage I drafts_YYYY-MM-DD.csv.

Ensures:
- status is ALWAYS 'pending_approval' (never 'approved')
- No URLs/links in body or followup_day4
- No dollar amounts, unbacked claims ('64+ brands', '200+', 'Guangdong', '9k'), 'free', 'guarantee', '!!!'
- Plattsburgh footer + opt-out present in both body and followup_day4
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

from common import DRAFT_COLS, read_csv_rows, write_csv_rows

LINK_RE = re.compile(r"(https?://|www\.|[a-z0-9\-]+\.(com|co\.uk|com\.au|org|io|net)/)", re.I)
BANNED_RE = re.compile(
    r"(\$\d|\bfree\b|\bguarantee|\bguaranteed\b|!!!|64\+\s*brands|200\+\s*(pieces|content)|guangdong|\$?9k)",
    re.I,
)
FOOTER_LINE = "28 Trade Rd, Plattsburgh, NY 12901, USA"
OPTOUT_EXACT = 'Not relevant? Just reply "stop" and I won\'t email you again.'


def validate_text(text: str, kind: str) -> list[str]:
    errs = []
    if not text.strip():
        return [f"{kind}_empty"]
    if LINK_RE.search(text):
        errs.append(f"{kind}_contains_link")
    m = BANNED_RE.search(text)
    if m:
        errs.append(f"{kind}_banned_phrase:{m.group(0)}")
    if FOOTER_LINE not in text:
        errs.append(f"{kind}_missing_plattsburgh_footer")
    if OPTOUT_EXACT not in text:
        errs.append(f"{kind}_missing_exact_optout")
    body_only = text.split("Salehin Ahmed")[0].strip()
    wc = len(body_only.split())
    if kind == "body" and (wc < 45 or wc > 125):
        errs.append(f"body_word_count_{wc}_out_of_range_45_125")
    if kind == "followup_day4" and (wc < 25 or wc > 85):
        errs.append(f"followup_word_count_{wc}_out_of_range_25_85")
    return errs


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv", type=Path, required=True)
    args = ap.parse_args()

    rows = read_csv_rows(args.csv)
    clean_rows = []
    held_rows = []
    for r in rows:
        row = dict(r)
        # Never allow status=approved to be written by automation
        if (row.get("status") or "").strip().lower() == "approved":
            row["status"] = "pending_approval"

        errs = []
        subj = (row.get("subject") or "").strip()
        swc = len(subj.split())
        if swc < 1 or swc > 6 or subj != subj.lower():
            errs.append(f"subject_format:{subj}")
        errs.extend(validate_text(row.get("body", ""), "body"))
        errs.extend(validate_text(row.get("followup_day4", ""), "followup_day4"))

        if errs:
            row["status"] = f"hold_draft_qa:{','.join(errs)}"
            held_rows.append({"row_id": row.get("row_id"), "company": row.get("company"), "errors": errs})
        else:
            row["status"] = "pending_approval"
        clean_rows.append(row)

    write_csv_rows(args.csv, DRAFT_COLS, clean_rows)
    print(json.dumps({
        "total": len(clean_rows),
        "pending_approval": sum(1 for r in clean_rows if r.get("status") == "pending_approval"),
        "held": len(held_rows),
        "held_details": held_rows,
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
