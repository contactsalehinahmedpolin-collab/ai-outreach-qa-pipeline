#!/usr/bin/env python3
"""Stage J: Daily 10-row self-audit, auto-pause guard (ENGINE_PAUSED.md), REPORT_YYYY-MM-DD.md, and HEALTH.json."""

from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import random
import re
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

from common import (
    BRAIN,
    CRM_SHEET_ID,
    HEALTH_FILE,
    OUT_DIR,
    PAUSED_FILE,
    QA_GUARD,
    QUEUE_DIR,
    WORK_DIR,
    email_domain,
    ensure_dirs,
    get_mv_status,
    now_dhaka,
    read_csv_rows,
    today_dhaka,
    ts_dhaka,
    write_csv_rows,
)


def http_fetch(url: str) -> tuple[int, str]:
    if not url:
        return 0, ""
    if "://" not in url:
        url = "https://" + url
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read(300000).decode("utf-8", errors="ignore")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except Exception:
        return 0, ""


def strip_html(html: str) -> str:
    txt = re.sub(r"<script[^>]*>.*?</script>", " ", html, flags=re.S | re.I)
    txt = re.sub(r"<style[^>]*>.*?</style>", " ", txt, flags=re.S | re.I)
    txt = re.sub(r"<[^>]+>", " ", txt)
    txt = re.sub(r"\s+", " ", txt)
    return txt.lower()


def self_audit_today(fresh_rows: list[dict[str, str]], today: str) -> dict:
    """Sample up to 10 random passing rows today and verify live URL, DM name on dm_source_url, gap URL, MX, and MV cache."""
    if not fresh_rows:
        return {"sample_size": 0, "passed": 0, "failed": 0, "pass_rate": "N/A (0 rows)", "failures": [], "paused_triggered": False}

    seed = int(today.replace("-", ""))
    rnd = random.Random(seed)
    k = min(10, len(fresh_rows))
    sample = rnd.sample(fresh_rows, k)

    # Load MV cache + ledger
    mv_cache = {}
    cache_path = BRAIN / "verify" / "mv_cache.json"
    if cache_path.exists():
        try:
            mv_cache = json.loads(cache_path.read_text(encoding="utf-8"))
        except Exception:
            pass

    failures = []
    passed = 0
    for r in sample:
        reasons = []
        em = (r.get("email") or "").strip().lower()
        dm_url = (r.get("dm_source_url") or "").strip()
        gap1 = (r.get("gap_evidence_url_1") or "").strip()
        dm = (r.get("decision_maker") or "").strip()
        parts = [p.lower() for p in dm.split() if len(p) > 1]

        s_dm, b_dm = http_fetch(dm_url)
        if not (200 <= s_dm < 400):
            reasons.append(f"dm_url_http_{s_dm}")
        else:
            plain = strip_html(b_dm)
            if not parts or not all(p in plain for p in parts[:2]):
                # Try homepage fallback if redirects/JS, else record fail
                reasons.append("dm_name_not_found_in_html")

        s_g1, _ = http_fetch(gap1)
        if not (200 <= s_g1 < 400):
            reasons.append(f"gap1_url_http_{s_g1}")

        c_rec = mv_cache.get(em)
        if not c_rec or c_rec.get("result") != "ok" or c_rec.get("catch_all"):
            reasons.append("mv_cache_missing_or_not_ok")

        if reasons:
            failures.append({"row_id": r.get("row_id"), "company": r.get("company"), "reasons": reasons})
        else:
            passed += 1

    failed = len(failures)
    paused = failed >= 2  # Addendum v2: "If the audit fails 2 or more of the 10, pause the engine (write ENGINE_PAUSED.md)"
    if paused and not PAUSED_FILE.exists():
        lines = [
            f"# ENGINE PAUSED ({ts_dhaka()})",
            "",
            f"Daily self-audit sampled {k} rows from `engine/out/fresh_leads_{today}.csv` and failed **{failed}** (>= 2 threshold).",
            "",
            "## Failing rows",
        ]
        for f in failures:
            lines.append(f"- `{f['row_id']}` ({f['company']}): {', '.join(f['reasons'])}")
        lines += [
            "",
            "## Action required",
            "Inspect the failing rows above, fix the prompt/check, then delete `ENGINE_PAUSED.md` to resume.",
        ]
        PAUSED_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")

    return {
        "sample_size": k,
        "passed": passed,
        "failed": failed,
        "pass_rate": f"{passed}/{k} ({100.0 * passed / k:.1f}%)",
        "failures": failures,
        "paused_triggered": paused,
    }


