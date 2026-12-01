#!/usr/bin/env python3
"""Build APPROVE_HERE.csv and TODAY.html (+ ~/Desktop/Sapphire_Today.html symlink).

Aggregates all drafts across engine/out/drafts_*.csv and the 9 verified cleanup drafts
into ~/sapphire-brain/engine/out/APPROVE_HERE.csv without EVER overwriting Polin's
status decisions (approved / skip / sent / replied) and NEVER setting status=approved.
"""

from __future__ import annotations

import csv
import html
import json
import os
import re
from pathlib import Path

from common import (
    BRAIN,
    CRM_SHEET_ID,
    ENGINE,
    HEALTH_FILE,
    HOME,
    OUT_DIR,
    PAUSED_FILE,
    ensure_dirs,
    get_mv_status,
    norm_domain,
    read_csv_rows,
    today_dhaka,
    ts_dhaka,
    write_csv_rows,
)

APPROVE_CSV = OUT_DIR / "APPROVE_HERE.csv"
TODAY_HTML = OUT_DIR / "TODAY.html"
DESKTOP_SYMLINK = HOME / "Desktop" / "Sapphire_Today.html"
SENDER_PAUSED_FILE = ENGINE / "SENDER_PAUSED.md"
CRM_AUTH_FILE = ENGINE / "CRM_AUTH_NEEDED.md"
FIRST_9_DRAFTS = HOME / "OpenBot" / "Shared" / "SAPPHIRE_SUPER_BRAIN" / "tasks" / "first_emails_9_2026-11-29.csv"
CLEANUP_RESULTS = HOME / "OpenBot" / "Shared" / "SAPPHIRE_SUPER_BRAIN" / "tasks" / "lead_cleanup_results_2026-11-29.csv"
SENT_LOG = BRAIN / "outbox" / "sent.log"
EVENTS_LOG = BRAIN / "outbox" / "events.log"
REPLIES_MD = HOME / "Documents" / "Obsidian Vault" / "06 Context" / "systems" / "replies.md"
DNC_CSV = BRAIN / "pipeline" / "do_not_contact.csv"

APPROVE_COLS = [
    "row_id",
    "batch_date",
    "source_file",
    "company",
    "domain",
    "decision_maker",
    "first_name",
    "email",
    "country",
    "score",
    "dm_proof_quote",
    "dm_proof_url",
    "gap_verified_url",
    "hook_source_url",
    "subject",
    "body",
    "followup_day4",
    "status",
    "inbox",
    "sent_at",
    "message_id",
    "reply_status",
]

PRESERVED_STATUSES = {"approved", "skip", "sent", "replied", "bounced", "stopped"}


def load_lead_metadata() -> dict[str, dict[str, str]]:
    """Index lead metadata (domain, decision_maker, country, score) by row_id and email."""
    meta: dict[str, dict[str, str]] = {}
    sources = [CLEANUP_RESULTS] + sorted(OUT_DIR.glob("fresh_leads_*.csv"))
    for p in sources:
        if not p.exists():
            continue
        for r in read_csv_rows(p):
            info = {
                "domain": norm_domain(r.get("domain", "") or r.get("website", "")),
                "decision_maker": (r.get("decision_maker") or "").strip(),
                "country": (r.get("country") or "").strip().upper(),
                "score": str(r.get("score") or "").strip(),
                "hook_source_url": (r.get("hook_source_url") or r.get("fact_source_url") or "").strip(),
            }
            rid = (r.get("row_id") or r.get("lead_id") or "").strip()
            em = (r.get("email") or "").strip().lower()
            if rid:
                meta[f"id:{rid}"] = info
            if em:
                meta[f"em:{em}"] = info
    return meta


