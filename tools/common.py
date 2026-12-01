#!/usr/bin/env python3
"""Shared constants, schemas, and deduplication utilities for Sapphire Lead Engine."""

from __future__ import annotations

import csv
import datetime as dt
import json
import os
import re
import urllib.parse
from pathlib import Path

DHAKA = dt.timezone(dt.timedelta(hours=6))
HOME = Path.home()
BRAIN = Path(os.environ.get("SAPPHIRE_BRAIN_DIR", str(HOME / "sapphire-brain")))
ENGINE = BRAIN / "engine"
PROMPTS_DIR = ENGINE / "prompts"
QUEUE_DIR = ENGINE / "queue"
WORK_DIR = ENGINE / "work"
OUT_DIR = ENGINE / "out"
LOGS_DIR = ENGINE / "logs"
STATE_DIR = ENGINE / "state"

MV_VERIFY = BRAIN / "tools" / "mv_verify.py"
QA_GUARD = BRAIN / "tools" / "qa_guard.py"
MV_CONFIG = BRAIN / "verify" / "mv_config.json"
CATCHALL_FILE = BRAIN / "verify" / "catchall_domains.txt"
VERIFIED_MASTER = BRAIN / "pipeline" / "verified_leads_master.csv"
PROCESSED_DOMAINS = STATE_DIR / "processed_domains.csv"
PAUSED_FILE = ENGINE / "ENGINE_PAUSED.md"
HEALTH_FILE = OUT_DIR / "HEALTH.json"

CRM_SHEET_ID = os.environ.get("CRM_SHEET_ID", "")

# Base 25 columns matching ~/OpenBot/Shared/SAPPHIRE_SUPER_BRAIN/tasks/lead_cleanup_results_2026-11-29.csv
BASE_COLS = [
    "source",
    "row_id",
    "company",
    "domain",
    "url_loads_today",
    "country",
    "country_source_url",
    "decision_maker",
    "dm_title",
    "dm_source_url",
    "path",
    "email",
    "mv_result",
    "mv_catch_all",
    "mv_checked_at",
    "the_gap",
    "gap_evidence_url_1",
    "gap_evidence_url_2",
    "biggest_stressor_hypothesis",
    "regret_if_no",
    "hook",
    "score",
    "verdict",
    "reject_reason",
    "checked_at_dhaka",
]

# Extended columns for Addendum v2 hook/DM proof + qa_guard.py Gate G1-G6 compatibility
EXT_COLS = [
    "dm_proof_quote",
    "size_band",
    "size_signals",
    "hook_source_url",
    "status",
    "owner",
    "qa_checked_by",
    "auditor_verdict",
    "auditor_notes",
    "target_crm_tab",
    "lead_id",
    "brand",
    "website",
    "first",
    "last",
    "source_url",
    "fact",
    "fact_source_url",
    "first_line",
    "verification_result",
    "verified_at",
    "gap_evidence_urls",
    "checked_at",
]

ALL_COLS = BASE_COLS + EXT_COLS

QUEUE_COLS = [
    "candidate_id",
    "company",
    "domain",
    "url",
    "source_lane",
    "source_url",
    "hint_country",
    "hint_notes",
    "added_at_dhaka",
]

DRAFT_COLS = [
    "row_id",
    "company",
    "first_name",
    "email",
    "dm_proof_quote",
    "dm_proof_url",
    "gap_verified_url",
    "hook_source_url",
    "subject",
    "body",
    "followup_day4",
    "status",
]

FREE_MAIL_DOMAINS = {
    "gmail.com", "googlemail.com", "yahoo.com", "ymail.com", "hotmail.com",
    "outlook.com", "live.com", "msn.com", "aol.com", "icloud.com", "me.com",
    "mac.com", "fastmail.com", "fastmail.fm", "proton.me", "protonmail.com",
    "pm.me", "gmx.com", "gmx.net", "mail.com", "zoho.com", "yandex.com",
    "yahoo.co.uk", "hotmail.co.uk", "qq.com", "163.com", "126.com", "sina.com",
}

ROLE_LOCALS = {
    "info", "support", "hello", "help", "sales", "contact", "team", "admin",
    "office", "orders", "order", "care", "service", "customerservice",
    "customercare", "marketing", "press", "media", "wholesale", "noreply",
    "no-reply", "donotreply", "hi", "enquiries", "enquiry", "inquiries",
    "inquiry", "partners", "partnerships", "billing", "accounts", "accounting",
    "shop", "store", "webmaster", "postmaster", "abuse", "privacy", "legal",
    "jobs", "careers", "mail", "email", "hr", "general", "studio", "hey",
    "returns",
}

