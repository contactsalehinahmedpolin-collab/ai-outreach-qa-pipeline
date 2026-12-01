# AI Outreach QA Pipeline

Deterministic quality-gate, deduplication, and deliverability protection toolkit for multi-agent B2B outreach systems.

## Why It Exists

Autonomous AI agents hallucinate claims, drop opt-out footers, or double-email leads if left unchecked. This pipeline enforces hard deterministic Python gates between AI draft generation and sending:

1. **Draft Copy Validator (`tools/validate_drafts.py`)**: Enforces `status=pending_approval`, blocks links in Email 1, blocks banned/unverified proof claims, and requires physical mailing address + opt-out footer.
2. **Cross-Run Deduplication & Precheck (`tools/dedupe_and_precheck.py`)**: Blocks duplicate domains, catch-all domains, and already-contacted prospects across runs.
3. **Multi-Inbox Lane Manager (`tools/lane_manager.py`)**: Tracks daily per-inbox sending lanes and warm-up caps.
4. **Approved-Only Sender (`tools/send_approved.py`)**: Dry-run by default; requires explicit human approval + independent QA check + automatic pause circuit breaker on bounce >2% or any complaint.
5. **Executive HTML Dashboard (`tools/build_today_dashboard.py`)** & **Self-Audit (`tools/self_audit_and_report.py`)**: Generates daily telemetry and health checks.

## Usage

```bash
export SAPPHIRE_BRAIN_DIR=./data
python3 tools/validate_drafts.py --help
python3 tools/send_approved.py --dry-run
```

## License

MIT © Salehin Ahmed Polin