def load_sent_log(limit: int = 50) -> tuple[list[dict[str, str]], set[str], int]:
    """Parse outbox/sent.log into recent entries, set of all sent emails, and today's count."""
    entries: list[dict[str, str]] = []
    sent_emails: set[str] = set()
    today = today_dhaka()
    today_count = 0
    if not SENT_LOG.exists():
        return entries, sent_emails, today_count

    lines = SENT_LOG.read_text(encoding="utf-8", errors="ignore").splitlines()
    for line in lines:
        s = line.strip()
        if not s:
            continue
        parts = s.split()
        ts = parts[0] if parts else ""
        em_m = re.search(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}", s)
        em = em_m.group(0).lower() if em_m else ""
        msgid_m = re.search(r"(<[^>]+>|msg-id=\S+)", s)
        msgid = msgid_m.group(1) if msgid_m else ""
        if em:
            sent_emails.add(em)
        if ts.startswith(today):
            today_count += 1
        lead_id = parts[1] if len(parts) > 1 else ""
        step = parts[3] if len(parts) > 3 else ""
        inbox = parts[4] if len(parts) > 4 else ""
        entries.append({
            "ts": ts,
            "lead_id": lead_id,
            "email": em,
            "step": step,
            "inbox": inbox,
            "message_id": msgid,
            "raw": s,
        })
    return list(reversed(entries[-limit:])), sent_emails, today_count


def parse_replies_md() -> dict:
    """Extract positive replies, stops, OOO, and bounces from Obsidian replies.md."""
    data = {"positives": [], "stops": [], "ooo": [], "bounces": [], "automated": []}
    if not REPLIES_MD.exists():
        return data
    txt = REPLIES_MD.read_text(encoding="utf-8", errors="ignore")
    section = ""
    for raw_line in txt.splitlines():
        line = raw_line.strip()
        low = line.lower()
        if line.startswith("#"):
            if "out of office" in low or "automated acknowledgement" in low:
                section = "ooo"
            elif "bounce" in low or "delivery failure" in low or "ndr" in low:
                section = "bounces"
            elif "stop" in low or "opt-out" in low or "not interested" in low:
                section = "stops"
            elif "reply log (automated)" in low:
                section = "automated"
            elif "positive" in low or "interested" in low or "question" in low:
                section = "positives"
            else:
                section = ""
            continue

        if section in ("positives", "stops", "ooo", "bounces") and line.startswith("|"):
            cells = [c.strip() for c in line.strip("|").split("|")]
            if len(cells) >= 4 and cells[0] and not cells[0].startswith("-") and cells[0].lower() != "date":
                data[section].append(cells)
        elif section == "automated" and line.startswith("- **["):
            data["automated"].append(line)
    return data