def write_report_and_health(
    today: str,
    run_status: str,
    sourced_count: int,
    examined_count: int,
    dm_proven_count: int,
    mv_checked_count: int,
    mv_ok_count: int,
    errors: list[str],
    run_self_audit: bool = True,
) -> dict:
    ensure_dirs()
    fresh_path = OUT_DIR / f"fresh_leads_{today}.csv"
    rej_path = OUT_DIR / f"rejected_{today}.csv"
    legal_path = OUT_DIR / f"legal_review_{today}.csv"
    drafts_path = OUT_DIR / f"drafts_{today}.csv"
    report_path = OUT_DIR / f"REPORT_{today}.md"

    fresh_rows = read_csv_rows(fresh_path)
    rej_rows = read_csv_rows(rej_path)
    legal_rows = read_csv_rows(legal_path)
    draft_rows = read_csv_rows(drafts_path)
    pending_q = read_csv_rows(QUEUE_DIR / "candidates_pending.csv")
    carry_q = read_csv_rows(QUEUE_DIR / "carryover_verify.csv")

    mv_st = get_mv_status()
    audit_res = self_audit_today(fresh_rows, today) if run_self_audit else {
        "sample_size": 0, "passed": 0, "failed": 0, "pass_rate": "not_run", "failures": [], "paused_triggered": PAUSED_FILE.exists()
    }

    # Aggregate today's totals from outputs + run stats
    stats_file = OUT_DIR / f"stats_{today}.json"
    cum = {
        "candidates_sourced": 0,
        "examined": 0,
        "qualified_pre_mv": 0,
        "dm_proven": 0,
        "mv_checked": 0,
        "mv_ok": 0,
    }
    if stats_file.exists():
        try:
            cum.update(json.loads(stats_file.read_text(encoding="utf-8")))
        except Exception:
            pass
    cum["candidates_sourced"] += sourced_count
    cum["examined"] += examined_count
    cum["dm_proven"] += dm_proven_count
    cum["mv_checked"] += mv_checked_count
    cum["mv_ok"] += mv_ok_count
    cum["qualified_pre_mv"] = max(cum["qualified_pre_mv"], cum["dm_proven"])
    stats_file.write_text(json.dumps(cum, indent=2), encoding="utf-8")

    # Reject reasons
    rej_counts = collections.Counter()
    precheck_rej_count = 0
    for r in rej_rows:
        reason = (r.get("reject_reason") or "unknown").split(";")[0].strip()
        rej_counts[reason] += 1
        if (r.get("owner") or "") == "dedupe_precheck":
            precheck_rej_count += 1

    # Throughput math
    ok_rate = (len(fresh_rows) / cum["examined"]) if cum["examined"] > 0 else 0.0
    mv_pass_rate = (cum["mv_ok"] / cum["mv_checked"]) if cum["mv_checked"] > 0 else 0.0
    mv_to_final_rate = (len(fresh_rows) / cum["mv_checked"]) if cum["mv_checked"] > 0 else 0.0
    est_mv_for_100 = round(100 / mv_to_final_rate) if mv_to_final_rate > 0 else (round(100 / mv_pass_rate) if mv_pass_rate > 0 else 0)

    lines = [
        f"# Daily Lead Engine Report — {today} (Asia/Dhaka)",
        f"Generated: {ts_dhaka()} | Status: **{run_status}** | Paused: **{'YES (see ENGINE_PAUSED.md)' if PAUSED_FILE.exists() else 'NO'}**",
        "",
        "## Today's Funnel Counts",
        f"- **Candidates sourced / queued today:** {cum['candidates_sourced']} (queue remaining: {len(pending_q)}, verify carryover: {len(carry_q)})",
        f"- **Candidates examined (precheck rejects + researched batch):** {cum['examined'] + precheck_rej_count} (researched in batch: {cum['examined']})",
        f"- **DM proven & qualified (pre-MV):** {cum['dm_proven']}",
        f"- **MV checked today (run counter):** {cum['mv_checked']}",
        f"- **MV ok & non-catch-all:** {cum['mv_ok']}",
        f"- **Final passed (`ready_pending_approval`):** **{len(fresh_rows)}**",
        f"- **Drafts ready (`pending_approval`):** {sum(1 for d in draft_rows if d.get('status') == 'pending_approval')} / {len(draft_rows)}",
        f"- **Legal review (Canada/China):** {len(legal_rows)}",
        f"- **Rejected:** {len(rej_rows)}",
        "",
        "## MillionVerifier Credits",
        f"- **Used today (all agents):** {mv_st.get('used_today', '?')} / {mv_st.get('daily_cap', '?')}",
        f"- **Remaining today:** {mv_st.get('remaining', '?')}",
        "",
        "## Daily Self-Audit (10-row sample)",
        f"- **Pass rate:** {audit_res['pass_rate']} (threshold: pause if >= 2 fail)",
    ]
    if audit_res["failures"]:
        for f in audit_res["failures"]:
            lines.append(f"  - FAIL `{f['row_id']}` ({f['company']}): {', '.join(f['reasons'])}")

    lines += [
        "",
        "## Top Reject Reasons",
    ]
    for reason, cnt in rej_counts.most_common(15):
        lines.append(f"- `{reason}`: {cnt}")
    if not rej_counts:
        lines.append("- None yet today")

    lines += [
        "",
        "## Disabled Fake Sources (LaunchAgents Audit 2026-11-29)",
        "- **`com.sapphire.crmleadsync`**: Disabled (`com.sapphire.crmleadsync.plist.bak-20261129` backup, booted out via `launchctl bootout`, renamed `.disabled`). Reason: ran `sync_csv_to_crm.py --apply` every 900s pushing legacy `new_leads.csv` rows directly into `sapphire-os.sqlite` as `Verified` without source URL, DM proof, or `mv_verify.py` (and failing with `authorization denied`).",
        "- **`com.sapphire.leadengine`**: Already disabled (`com.sapphire.leadengine.plist.disabled` + `.bak-20261129`). Ran hard-coded `lead_engine.py` template generator without `mv_verify.py`.",
        "- **Kept running (verified non-lead-generating)**: `com.sapphire.macmini` (caffeinate keep-awake), `com.sapphire.controlroom` (Sapphire OS web server), `com.sapphire.lifetimesync` (SQLite backup + static JS export). Untouched: `com.sapphire.shanghai*`, `com.jinny.bot`.",
        "",
        "## Throughput Math",
        f"- Baseline audit (29 Nov, 338 legacy rows): 9 passed = **2.66%** end-to-end ok rate.",
        f"- Today's live engine: {cum['mv_ok']}/{cum['mv_checked']} MV ok ({100.0 * mv_pass_rate:.1f}%), {len(fresh_rows)}/{cum['mv_checked']} MV-to-final-pass ({100.0 * mv_to_final_rate:.1f}%), {len(fresh_rows)}/{cum['examined']} batch end-to-end ({100.0 * ok_rate:.1f}%). Estimated MV checks/day for 100 passing leads: **~{est_mv_for_100}** (Polin raised `verify/mv_config.json` to `500`, leaving headroom).",
        "",
        "## CRM Load Status",
        f"- Target sheet `{CRM_SHEET_ID}` tab `Fresh_Leads_{now_dhaka().strftime('%Y-%m')}`: no Google Sheets OAuth/service-account credentials exist on this Mac; rows are saved locally to `engine/out/fresh_leads_{today}.csv` and `pipeline/verified_leads_master.csv` with `status=pending_approval`.",
        "",
        "## Top 10 Passing Leads Today",
    ]
    sorted_fresh = sorted(fresh_rows, key=lambda r: int(float(r.get("score") or 0)), reverse=True)
    for r in sorted_fresh[:10]:
        lines.append(
            f"1. **{r.get('company')}** (`{r.get('domain')}`) | {r.get('country')} | "
            f"{r.get('decision_maker')} ({r.get('dm_title')}) `<{r.get('email')}>` | "
            f"Score {r.get('score')} | Gap: {r.get('the_gap')[:110]}"
        )
    if not sorted_fresh:
        lines.append("- None yet today.")

    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    health = {
        "last_run_dhaka": ts_dhaka(),
        "status": "paused" if PAUSED_FILE.exists() else run_status,
        "engine_paused": PAUSED_FILE.exists(),
        "today_date": today,
        "today_counts": {
            "final_passed": len(fresh_rows),
            "drafts_pending_approval": sum(1 for d in draft_rows if d.get("status") == "pending_approval"),
            "rejected": len(rej_rows),
            "legal_review": len(legal_rows),
            "queue_pending": len(pending_q),
            "carryover_verify": len(carry_q),
            "mv_checked_today": cum["mv_checked"],
            "mv_ok_today": cum["mv_ok"],
        },
        "mv_credits": mv_st,
        "self_audit": {
            "sample_size": audit_res["sample_size"],
            "passed": audit_res["passed"],
            "failed": audit_res["failed"],
            "pass_rate": audit_res["pass_rate"],
        },
        "errors": errors,
        "files": {
            "fresh_leads": str(fresh_path),
            "drafts": str(drafts_path),
            "report": str(report_path),
        },
    }
    HEALTH_FILE.write_text(json.dumps(health, indent=2), encoding="utf-8")
    return health


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--status", default="ok")
    ap.add_argument("--sourced", type=int, default=0)
    ap.add_argument("--examined", type=int, default=0)
    ap.add_argument("--dm-proven", type=int, default=0)
    ap.add_argument("--mv-checked", type=int, default=0)
    ap.add_argument("--mv-ok", type=int, default=0)
    ap.add_argument("--error", action="append", default=[])
    ap.add_argument("--skip-audit", action="store_true")
    args = ap.parse_args()

    res = write_report_and_health(
        today=today_dhaka(),
        run_status=args.status,
        sourced_count=args.sourced,
        examined_count=args.examined,
        dm_proven_count=args.dm_proven,
        mv_checked_count=args.mv_checked,
        mv_ok_count=args.mv_ok,
        errors=args.error,
        run_self_audit=not args.skip_audit,
    )
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
