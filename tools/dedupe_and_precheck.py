#!/usr/bin/env python3
"""Stage B (Dedupe) + Free Stage C Pre-check (DNS, live HTTP, signals, catch-all domain check).

Reads incoming candidate CSVs from engine/queue/incoming/*.csv (and existing queue),
dedupes by domain against all CRM/pipeline/sent/DNC/cleanup/rejected logs,
checks DNS + HTTP 200 + free technical signals (Meta pixel, Klaviyo, Shopify, video),
and writes clean candidates to engine/queue/candidates_pending.csv.
"""

from __future__ import annotations

import argparse
import json
import re
import socket
import subprocess
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from common import (
    ALL_COLS,
    FREE_MAIL_DOMAINS,
    OUT_DIR,
    PLATFORM_DOMAINS,
    PROCESSED_DOMAINS,
    QUEUE_COLS,
    QUEUE_DIR,
    append_csv_rows,
    ensure_dirs,
    load_catchall_domains,
    load_dedupe_sets,
    norm_domain,
    populate_qa_columns,
    read_csv_rows,
    today_dhaka,
    ts_dhaka,
    write_csv_rows,
)

PENDING_QUEUE = QUEUE_DIR / "candidates_pending.csv"

OFF_ICP_RE = re.compile(
    r"\b(dental lab|dentistry|mortgage|home loan|real estate|realtor|law firm|attorney|"
    r"insurance|b2b saas|marketing agency|seo agency|growth agency|staffing firm|"
    r"recruiting|software consulting|course creator|coaching program)\b",
    re.I,
)
PARKED_RE = re.compile(
    r"(domain is for sale|buy this domain|parked free|godaddy|sedoparking|"
    r"this store is unavailable|opening soon|enter store using password|"
    r"sorry, this shop is currently unavailable)",
    re.I,
)


def dig_check(rtype: str, host: str) -> bool:
    try:
        out = subprocess.run(
            ["dig", "+short", "+time=3", "+tries=1", rtype, host],
            capture_output=True, text=True, timeout=8
        ).stdout.strip()
        return bool(out) and "timed out" not in out
    except Exception:
        try:
            socket.setdefaulttimeout(4)
            socket.getaddrinfo(host, None)
            return True
        except Exception:
            return False


def precheck_candidate(row: dict[str, str], catchall_doms: set[str]) -> dict:
    dom = norm_domain(row.get("domain", "") or row.get("url", ""))
    url = (row.get("url") or f"https://{dom}/").strip()
    if "://" not in url:
        url = "https://" + url

    if not dom or dom in PLATFORM_DOMAINS or dom in FREE_MAIL_DOMAINS:
        return {"ok": False, "reason": "invalid_or_platform_domain", "domain": dom}

    if dom in catchall_doms:
        return {"ok": False, "reason": "known_catch_all_domain", "domain": dom}

    if not (dig_check("A", dom) or dig_check("AAAA", dom) or dig_check("CNAME", dom)):
        return {"ok": False, "reason": "domain_no_dns", "domain": dom}

    if not (dig_check("MX", dom) or dig_check("A", dom)):
        return {"ok": False, "reason": "domain_no_mx", "domain": dom}

    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"},
    )
    status = 0
    html = ""
    final_url = url
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            status = resp.status
            final_url = resp.geturl() or url
            html = resp.read(300000).decode("utf-8", errors="ignore")
    except urllib.error.HTTPError as e:
        status = e.code
    except Exception as e:
        return {"ok": False, "reason": f"http_connect_error:{type(e).__name__}", "domain": dom}

    if status < 200 or status >= 400 or len(html.strip()) < 200:
        return {"ok": False, "reason": f"http_bad_status_{status}", "domain": dom}

    low = html.lower()
    if PARKED_RE.search(html):
        return {"ok": False, "reason": "site_parked_or_password", "domain": dom}

    final_dom = norm_domain(final_url)
    if final_dom in PLATFORM_DOMAINS:
        return {"ok": False, "reason": f"redirects_to_platform:{final_dom}", "domain": dom}

    # Check off-ICP text signals in title/meta
    title_m = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
    title_txt = title_m.group(1).strip() if title_m else ""
    if OFF_ICP_RE.search(title_txt + " " + (row.get("hint_notes") or "")):
        return {"ok": False, "reason": "off_icp_business_type", "domain": dom}

    # Free gap/platform signals to pass to researcher
    # Check BOTH legacy inline scripts AND Shopify Web Pixels Manager (webPixelsConfigList)
    signals = []
    if "cdn.shopify.com" in low or "shopify.theme" in low:
        signals.append("shopify")
    has_meta = any(
        tok in low
        for tok in (
            "fbevents.js",
            "fbq(",
            "facebook_pixel",
            "facebookcapienabled",
            '"apiclientid":"2329312"',
            '"apiclientid":2329312',
            'name":"meta pixel',
            "facebook-domain-verification",
        )
    )
    if has_meta:
        signals.append("has_meta_pixel")
    else:
        signals.append("no_meta_pixel_detected")
    has_klaviyo = any(
        tok in low
        for tok in (
            "klaviyo",
            '"apiclientid":"123074"',
            '"apiclientid":123074',
        )
    )
    if has_klaviyo:
        signals.append("has_klaviyo")
    else:
        signals.append("no_klaviyo_detected")
    if any(k in low for k in ("rechargepayments", "boldsubscriptions", "skio", "stay.ai", "subscribe & save", "subscribe and save")):
        signals.append("has_subscriptions")
    else:
        signals.append("no_subscriptions_detected")
    if "<video" in low or "vimeo" in low or "youtube" in low:
        signals.append("has_home_video")
    else:
        signals.append("no_home_video")

    return {
        "ok": True,
        "domain": dom,
        "url": final_url if norm_domain(final_url) == dom else url,
        "signals": ",".join(signals),
    }