# Aggregator / platform / social domains that must never be treated as a brand domain
PLATFORM_DOMAINS = {
    "amazon.com", "amazon.co.uk", "amazon.com.au", "amazon.ca", "amzn.to",
    "shopify.com", "myshopify.com", "kickstarter.com", "indiegogo.com",
    "producthunt.com", "facebook.com", "instagram.com", "tiktok.com",
    "youtube.com", "youtu.be", "twitter.com", "x.com", "linkedin.com",
    "pinterest.com", "reddit.com", "wikipedia.org", "forbes.com",
    "businessinsider.com", "techcrunch.com", "crunchbase.com", "etsy.com",
    "ebay.com", "walmart.com", "target.com", "bestbuy.com", "apple.com",
    "google.com", "bing.com", "duckduckgo.com", "trustpilot.com",
    "yelp.com", "bbb.org", "sharktankblog.com", "allsharktankproducts.com",
    "dragonsden.ca", "bbc.co.uk", "gov.uk", "companieshouse.gov.uk",
}


def now_dhaka() -> dt.datetime:
    return dt.datetime.now(DHAKA)


def today_dhaka() -> str:
    return now_dhaka().strftime("%Y-%m-%d")


def ts_dhaka() -> str:
    return now_dhaka().strftime("%Y-%m-%d %H:%M +06")


def ensure_dirs() -> None:
    for d in (ENGINE, PROMPTS_DIR, QUEUE_DIR, QUEUE_DIR / "incoming", WORK_DIR, OUT_DIR, LOGS_DIR, STATE_DIR):
        d.mkdir(parents=True, exist_ok=True)


def norm_domain(val: str) -> str:
    v = (val or "").strip().lower()
    if not v:
        return ""
    if "@" in v and "://" not in v and "/" not in v:
        v = v.split("@", 1)[1]
    if "://" not in v:
        v = "http://" + v
    try:
        host = urllib.parse.urlparse(v).hostname or ""
    except Exception:
        return ""
    host = host.strip(".")
    if host.startswith("www."):
        host = host[4:]
    if not host or "." not in host:
        return ""
    return host


def email_domain(email: str) -> str:
    e = (email or "").strip().lower()
    if "@" not in e:
        return ""
    return e.split("@", 1)[1].strip()


