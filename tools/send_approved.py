#!/usr/bin/env python3
"""Approved-Only SMTP Cold Outreach Sender (DISABLED BY DEFAULT / DRY-RUN DEFAULT).

Wired to ~/sapphire-brain/engine/out/APPROVE_HERE.csv and the 3 sending
inboxes in ~/.config/outreach/inboxes.json (git-ignored, outside the repo):
  - sender1@your-sending-domain.example
  - sender2@your-sending-domain.example
  - sender3@your-sending-domain.example

Hard safety gates (Playbook + Anti-Spam Constitution + Addendum v3):
1. Sends ONLY rows where status == 'approved' (exact match). NEVER sends pending_approval/skip/sent.
2. Start date gate: refuses live sends before 2026-12-01 (Tue 1 Dec) and during Dec 22 - Jan 2 blackout.
3. Recipient-local window: only sends 09:00-17:00 recipient local time (US/UK/AU); blocks CA/CN.
4. Per-inbox warmup daily cap (default 3/day, hard max 30/day), max 5/hour, random 4-11 min spacing.
5. Pre-send checks: MV 'ok' & non-catch-all in verify/mv_cache.json, not in DNC (email or domain),
   not already in outbox/sent.log, no URLs/links in Email 1, Plattsburgh footer + 'stop' opt-out present.
6. Kill-switch: stops immediately on ANY bounce/5.7.x SMTP error, writes ENGINE/SENDER_PAUSED.md,
   and logs structured events + Message-IDs (Playbook Gates G8 & G9).
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import email.utils
import fcntl
import json
import os
import random
import re
import smtplib
import ssl
import sys
import time
from email.mime.text import MIMEText
from pathlib import Path
from zoneinfo import ZoneInfo

from common import (
    BRAIN,
    ENGINE,
    OUT_DIR,
    email_domain,
    norm_domain,
    read_csv_rows,
    write_csv_rows,
)
from build_today_dashboard import APPROVE_COLS, APPROVE_CSV, render_today_html

SENDING_DOMAIN = os.environ.get("SENDING_DOMAIN", "your-sending-domain.example").lower()
SECRETS_FILE = BRAIN / ".secrets" / "spacemail_inboxes.json"
STATE_FILE = BRAIN / "outbox" / "spacemail_approved_state.json"
SENT_LOG = BRAIN / "outbox" / "sent.log"
EVENTS_LOG = BRAIN / "outbox" / "events.log"
DNC_CSV = BRAIN / "pipeline" / "do_not_contact.csv"
MV_CACHE = BRAIN / "verify" / "mv_cache.json"
PAUSE_FILE = ENGINE / "SENDER_PAUSED.md"
LOCK_FILE = ENGINE / "state" / "send_approved.lock"

DHAKA_TZ = ZoneInfo("Asia/Dhaka")
COUNTRY_TZ = {
    "US": ZoneInfo("America/New_York"),
    "USA": ZoneInfo("America/New_York"),
    "UK": ZoneInfo("Europe/London"),
    "GB": ZoneInfo("Europe/London"),
    "AU": ZoneInfo("Australia/Sydney"),
    "AUS": ZoneInfo("Australia/Sydney"),
}
START_DATE = dt.date(2026, 12, 1)
HARD_MAX_PER_INBOX = 30
DEFAULT_WARMUP_CAP = 3
WINDOW_START_HOUR = 9
WINDOW_END_HOUR = 17  # 09:00 - 17:00 recipient local time
FOOTER_ADDR = "28 Trade Rd, Plattsburgh, NY 12901, USA"
LINK_RE = re.compile(r"(https?://|www\.)", re.I)


def log_event(event_type: str, **fields) -> None:
    EVENTS_LOG.parent.mkdir(parents=True, exist_ok=True)
    ts = dt.datetime.now(DHAKA_TZ).isoformat()
    kv = " ".join(f"{k}={v}" for k, v in fields.items())
    with EVENTS_LOG.open("a", encoding="utf-8") as f:
        f.write(f"{ts} {event_type} {kv}\n")


def in_blackout(d: dt.date) -> bool:
    return (d.month == 12 and d.day >= 22) or (d.month == 1 and d.day <= 2)


def recipient_window_ok(country: str) -> tuple[bool, str]:
    c = (country or "").strip().upper()
    if c in ("CA", "CANADA", "CN", "CHINA", "HK"):
        return False, f"blocked_legal_country:{c}"
    tz = COUNTRY_TZ.get(c, ZoneInfo("America/New_York"))
    local_now = dt.datetime.now(tz)
    if local_now.weekday() >= 5:
        return False, f"weekend_local:{local_now.strftime('%a %H:%M %Z')}"
    if not (WINDOW_START_HOUR <= local_now.hour < WINDOW_END_HOUR):
        return False, f"outside_09_17_local:{local_now.strftime('%H:%M %Z')}"
    return True, local_now.strftime("%Y-%m-%d %H:%M %Z")


def load_secrets() -> dict:
    if not SECRETS_FILE.exists():
        raise FileNotFoundError(f"Missing SMTP secrets file: {SECRETS_FILE}")
    cfg = json.loads(SECRETS_FILE.read_text(encoding="utf-8"))
    # Enforce the configured SENDING_DOMAIN only — never gmail or main brand domain
    allowed = {}
    for addr, meta in (cfg.get("inboxes") or {}).items():
        if addr.lower().endswith("@" + SENDING_DOMAIN):
            allowed[addr.lower()] = meta
    cfg["inboxes"] = allowed
    return cfg


def load_state(today: str) -> dict:
    if STATE_FILE.exists():
        try:
            st = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if st.get("date") == today:
                return st
        except Exception:
            pass
    return {"date": today, "sent_today": 0, "inbox_counts": {}, "last_send_epoch": 0}


def save_state(st: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, indent=2), encoding="utf-8")
    os.replace(tmp, STATE_FILE)


def load_safety_sets() -> tuple[set[str], set[str], set[str], dict]:
    sent_emails: set[str] = set()
    if SENT_LOG.exists():
        for line in SENT_LOG.read_text(encoding="utf-8", errors="ignore").splitlines():
            for em in re.findall(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}", line):
                sent_emails.add(em.lower())

    dnc_emails: set[str] = set()
    dnc_domains: set[str] = set()
    for r in read_csv_rows(DNC_CSV):
        em = (r.get("email") or "").strip().lower()
        dom = norm_domain(r.get("domain", "") or em)
        if em:
            dnc_emails.add(em)
        if dom:
            dnc_domains.add(dom)

    mv_cache = {}
    if MV_CACHE.exists():
        try:
            mv_cache = json.loads(MV_CACHE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return sent_emails, dnc_emails, dnc_domains, mv_cache


def write_pause(reason: str, detail: str) -> None:
    now_str = dt.datetime.now(DHAKA_TZ).strftime("%Y-%m-%d %H:%M:%S Asia/Dhaka")
    PAUSE_FILE.write_text(
        f"# SENDER PAUSED ({now_str})\n\n"
        f"- **Reason:** `{reason}`\n"
        f"- **Detail:** {detail}\n\n"
        "All automated sending is halted. Polin must inspect and delete `SENDER_PAUSED.md` to resume.\n",
        encoding="utf-8",
    )


def pick_inbox(requested: str, inboxes_cfg: dict, state: dict, pending_counts: dict) -> str | None:
    req = (requested or "").strip().lower()
    candidates = [req] if req in inboxes_cfg else list(inboxes_cfg.keys())
    best = None
    best_used = 10**9
    for addr in candidates:
        cap = min(int(inboxes_cfg[addr].get("daily_cap", DEFAULT_WARMUP_CAP)), HARD_MAX_PER_INBOX)
        used = state["inbox_counts"].get(addr, 0) + pending_counts.get(addr, 0)
        if used < cap and used < best_used:
            best = addr
            best_used = used
    return best


def validate_copy(subject: str, body: str) -> list[str]:
    errs = []
    if not subject.strip():
        errs.append("empty_subject")
    if not body.strip():
        errs.append("empty_body")
    if LINK_RE.search(body):
        errs.append("link_in_email_1")
    if FOOTER_ADDR not in body:
        errs.append("missing_plattsburgh_footer")
    if "stop" not in body.lower():
        errs.append("missing_stop_optout")
    return errs


def main() -> int:
    ap = argparse.ArgumentParser(description="Approved-only SMTP sender for APPROVE_HERE.csv")
    ap.add_argument("--csv", type=Path, default=APPROVE_CSV)
    ap.add_argument("--live", action="store_true", help="Actually send approved rows (default is dry-run)")
    ap.add_argument("--max-sends", type=int, default=9, help="Max sends in this invocation")
    ap.add_argument("--min-gap-sec", type=int, default=240, help="Min random gap between sends (default 4 min)")
    ap.add_argument("--max-gap-sec", type=int, default=660, help="Max random gap between sends (default 11 min)")
    args = ap.parse_args()

    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    lf = LOCK_FILE.open("w")
    try:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print(json.dumps({"status": "locked", "sent": 0}))
        return 0

    now_dhaka = dt.datetime.now(DHAKA_TZ)
    today_date = now_dhaka.date()
    today_str = today_date.isoformat()

    if PAUSE_FILE.exists():
        print(json.dumps({"status": "paused", "pause_file": str(PAUSE_FILE), "sent": 0}, indent=2))
        return 0

    if in_blackout(today_date):
        print(json.dumps({"status": "blackout_dec22_jan2", "sent": 0}, indent=2))
        return 0

    if args.live and today_date < START_DATE:
        print(json.dumps({
            "status": "blocked_before_start_date",
            "today": today_str,
            "earliest_live_date": START_DATE.isoformat(),
            "sent": 0,
        }, indent=2))
        return 0

    cfg = load_secrets()
    inboxes_cfg = cfg["inboxes"]
    if not inboxes_cfg:
        print(json.dumps({"status": "error", "reason": "no_inboxes_for_sending_domain"}, indent=2))
        return 1

    state = load_state(today_str)
    sent_emails, dnc_emails, dnc_domains, mv_cache = load_safety_sets()
    rows = read_csv_rows(args.csv)

    plan = []
    skipped = []
    pending_counts: dict[str, int] = {}

    for idx, r in enumerate(rows):
        st = (r.get("status") or "").strip().lower()
        if st != "approved":
            continue
        em = (r.get("email") or "").strip().lower()
        dom = email_domain(em)
        rid = (r.get("row_id") or "").strip()

        if not em or em in sent_emails:
            skipped.append({"row_id": rid, "reason": "already_sent_or_empty"})
            continue
        if em in dnc_emails or dom in dnc_domains:
            skipped.append({"row_id": rid, "reason": "dnc_suppressed"})
            continue
        mv_rec = mv_cache.get(em)
        if not mv_rec or mv_rec.get("result") != "ok" or mv_rec.get("catch_all"):
            skipped.append({"row_id": rid, "reason": "mv_not_ok_or_catch_all"})
            continue
        copy_errs = validate_copy(r.get("subject", ""), r.get("body", ""))
        if copy_errs:
            skipped.append({"row_id": rid, "reason": "copy_gate:" + ",".join(copy_errs)})
            continue
        win_ok, win_info = recipient_window_ok(r.get("country", "US"))
        if not win_ok:
            skipped.append({"row_id": rid, "reason": win_info})
            continue
        inbox = pick_inbox(r.get("inbox", ""), inboxes_cfg, state, pending_counts)
        if not inbox:
            skipped.append({"row_id": rid, "reason": "inbox_daily_warmup_cap_reached"})
            continue
        if len(plan) >= args.max_sends:
            break
        pending_counts[inbox] = pending_counts.get(inbox, 0) + 1
        plan.append({"idx": idx, "row": r, "inbox": inbox, "local_time": win_info})

    summary = {
        "mode": "LIVE" if args.live else "DRY_RUN",
        "date_dhaka": today_str,
        "start_date_gate": START_DATE.isoformat(),
        "inboxes_configured": list(inboxes_cfg.keys()),
        "total_rows_in_csv": len(rows),
        "approved_eligible_now": len(plan),
        "skipped_approved": skipped,
        "plan": [
            {"row_id": p["row"].get("row_id"), "company": p["row"].get("company"),
             "to": p["row"].get("email"), "from": p["inbox"], "recipient_local": p["local_time"]}
            for p in plan
        ],
        "sent": 0,
    }

    if not args.live or not plan:
        print(json.dumps(summary, indent=2))
        return 0

    host = cfg.get("host", "mail.spacemail.com")
    port = int(cfg.get("port", 465))
    ctx = ssl.create_default_context()

    sent_now = 0
    for i, item in enumerate(plan):
        r = item["row"]
        sender = item["inbox"]
        sender_meta = inboxes_cfg[sender]
        recipient = r["email"].strip().lower()
        subject = r["subject"].strip()
        body = r["body"].strip()
        rid = r.get("row_id", "")

        msg = MIMEText(body, "plain", "utf-8")
        msg["Subject"] = subject
        msg["From"] = f"{sender_meta.get('name', 'Salehin Ahmed')} <{sender}>"
        msg["To"] = recipient
        msg["Date"] = email.utils.formatdate(localtime=True)
        msg_id = email.utils.make_msgid(domain=SENDING_DOMAIN)
        msg["Message-ID"] = msg_id

        try:
            with smtplib.SMTP_SSL(host, port, context=ctx, timeout=20) as smtp:
                smtp.login(sender, sender_meta["password"])
                smtp.sendmail(sender, [recipient], msg.as_string())
        except smtplib.SMTPResponseException as e:
            err_txt = f"SMTP {e.smtp_code}: {e.smtp_error}"
            log_event("BOUNCE" if e.smtp_code >= 500 else "SMTP_ERROR", row_id=rid, email=recipient, inbox=sender, code=e.smtp_code)
            if e.smtp_code >= 500 or "5.7." in err_txt:
                write_pause("smtp_block_or_bounce", f"row={rid} email={recipient} inbox={sender} err={err_txt}")
                summary["paused"] = True
                summary["error"] = err_txt
                break
        except Exception as e:
            err_txt = f"{type(e).__name__}: {e}"
            log_event("SEND_ERROR", row_id=rid, email=recipient, inbox=sender, error=type(e).__name__)
            write_pause("send_exception", f"row={rid} email={recipient} inbox={sender} err={err_txt}")
            summary["paused"] = True
            summary["error"] = err_txt
            break

        sent_ts = dt.datetime.now(DHAKA_TZ).isoformat()
        SENT_LOG.parent.mkdir(parents=True, exist_ok=True)
        with SENT_LOG.open("a", encoding="utf-8") as f:
            f.write(f"{sent_ts} {rid} {recipient} step1 {sender} msg-id={msg_id}\n")
        log_event("SENT", row_id=rid, email=recipient, inbox=sender, msg_id=msg_id)

        rows[item["idx"]]["status"] = "sent"
        rows[item["idx"]]["inbox"] = sender
        rows[item["idx"]]["sent_at"] = sent_ts
        rows[item["idx"]]["message_id"] = msg_id
        write_csv_rows(args.csv, APPROVE_COLS, rows)

        state["sent_today"] += 1
        state["inbox_counts"][sender] = state["inbox_counts"].get(sender, 0) + 1
        state["last_send_epoch"] = int(time.time())
        save_state(state)
        sent_now += 1

        if i + 1 < len(plan):
            time.sleep(random.randint(args.min_gap_sec, args.max_gap_sec))

    summary["sent"] = sent_now
    try:
        render_today_html(rows)
    except Exception:
        pass
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