def ingest_and_precheck(incoming_files: list[Path], max_precheck: int = 400) -> dict:
    ensure_dirs()
    blocked_doms, _, dom_reasons = load_dedupe_sets()
    catchall_doms = load_catchall_domains()

    existing_queue = read_csv_rows(PENDING_QUEUE)
    raw_incoming: list[dict[str, str]] = []
    processed_files: list[Path] = []

    for f in incoming_files:
        if f.exists():
            raw_incoming.extend(read_csv_rows(f))
            processed_files.append(f)

    deduped_candidates = []
    seen_now: set[str] = set()
    rejected_rows = []
    processed_log = []
    stats = {"incoming_total": len(raw_incoming), "dedupe_skipped": 0, "precheck_passed": 0, "precheck_rejected": 0}
    today = today_dhaka()
    now_str = ts_dhaka()

    for r in raw_incoming:
        dom = norm_domain(r.get("domain", "") or r.get("url", ""))
        if not dom or dom in PLATFORM_DOMAINS or dom in FREE_MAIL_DOMAINS:
            stats["dedupe_skipped"] += 1
            continue
        if dom in blocked_doms or dom in seen_now:
            stats["dedupe_skipped"] += 1
            continue
        seen_now.add(dom)
        deduped_candidates.append(r)

    to_check = deduped_candidates[:max_precheck]
    overflow = deduped_candidates[max_precheck:]

    with ThreadPoolExecutor(max_workers=12) as ex:
        results = list(ex.map(lambda r: precheck_candidate(r, catchall_doms), to_check))

    new_queue_rows = []
    for idx, (orig, res) in enumerate(zip(to_check, results), start=1):
        dom = res.get("domain") or norm_domain(orig.get("domain", "") or orig.get("url", ""))
        cid = orig.get("candidate_id") or f"CAND-{today.replace('-', '')}-{len(existing_queue) + idx:04d}"
        if res["ok"]:
            stats["precheck_passed"] += 1
            notes = (orig.get("hint_notes") or "").strip()
            sig = res["signals"]
            merged_notes = f"{notes} | signals={sig}".strip(" |")
            new_queue_rows.append({
                "candidate_id": cid,
                "company": (orig.get("company") or dom).strip(),
                "domain": dom,
                "url": res["url"],
                "source_lane": (orig.get("source_lane") or orig.get("source") or "unknown").strip(),
                "source_url": (orig.get("source_url") or "").strip(),
                "hint_country": (orig.get("hint_country") or "").strip(),
                "hint_notes": merged_notes,
                "added_at_dhaka": orig.get("added_at_dhaka") or now_str,
            })
        else:
            stats["precheck_rejected"] += 1
            rej = populate_qa_columns({
                "source": orig.get("source_lane") or "stage_a_source",
                "row_id": cid,
                "company": (orig.get("company") or dom).strip(),
                "domain": dom,
                "url_loads_today": "no" if res["reason"].startswith(("http_", "domain_no_", "site_parked")) else "yes",
                "verdict": "reject",
                "reject_reason": res["reason"],
                "status": "rejected_precheck",
                "checked_at_dhaka": now_str,
            }, owner="dedupe_precheck")
            rejected_rows.append(rej)
            processed_log.append({
                "domain": dom, "email": "", "verdict": "reject",
                "reason": res["reason"], "updated_at_dhaka": now_str,
            })

    # Keep overflow unchecked in queue? Only if explicitly valid domain, better to leave overflow in incoming or check all.
    # For safety, re-queue overflow only if needed, though max_precheck=400 handles full day.
    if overflow:
        for orig in overflow:
            dom = norm_domain(orig.get("domain", "") or orig.get("url", ""))
            new_queue_rows.append({
                "candidate_id": orig.get("candidate_id") or f"CAND-{today.replace('-', '')}-OVF",
                "company": (orig.get("company") or dom).strip(),
                "domain": dom,
                "url": (orig.get("url") or f"https://{dom}/").strip(),
                "source_lane": (orig.get("source_lane") or "unknown").strip(),
                "source_url": (orig.get("source_url") or "").strip(),
                "hint_country": (orig.get("hint_country") or "").strip(),
                "hint_notes": (orig.get("hint_notes") or "").strip(),
                "added_at_dhaka": orig.get("added_at_dhaka") or now_str,
            })

    merged_queue = existing_queue + new_queue_rows
    write_csv_rows(PENDING_QUEUE, QUEUE_COLS, merged_queue)

    if rejected_rows:
        append_csv_rows(OUT_DIR / f"rejected_{today}.csv", ALL_COLS, rejected_rows)
    if processed_log:
        append_csv_rows(PROCESSED_DOMAINS, ["domain", "email", "verdict", "reason", "updated_at_dhaka"], processed_log)

    # Archive processed incoming files so re-runs are idempotent
    arch_dir = QUEUE_DIR / "archive"
    arch_dir.mkdir(parents=True, exist_ok=True)
    for f in processed_files:
        if f.parent == QUEUE_DIR / "incoming":
            dest = arch_dir / f"{today}_{f.name}"
            if dest.exists():
                dest = arch_dir / f"{today}_{int(Path(f).stat().st_mtime)}_{f.name}"
            f.rename(dest)

    stats["queue_total"] = len(merged_queue)
    return stats