def sync_approve_here() -> list[dict[str, str]]:
    """Merge all drafts into APPROVE_HERE.csv preserving Polin's edits."""
    ensure_dirs()
    existing_rows = read_csv_rows(APPROVE_CSV)
    existing_by_id: dict[str, dict[str, str]] = {}
    existing_by_em: dict[str, dict[str, str]] = {}
    for r in existing_rows:
        rid = (r.get("row_id") or "").strip()
        em = (r.get("email") or "").strip().lower()
        if rid:
            existing_by_id[rid] = r
        if em:
            existing_by_em[em] = r

    meta = load_lead_metadata()
    _, sent_emails, _ = load_sent_log(limit=200)

    draft_sources: list[tuple[str, str, Path]] = []
    for p in sorted(OUT_DIR.glob("drafts_*.csv")):
        m = re.search(r"drafts_(\d{4}-\d{2}-\d{2})\.csv", p.name)
        bdate = m.group(1) if m else today_dhaka()
        draft_sources.append((bdate, p.name, p))
    if FIRST_9_DRAFTS.exists():
        draft_sources.append(("2026-11-29", FIRST_9_DRAFTS.name, FIRST_9_DRAFTS))

    merged: list[dict[str, str]] = []
    seen_keys: set[str] = set()

    for bdate, src_name, path in draft_sources:
        for r in read_csv_rows(path):
            rid = (r.get("row_id") or "").strip()
            em = (r.get("email") or "").strip().lower()
            key = rid or em
            if not key or key in seen_keys:
                continue
            seen_keys.add(key)

            prev = existing_by_id.get(rid) or existing_by_em.get(em) or {}
            prev_status = (prev.get("status") or "").strip().lower()

            # Preserve Polin's manual decision or sender's sent status; never auto-approve!
            incoming_status = (r.get("status") or "pending_approval").strip().lower()
            if incoming_status == "approved":
                incoming_status = "pending_approval"
            if prev_status in PRESERVED_STATUSES:
                status = prev_status
            elif em and em in sent_emails and prev_status != "sent":
                status = "sent"
            else:
                status = incoming_status or "pending_approval"

            m_info = meta.get(f"id:{rid}") or meta.get(f"em:{em}") or {}
            dom = m_info.get("domain") or norm_domain(em)
            dm = m_info.get("decision_maker") or (r.get("first_name") or "").strip()
            country = m_info.get("country") or ("UK" if dom.endswith(".co.uk") else ("AU" if dom.endswith(".com.au") else "US"))

            merged.append({
                "row_id": rid,
                "batch_date": prev.get("batch_date") or bdate,
                "source_file": prev.get("source_file") or src_name,
                "company": (r.get("company") or prev.get("company") or "").strip(),
                "domain": dom,
                "decision_maker": dm,
                "first_name": (r.get("first_name") or prev.get("first_name") or "").strip(),
                "email": em,
                "country": country,
                "score": m_info.get("score") or prev.get("score") or "",
                "dm_proof_quote": (r.get("dm_proof_quote") or prev.get("dm_proof_quote") or "").strip(),
                "dm_proof_url": (r.get("dm_proof_url") or prev.get("dm_proof_url") or "").strip(),
                "gap_verified_url": (r.get("gap_verified_url") or prev.get("gap_verified_url") or "").strip(),
                "hook_source_url": (r.get("hook_source_url") or m_info.get("hook_source_url") or prev.get("hook_source_url") or "").strip(),
                "subject": (r.get("subject") or prev.get("subject") or "").strip(),
                "body": (r.get("body") or prev.get("body") or "").strip(),
                "followup_day4": (r.get("followup_day4") or prev.get("followup_day4") or "").strip(),
                "status": status,
                "inbox": (prev.get("inbox") or "").strip(),
                "sent_at": (prev.get("sent_at") or "").strip(),
                "message_id": (prev.get("message_id") or "").strip(),
                "reply_status": (prev.get("reply_status") or "").strip(),
            })

    # Keep any manually added rows in APPROVE_HERE.csv that weren't in source files
    for r in existing_rows:
        key = (r.get("row_id") or "").strip() or (r.get("email") or "").strip().lower()
        if key and key not in seen_keys:
            seen_keys.add(key)
            merged.append({k: r.get(k, "") for k in APPROVE_COLS})

    write_csv_rows(APPROVE_CSV, APPROVE_COLS, merged)
    return merged


def linkify_urls(url_field: str) -> str:
    if not url_field:
        return "—"
    parts = [u.strip() for u in re.split(r"\s*;\s*", url_field) if u.strip()]
    out = []
    for i, u in enumerate(parts, 1):
        esc = html.escape(u, quote=True)
        label = re.sub(r"^https?://(www\.)?", "", u).rstrip("/")
        if len(label) > 44:
            label = label[:41] + "..."
        out.append(f'<a href="{esc}" target="_blank" rel="noopener">{html.escape(label)}</a>')
    return "<br>".join(out)