def read_csv_rows(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with path.open("r", newline="", encoding="utf-8-sig", errors="replace") as f:
        return list(csv.DictReader(f))


def write_csv_rows(path: Path, fieldnames: list[str], rows: list[dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in fieldnames})
    os.replace(tmp, path)


def append_csv_rows(path: Path, fieldnames: list[str], rows: list[dict[str, str]]) -> None:
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    exists = path.exists() and path.stat().st_size > 0
    if not exists:
        write_csv_rows(path, fieldnames, rows)
        return
    with path.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        for r in rows:
            w.writerow({k: r.get(k, "") for k in fieldnames})


def load_catchall_domains() -> set[str]:
    if not CATCHALL_FILE.exists():
        return set()
    return {
        line.strip().lower()
        for line in CATCHALL_FILE.read_text(encoding="utf-8", errors="ignore").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }


def load_dedupe_sets() -> tuple[set[str], set[str], dict[str, str]]:
    """Return (blocked_domains, blocked_emails, domain_reasons) across all required sources."""
    domains: set[str] = set()
    emails: set[str] = set()
    reasons: dict[str, str] = {}

    def add_dom(d: str, src: str) -> None:
        nd = norm_domain(d)
        if not nd or nd in FREE_MAIL_DOMAINS or nd in PLATFORM_DOMAINS:
            return
        domains.add(nd)
        reasons.setdefault(nd, src)

    def add_email(e: str, src: str) -> None:
        em = (e or "").strip().lower()
        if not em or "@" not in em:
            return
        emails.add(em)
        add_dom(email_domain(em), src)

    # 1. Master CRM sheet snapshot (all tabs exported from 142R2T-...)
    crm_dir = BRAIN / "research" / "cleanup-2026-11-29" / "crm-2026-11-29"
    if crm_dir.exists():
        for csv_path in sorted(crm_dir.glob("*.csv")):
            src = f"crm_sheet:{csv_path.name}"
            for r in read_csv_rows(csv_path):
                for col in ("domain", "website", "url", "source_url"):
                    if r.get(col):
                        add_dom(r[col], src)
                for col in ("email", "business_email"):
                    if r.get(col):
                        add_email(r[col], src)

    # 2. pipeline/new_leads.csv
    for r in read_csv_rows(BRAIN / "pipeline" / "new_leads.csv"):
        add_dom(r.get("website", ""), "new_leads.csv")
        add_email(r.get("email", ""), "new_leads.csv")

    # 3. All sent / contacted logs
    sent_logs = [
        BRAIN / "outbox" / "sent.log",
        HOME / "OpenBot" / "Shared" / "SAPPHIRE_SUPER_BRAIN" / "outbox" / "sent.log",
    ]
    for log_path in sent_logs:
        if log_path.exists():
            txt = log_path.read_text(encoding="utf-8", errors="ignore")
            for em in re.findall(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}", txt):
                add_email(em, f"sent_log:{log_path.name}")

    # 4. Suppression / Do Not Contact lists
    dnc_files = [
        BRAIN / "pipeline" / "do_not_contact.csv",
        BRAIN / "research" / "cleanup-2026-11-29" / "box_suppression.csv",
        HOME / "jinny-sl" / "sender-patch" / "sender-patch" / "suppression.csv",
    ]
    for p in dnc_files:
        for r in read_csv_rows(p):
            if r.get("email"):
                add_email(r["email"], f"dnc:{p.name}")
            if r.get("domain"):
                add_dom(r["domain"], f"dnc:{p.name}")

    # 5. lead_cleanup_results_2026-11-29.csv (ALL rows including rejects and legal_review)
    cleanup_csv = HOME / "OpenBot" / "Shared" / "SAPPHIRE_SUPER_BRAIN" / "tasks" / "lead_cleanup_results_2026-11-29.csv"
    for r in read_csv_rows(cleanup_csv):
        add_dom(r.get("domain", ""), f"cleanup_results:{r.get('verdict', 'seen')}")
        add_email(r.get("email", ""), f"cleanup_results:{r.get('verdict', 'seen')}")

    # 6. verified_leads_master.csv
    for r in read_csv_rows(VERIFIED_MASTER):
        add_dom(r.get("domain", "") or r.get("website", ""), "verified_leads_master.csv")
        add_email(r.get("email", ""), "verified_leads_master.csv")

    # 7. Engine outputs & persistent processed_domains (never re-add rejected or seen domains)
    if OUT_DIR.exists():
        for p in sorted(OUT_DIR.glob("fresh_leads_*.csv")) + sorted(OUT_DIR.glob("rejected_*.csv")) + sorted(OUT_DIR.glob("legal_review_*.csv")):
            for r in read_csv_rows(p):
                add_dom(r.get("domain", "") or r.get("website", ""), f"engine_out:{p.name}")
                add_email(r.get("email", ""), f"engine_out:{p.name}")

    for r in read_csv_rows(PROCESSED_DOMAINS):
        add_dom(r.get("domain", ""), f"processed:{r.get('verdict', 'seen')}")
        if r.get("email"):
            add_email(r["email"], f"processed:{r.get('verdict', 'seen')}")

    # 8. Pending queue itself (avoid duplicating across incoming batches)
    for r in read_csv_rows(QUEUE_DIR / "candidates_pending.csv"):
        add_dom(r.get("domain", "") or r.get("url", ""), "already_in_queue")

    return domains, emails, reasons


def populate_qa_columns(row: dict[str, str], owner: str = "antigravity-worker") -> dict[str, str]:
    """Ensure a row has all BASE_COLS and EXT_COLS filled consistently for qa_guard.py."""
    r = dict(row)
    dom = norm_domain(r.get("domain", "") or r.get("website", "") or r.get("source_url", ""))
    r["domain"] = dom
    url = (r.get("website") or r.get("source_url") or (f"https://{dom}/" if dom else "")).strip()
    dm = (r.get("decision_maker") or "").strip()
    parts = dm.split()
    first = r.get("first") or (parts[0] if parts else "")
    last = r.get("last") or (" ".join(parts[1:]) if len(parts) > 1 else "")
    r["lead_id"] = r.get("lead_id") or r.get("row_id") or ""
    r["row_id"] = r.get("row_id") or r["lead_id"]
    r["brand"] = r.get("brand") or r.get("company") or ""
    r["company"] = r.get("company") or r["brand"]
    r["website"] = url
    r["source_url"] = url
    r["first"] = first
    r["last"] = last
    hook = (r.get("hook") or r.get("fact") or r.get("first_line") or "").strip()
    hook_url = (r.get("hook_source_url") or r.get("fact_source_url") or r.get("dm_source_url") or r.get("gap_evidence_url_1") or "").strip()
    r["hook"] = hook
    r["fact"] = hook
    r["first_line"] = hook
    r["hook_source_url"] = hook_url
    r["fact_source_url"] = hook_url
    g1 = (r.get("gap_evidence_url_1") or "").strip()
    g2 = (r.get("gap_evidence_url_2") or "").strip()
    r["gap_evidence_urls"] = " ; ".join(u for u in (g1, g2) if u)
    r["checked_at_dhaka"] = r.get("checked_at_dhaka") or ts_dhaka()
    r["checked_at"] = r.get("checked_at") or r["checked_at_dhaka"]
    r["owner"] = r.get("owner") or owner
    r["verification_result"] = r.get("verification_result") or r.get("mv_result") or ""
    r["verified_at"] = r.get("verified_at") or r.get("mv_checked_at") or ""
    if not r.get("target_crm_tab"):
        r["target_crm_tab"] = f"Fresh_Leads_{now_dhaka().strftime('%Y-%m')}"
    return r


def get_mv_status() -> dict:
    import subprocess
    res = subprocess.run(
        ["python3", str(MV_VERIFY), "--status"],
        capture_output=True, text=True, timeout=30
    )
    try:
        return json.loads(res.stdout)
    except Exception:
        return {"date_dhaka": today_dhaka(), "daily_cap": 500, "used_today": 0, "remaining": 500, "error": res.stderr.strip()}