def pop_shards(count: int, shard1_path: Path, shard2_path: Path) -> dict:
    """Pop up to `count` candidates from candidates_pending.csv into 2 shard CSVs."""
    rows = read_csv_rows(PENDING_QUEUE)
    # Also ensure anything popped is still not in dedupe sets (extra guard)
    blocked_doms, _, _ = load_dedupe_sets()
    # Note: PENDING_QUEUE domains are in load_dedupe_sets() under 'already_in_queue', so check without PENDING_QUEUE:
    # Actually we only want to exclude domains already in processed/out/CRM/new_leads/cleanup.
    # Let's filter clean rows against OUT_DIR & PROCESSED_DOMAINS:
    seen_out = set()
    for r in read_csv_rows(PROCESSED_DOMAINS):
        d = norm_domain(r.get("domain", ""))
        if d:
            seen_out.add(d)
    for p in list(OUT_DIR.glob("fresh_leads_*.csv")) + list(OUT_DIR.glob("rejected_*.csv")) + list(OUT_DIR.glob("legal_review_*.csv")):
        for r in read_csv_rows(p):
            d = norm_domain(r.get("domain", ""))
            if d:
                seen_out.add(d)

    clean = [r for r in rows if norm_domain(r.get("domain", "")) not in seen_out]
    batch = clean[:count]
    remaining = clean[count:]
    write_csv_rows(PENDING_QUEUE, QUEUE_COLS, remaining)

    mid = (len(batch) + 1) // 2
    s1 = batch[:mid]
    s2 = batch[mid:]
    write_csv_rows(shard1_path, QUEUE_COLS, s1)
    write_csv_rows(shard2_path, QUEUE_COLS, s2)
    return {"popped": len(batch), "shard1": len(s1), "shard2": len(s2), "queue_remaining": len(remaining)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ingest", action="store_true", help="Ingest engine/queue/incoming/*.csv, dedupe, and precheck")
    ap.add_argument("--in", dest="inputs", nargs="*", help="Explicit input CSV files to ingest")
    ap.add_argument("--pop", type=int, default=0, help="Pop N candidates into --shard1 and --shard2")
    ap.add_argument("--shard1", type=Path)
    ap.add_argument("--shard2", type=Path)
    args = ap.parse_args()

    result = {}
    if args.ingest or args.inputs:
        files = [Path(p) for p in (args.inputs or [])]
        if not files:
            files = sorted((QUEUE_DIR / "incoming").glob("*.csv"))
        result["ingest"] = ingest_and_precheck(files)
    if args.pop > 0:
        if not args.shard1 or not args.shard2:
            raise SystemExit("--pop requires --shard1 and --shard2")
        result["pop"] = pop_shards(args.pop, args.shard1, args.shard2)

    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