def render_today_html(approve_rows: list[dict[str, str]]) -> Path:
    today = today_dhaka()
    now_str = ts_dhaka()
    health = {}
    if HEALTH_FILE.exists():
        try:
            health = json.loads(HEALTH_FILE.read_text(encoding="utf-8"))
        except Exception:
            health = {}

    stats = {}
    stats_file = OUT_DIR / f"stats_{today}.json"
    if stats_file.exists():
        try:
            stats = json.loads(stats_file.read_text(encoding="utf-8"))
        except Exception:
            stats = {}

    mv = health.get("mv_credits") or get_mv_status()
    sent_entries, _, sent_today = load_sent_log(limit=30)
    replies = parse_replies_md()

    today_found = stats.get("candidates_sourced", 0)
    today_examined = stats.get("examined", 0)
    today_mv_ok = stats.get("mv_ok", health.get("today_counts", {}).get("mv_ok_today", 0))
    today_passed = health.get("today_counts", {}).get("final_passed", 0)
    today_drafted = health.get("today_counts", {}).get("drafts_pending_approval", 0)

    total_pending = sum(1 for r in approve_rows if r.get("status") == "pending_approval")
    total_approved = sum(1 for r in approve_rows if r.get("status") == "approved")
    total_sent_approve = sum(1 for r in approve_rows if r.get("status") == "sent")
    total_skip = sum(1 for r in approve_rows if r.get("status") == "skip")

    reply_count = len(replies["positives"]) + len(replies["automated"])
    bounce_count = len(replies["bounces"])

    engine_paused = PAUSED_FILE.exists() or bool(health.get("engine_paused"))
    sender_paused = SENDER_PAUSED_FILE.exists()
    crm_auth_missing = CRM_AUTH_FILE.exists() and not (HOME / ".config" / "sapphire" / "google_sheets_sa.json").exists()
    errors = health.get("errors") or []

    # Build draft cards HTML
    cards_html = []
    for idx, r in enumerate(approve_rows, 1):
        st = (r.get("status") or "pending_approval").strip().lower()
        badge_cls = {
            "pending_approval": "badge-pending",
            "approved": "badge-approved",
            "sent": "badge-sent",
            "skip": "badge-skip",
            "replied": "badge-replied",
        }.get(st, "badge-other")

        cards_html.append(f"""
        <article class="draft-card" data-status="{html.escape(st)}">
          <div class="draft-head">
            <div>
              <span class="row-id">{html.escape(r.get('row_id', ''))}</span>
              <strong>{html.escape(r.get('company', ''))}</strong>
              <span class="meta">({html.escape(r.get('domain', ''))} · {html.escape(r.get('country', ''))} · Batch {html.escape(r.get('batch_date', ''))})</span>
            </div>
            <span class="badge {badge_cls}">{html.escape(st)}</span>
          </div>
          <div class="draft-meta">
            <div><b>Founder / DM:</b> {html.escape(r.get('decision_maker', ''))} &lt;<code>{html.escape(r.get('email', ''))}</code>&gt;</div>
            <div><b>DM Quote:</b> <em>"{html.escape(r.get('dm_proof_quote', '')[:220])}"</em></div>
            <div class="links-row">
              <span><b>DM Proof:</b> {linkify_urls(r.get('dm_proof_url', ''))}</span>
              <span><b>Gap Proof:</b> {linkify_urls(r.get('gap_verified_url', ''))}</span>
              <span><b>Hook Source:</b> {linkify_urls(r.get('hook_source_url', ''))}</span>
            </div>
          </div>
          <div class="email-box">
            <div class="subject">Subject: <code>{html.escape(r.get('subject', ''))}</code></div>
            <pre class="body">{html.escape(r.get('body', ''))}</pre>
            <details>
              <summary>Day-4 Follow-up</summary>
              <pre class="body followup">{html.escape(r.get('followup_day4', ''))}</pre>
            </details>
          </div>
        </article>
        """)

    # Sent log table rows
    sent_rows_html = []
    for e in sent_entries[:20]:
        sent_rows_html.append(
            f"<tr><td>{html.escape(e['ts'])}</td><td>{html.escape(e['lead_id'])}</td>"
            f"<td><code>{html.escape(e['email'])}</code></td><td>{html.escape(e['inbox'])}</td>"
            f"<td><code class='small'>{html.escape(e['message_id'] or '—')}</code></td></tr>"
        )
    if not sent_rows_html:
        sent_rows_html.append("<tr><td colspan='5' class='muted'>No sends logged yet.</td></tr>")

    # Replies & Bounces rows
    reply_rows_html = []
    for cells in replies["positives"]:
        reply_rows_html.append(
            f"<tr><td><span class='badge badge-replied'>POSITIVE</span></td>"
            f"<td>{html.escape(cells[0])}</td><td>{html.escape(cells[1])}</td>"
            f"<td>{html.escape(cells[2])}</td><td>{html.escape(cells[4] if len(cells) > 4 else cells[3])}</td></tr>"
        )
    for cells in replies["stops"]:
        reply_rows_html.append(
            f"<tr><td><span class='badge badge-skip'>STOP</span></td>"
            f"<td>{html.escape(cells[0])}</td><td>{html.escape(cells[1])}</td>"
            f"<td>{html.escape(cells[2])}</td><td>{html.escape(cells[4] if len(cells) > 4 else cells[3])}</td></tr>"
        )
    for cells in replies["bounces"]:
        reply_rows_html.append(
            f"<tr><td><span class='badge badge-err'>BOUNCE</span></td>"
            f"<td>{html.escape(cells[0])}</td><td>{html.escape(cells[1])}</td>"
            f"<td>{html.escape(cells[2])}</td><td>{html.escape(cells[3])}</td></tr>"
        )
    if not reply_rows_html:
        reply_rows_html.append("<tr><td colspan='5' class='muted'>No replies or bounces recorded yet.</td></tr>")

    status_pill = "PAUSED" if engine_paused else (health.get("status") or "ok").upper()
    status_cls = "badge-err" if engine_paused or errors else "badge-approved"

    doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Sapphire Lead — Today ({html.escape(today)})</title>
<style>
  :root {{ --bg:#0b0f17; --card:#131a26; --border:#243047; --text:#e8eef8; --muted:#95a4bf; --accent:#4da3ff; --ok:#22c55e; --warn:#f59e0b; --err:#ef4444; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; background:var(--bg); color:var(--text); line-height:1.45; }}
  .wrap {{ max-width:1180px; margin:0 auto; padding:24px 20px 60px; }}
  header {{ display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:12px; border-bottom:1px solid var(--border); padding-bottom:16px; margin-bottom:20px; }}
  h1 {{ margin:0; font-size:22px; }}
  h2 {{ margin:28px 0 12px; font-size:17px; border-left:3px solid var(--accent); padding-left:10px; }}
  .sub {{ color:var(--muted); font-size:13px; }}
  .grid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(130px,1fr)); gap:10px; margin-bottom:18px; }}
  .kpi {{ background:var(--card); border:1px solid var(--border); border-radius:10px; padding:12px 14px; }}
  .kpi .lbl {{ font-size:11px; text-transform:uppercase; letter-spacing:.05em; color:var(--muted); }}
  .kpi .val {{ font-size:24px; font-weight:700; margin-top:4px; }}
  .kpi .note {{ font-size:11px; color:var(--muted); margin-top:2px; }}
  .banner {{ background:#172235; border:1px solid var(--border); border-radius:10px; padding:12px 14px; margin-bottom:16px; font-size:13px; }}
  .banner.warn {{ border-color:var(--warn); background:#241c0f; }}
  .banner.err {{ border-color:var(--err); background:#291215; }}
  .filters {{ display:flex; gap:8px; flex-wrap:wrap; margin-bottom:14px; }}
  .filters button {{ background:var(--card); color:var(--text); border:1px solid var(--border); padding:6px 12px; border-radius:7px; cursor:pointer; font-size:12px; }}
  .filters button.active {{ background:var(--accent); color:#041122; border-color:var(--accent); font-weight:600; }}
  .draft-card {{ background:var(--card); border:1px solid var(--border); border-radius:10px; padding:14px 16px; margin-bottom:14px; }}
  .draft-head {{ display:flex; justify-content:space-between; align-items:center; gap:10px; flex-wrap:wrap; margin-bottom:8px; }}
  .row-id {{ font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:12px; background:#1e293b; padding:2px 6px; border-radius:5px; margin-right:6px; }}
  .meta {{ color:var(--muted); font-size:12px; }}
  .draft-meta {{ font-size:13px; color:#cbd5e1; margin-bottom:10px; display:grid; gap:4px; }}
  .links-row {{ display:flex; flex-wrap:wrap; gap:14px; font-size:12px; margin-top:4px; }}
  a {{ color:var(--accent); text-decoration:none; }}
  a:hover {{ text-decoration:underline; }}
  .email-box {{ background:#0d131f; border:1px solid #1e293b; border-radius:8px; padding:12px; }}
  .subject {{ font-size:13px; margin-bottom:8px; color:#f8fafc; }}
  pre.body {{ white-space:pre-wrap; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; font-size:13.5px; margin:0; color:#e2e8f0; }}
  pre.followup {{ margin-top:8px; padding-top:8px; border-top:1px dashed #243047; color:#cbd5e1; }}
  details {{ margin-top:10px; font-size:12px; color:var(--muted); }}
  summary {{ cursor:pointer; color:var(--accent); }}
  .badge {{ font-size:11px; font-weight:600; padding:3px 8px; border-radius:99px; text-transform:uppercase; letter-spacing:.03em; }}
  .badge-pending {{ background:#33260b; color:#fbbf24; border:1px solid #92400e; }}
  .badge-approved {{ background:#0c2d1b; color:#4ade80; border:1px solid #166534; }}
  .badge-sent {{ background:#0e253d; color:#60a5fa; border:1px solid #1d4ed8; }}
  .badge-skip {{ background:#27272a; color:#a1a1aa; border:1px solid #52525b; }}
  .badge-replied {{ background:#2e1065; color:#c084fc; border:1px solid #7e22ce; }}
  .badge-err {{ background:#3b0f13; color:#f87171; border:1px solid #991b1b; }}
  .badge-other {{ background:#1f2937; color:#d1d5db; }}
  table {{ width:100%; border-collapse:collapse; background:var(--card); border:1px solid var(--border); border-radius:10px; overflow:hidden; font-size:12.5px; }}
  th, td {{ padding:8px 10px; border-bottom:1px solid var(--border); text-align:left; vertical-align:top; }}
  th {{ background:#182233; color:var(--muted); font-size:11px; text-transform:uppercase; }}
  code {{ font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:12px; }}
  code.small {{ font-size:11px; color:var(--muted); }}
  .muted {{ color:var(--muted); }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>Sapphire Lead — Daily Operations & Approval Hub</h1>
      <div class="sub">Date: {html.escape(today)} · Updated: {html.escape(now_str)} · Approval file: <code>~/sapphire-brain/engine/out/APPROVE_HERE.csv</code></div>
    </div>
    <div>
      <span class="badge {status_cls}">Engine: {html.escape(status_pill)}</span>
      <span class="badge {'badge-err' if sender_paused else 'badge-pending'}">Sender: {'PAUSED' if sender_paused else 'DISABLED (Tue 1 Dec)'}</span>
    </div>
  </header>

  <section class="grid">
    <div class="kpi"><div class="lbl">Found Today</div><div class="val">{today_found}</div><div class="note">Examined: {today_examined}</div></div>
    <div class="kpi"><div class="lbl">MV Verified OK</div><div class="val">{today_mv_ok}</div><div class="note">Credits: {mv.get('used_today', '?')}/{mv.get('daily_cap', '?')}</div></div>
    <div class="kpi"><div class="lbl">Passed Audit</div><div class="val">{today_passed}</div><div class="note">Self-audit: {html.escape(str(health.get('self_audit', {}).get('pass_rate', 'N/A')))}</div></div>
    <div class="kpi"><div class="lbl">Drafts Pending</div><div class="val">{total_pending}</div><div class="note">Today: {today_drafted} · Skip: {total_skip}</div></div>
    <div class="kpi"><div class="lbl">Approved</div><div class="val">{total_approved}</div><div class="note">Ready for Tue 1 Dec</div></div>
    <div class="kpi"><div class="lbl">Sent</div><div class="val">{sent_today}</div><div class="note">Approve CSV sent: {total_sent_approve}</div></div>
    <div class="kpi"><div class="lbl">Replies</div><div class="val">{reply_count}</div><div class="note">Stops: {len(replies['stops'])}</div></div>
    <div class="kpi"><div class="lbl">Bounces</div><div class="val">{bounce_count}</div><div class="note">From replies.md</div></div>
  </section>

  <div class="banner">
    <b>How to approve:</b> Open <code>~/sapphire-brain/engine/out/APPROVE_HERE.csv</code> and change <code>status</code> from <code>pending_approval</code> to <code>approved</code> or <code>skip</code>. Nothing ever sends until you mark <code>approved</code> AND enable the Tue 1 Dec Spacemail sender after seed testing.
    {'<br><b style="color:#fbbf24;">CRM Sheet Sync:</b> Waiting on Google Sheets service account key (see <code>~/sapphire-brain/engine/CRM_AUTH_NEEDED.md</code>). Target sheet: <code>' + html.escape(CRM_SHEET_ID) + '</code>.' if crm_auth_missing else ''}
  </div>

  {'<div class="banner err"><b>ENGINE PAUSED:</b> See <code>~/sapphire-brain/engine/ENGINE_PAUSED.md</code> before resuming.</div>' if engine_paused else ''}
  {'<div class="banner warn"><b>Errors reported:</b> ' + html.escape('; '.join(errors)) + '</div>' if errors else ''}

  <h2>1. Drafts Waiting for Approval ({len(approve_rows)} total)</h2>
  <div class="filters">
    <button class="active" onclick="filterDrafts('all', this)">All ({len(approve_rows)})</button>
    <button onclick="filterDrafts('pending_approval', this)">Pending ({total_pending})</button>
    <button onclick="filterDrafts('approved', this)">Approved ({total_approved})</button>
    <button onclick="filterDrafts('sent', this)">Sent ({total_sent_approve})</button>
    <button onclick="filterDrafts('skip', this)">Skipped ({total_skip})</button>
  </div>
  <section id="drafts-list">
    {''.join(cards_html) if cards_html else '<p class="muted">No drafts yet.</p>'}
  </section>

  <h2>2. Engine Health & Limits</h2>
  <table>
    <tr><th>Metric</th><th>Value</th></tr>
    <tr><td>Last Run (Asia/Dhaka)</td><td>{html.escape(str(health.get('last_run_dhaka', now_str)))}</td></tr>
    <tr><td>Engine Status</td><td>{html.escape(status_pill)} (Paused: {'YES' if engine_paused else 'NO'})</td></tr>
    <tr><td>Queue Pending / Verify Carryover</td><td>{health.get('today_counts', {}).get('queue_pending', 0)} queued · {health.get('today_counts', {}).get('carryover_verify', 0)} verify carryover</td></tr>
    <tr><td>MillionVerifier Credits Today</td><td>{mv.get('used_today', '?')} used / {mv.get('daily_cap', '?')} cap ({mv.get('remaining', '?')} remaining)</td></tr>
    <tr><td>Self-Audit Sample</td><td>{html.escape(str(health.get('self_audit', {}).get('pass_rate', 'N/A')))}</td></tr>
    <tr><td>CRM Google Sheet</td><td><code>{html.escape(CRM_SHEET_ID)}</code> — {'Auth needed (CRM_AUTH_NEEDED.md)' if crm_auth_missing else 'Connected'}</td></tr>
    <tr><td>Errors</td><td>{html.escape(', '.join(errors) if errors else 'None')}</td></tr>
  </table>

  <h2>3. Replies & Bounces (from replies.md)</h2>
  <table>
    <thead><tr><th>Type</th><th>Date</th><th>Contact / Recipient</th><th>Brand / Inbox</th><th>Note / Error</th></tr></thead>
    <tbody>{''.join(reply_rows_html)}</tbody>
  </table>

  <h2>4. Recent Sent Log (from outbox/sent.log)</h2>
  <table>
    <thead><tr><th>Timestamp</th><th>Lead ID</th><th>Email</th><th>Inbox</th><th>Message-ID</th></tr></thead>
    <tbody>{''.join(sent_rows_html)}</tbody>
  </table>
</div>
<script>
function filterDrafts(status, btn) {{
  document.querySelectorAll('.filters button').forEach(b => b.classList.remove('active'));
  btn.classList.add('active');
  document.querySelectorAll('.draft-card').forEach(c => {{
    c.style.display = (status === 'all' || c.dataset.status === status) ? '' : 'none';
  }});
}}
</script>
</body>
</html>
"""
    TODAY_HTML.write_text(doc, encoding="utf-8")

    # Create or refresh Desktop symlink
    try:
        DESKTOP_SYMLINK.parent.mkdir(parents=True, exist_ok=True)
        if DESKTOP_SYMLINK.is_symlink() or DESKTOP_SYMLINK.exists():
            if DESKTOP_SYMLINK.is_symlink() and os.readlink(DESKTOP_SYMLINK) != str(TODAY_HTML):
                DESKTOP_SYMLINK.unlink()
                DESKTOP_SYMLINK.symlink_to(TODAY_HTML)
        else:
            DESKTOP_SYMLINK.symlink_to(TODAY_HTML)
    except Exception:
        pass

    return TODAY_HTML


def main() -> int:
    rows = sync_approve_here()
    html_path = render_today_html(rows)
    print(json.dumps({
        "approve_csv": str(APPROVE_CSV),
        "approve_rows": len(rows),
        "pending_approval": sum(1 for r in rows if r.get("status") == "pending_approval"),
        "approved": sum(1 for r in rows if r.get("status") == "approved"),
        "today_html": str(html_path),
        "desktop_symlink": str(DESKTOP_SYMLINK),
        "symlink_ok": DESKTOP_SYMLINK.is_symlink(),
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
