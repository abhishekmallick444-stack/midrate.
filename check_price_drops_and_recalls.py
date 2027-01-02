#!/usr/bin/env python3
"""
MedRate — Weekly Price-Drop & Official Recall Alerts Generator

Reads real dated snapshots from price_history.csv (created by record_price_history.py)
and pulls the latest official US FDA drug enforcement/recall notices from openFDA.
Never fabricates historical prices or recall notices.

Outputs:
  alerts_digest.json — structured JSON digest ready for med_api.py / email / WhatsApp alerts.

Optional email delivery (only runs if all SMTP_* env vars are set):
  SMTP_HOST, SMTP_PORT (default 587), SMTP_USER, SMTP_PASS, ALERT_EMAIL_TO
"""
import csv
import datetime as dt
import json
import os
import smtplib
import sys
import urllib.error
import urllib.request
from email.message import EmailMessage
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
PRICE_HISTORY_CSV = BASE_DIR / "price_history.csv"
OUTPUT_JSON = BASE_DIR / "alerts_digest.json"
WATCHLIST_JSON = BASE_DIR / "watchlist.json"
MIN_DROP_PERCENT = float(os.getenv("MIN_DROP_PERCENT", "5.0"))
OPENFDA_RECALL_URL = (
    "https://api.fda.gov/drug/enforcement.json"
    "?limit=20&sort=recall_initiation_date:desc"
)

OFFICIAL_RECALL_PORTALS = {
    "US": "https://www.fda.gov/drugs/drug-safety-and-availability/drug-recalls",
    "UK": "https://www.gov.uk/drug-device-alerts",
    "AU": "https://www.tga.gov.au/safety/recalls-and-other-market-actions/database-recalls-product-alerts-and-product-corrections-drac",
    "IN": "https://cdsco.gov.in/opencms/opencms/en/Notifications/Alerts/",
}


def detect_price_drops(csv_path: Path, min_drop_pct: float = 5.0) -> dict:
    """Compare the two most recent snapshot dates per country (strictly separate bases)."""
    if not csv_path.exists():
        return {
            "status": "no_history_yet",
            "note": "price_history.csv not found yet. Run record_price_history.py to collect dated snapshots.",
            "drops": [],
        }

    # Expected columns from record_price_history.py: date, country, key/name, price, (optional basis/unit)
    rows_by_country_date = {}
    with csv_path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            country = (row.get("country") or "").strip().upper()
            snap_date = (row.get("date") or row.get("snapshot_date") or "").strip()
            name = (row.get("name") or row.get("medicine") or row.get("salt") or row.get("key") or "").strip()
            raw_price = (row.get("price") or row.get("unit_price") or "").strip()
            if not (country and snap_date and name and raw_price):
                continue
            try:
                price = float(raw_price)
            except ValueError:
                continue
            if price <= 0:
                continue
            rows_by_country_date.setdefault(country, {}).setdefault(snap_date, {})[name] = {
                "price": price,
                "basis": (row.get("basis") or row.get("price_basis") or "").strip(),
                "currency": (row.get("currency") or "").strip(),
            }

    drops = []
    compared_countries = {}
    for country, date_map in sorted(rows_by_country_date.items()):
        dates = sorted(date_map.keys())
        if len(dates) < 2:
            compared_countries[country] = {
                "status": "need_second_snapshot",
                "snapshots_available": len(dates),
            }
            continue
        prev_date, curr_date = dates[-2], dates[-1]
        prev_items = date_map[prev_date]
        curr_items = date_map[curr_date]
        country_drops = 0
        for name, curr in curr_items.items():
            prev = prev_items.get(name)
            if not prev or prev["price"] <= 0:
                continue
            pct_change = ((curr["price"] - prev["price"]) / prev["price"]) * 100.0
            if pct_change <= -min_drop_pct:
                drops.append({
                    "country": country,
                    "medicine": name,
                    "prev_date": prev_date,
                    "curr_date": curr_date,
                    "prev_price": round(prev["price"], 4),
                    "curr_price": round(curr["price"], 4),
                    "drop_percent": round(abs(pct_change), 2),
                    "basis": curr["basis"] or prev["basis"],
                    "currency": curr["currency"] or prev["currency"],
                })
                country_drops += 1
        compared_countries[country] = {
            "status": "compared",
            "prev_date": prev_date,
            "curr_date": curr_date,
            "drops_found": country_drops,
        }

    drops.sort(key=lambda d: d["drop_percent"], reverse=True)
    return {
        "status": "ok",
        "min_drop_percent": min_drop_pct,
        "countries": compared_countries,
        "drops": drops[:100],
    }


def fetch_us_fda_recalls() -> dict:
    """Fetch latest official US FDA drug recalls from openFDA (public API, no key required)."""
    req = urllib.request.Request(
        OPENFDA_RECALL_URL,
        headers={"User-Agent": "MedRateHealth-AlertsBot/1.0 (https://medratehealth.com)"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        items = []
        for r in payload.get("results", []):
            items.append({
                "country": "US",
                "source": "US FDA Enforcement Report (openFDA)",
                "recall_number": r.get("recall_number", ""),
                "classification": r.get("classification", ""),
                "status": r.get("status", ""),
                "initiation_date": r.get("recall_initiation_date", ""),
                "product_description": (r.get("product_description") or "")[:240],
                "reason_for_recall": (r.get("reason_for_recall") or "")[:240],
                "firm": r.get("recalling_firm", ""),
                "official_url": OFFICIAL_RECALL_PORTALS["US"],
            })
        return {"status": "ok", "count": len(items), "items": items}
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        return {
            "status": "fetch_error",
            "error": str(exc),
            "items": [],
            "official_url": OFFICIAL_RECALL_PORTALS["US"],
        }


def maybe_send_email_digest(digest: dict) -> None:
    host = os.getenv("SMTP_HOST", "").strip()
    user = os.getenv("SMTP_USER", "").strip()
    password = os.getenv("SMTP_PASS", "").strip()
    to_addr = os.getenv("ALERT_EMAIL_TO", "").strip()
    port = int(os.getenv("SMTP_PORT", "587"))
    if not (host and user and password and to_addr):
        print("SMTP env vars not set — skipping email send (alerts_digest.json written).")
        return

    drops = digest["price_drops"].get("drops", [])
    recalls = digest["us_fda_recalls"].get("items", [])
    lines = [
        f"MedRate Alerts Digest ({digest['generated_at_utc']})",
        f"Official price drops (>= {MIN_DROP_PERCENT}%): {len(drops)}",
        f"Recent US FDA recalls fetched: {len(recalls)}",
        "",
        "Top Price Drops:",
    ]
    for d in drops[:10]:
        lines.append(
            f"- [{d['country']}] {d['medicine']}: {d['prev_price']} -> {d['curr_price']} "
            f"(-{d['drop_percent']}%) [{d['basis']}]"
        )
    lines.append("")
    lines.append("Latest US FDA Recall Notices:")
    for r in recalls[:5]:
        lines.append(f"- ({r['classification']}) {r['firm']}: {r['reason_for_recall']}")
    lines.append("")
    lines.append("MedRate helps people compare medicine prices. We provide information, not medical advice.")

    msg = EmailMessage()
    msg["Subject"] = f"MedRate Alerts: {len(drops)} price drops, {len(recalls)} FDA recalls"
    msg["From"] = user
    msg["To"] = to_addr
    msg.set_content("\n".join(lines))

    with smtplib.SMTP(host, port, timeout=20) as server:
        server.starttls()
        server.login(user, password)
        server.send_message(msg)
    print(f"Email digest sent to {to_addr}.")



def match_watchlist(watchlist_path: Path, drops: list, recalls: list) -> dict:
    """Match price drops and FDA recalls against optional user-saved watchlist.json."""
    if not watchlist_path.exists():
        return {"status": "no_watchlist_yet", "matched_drops": [], "matched_recalls": []}
    try:
        entries = json.loads(watchlist_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return {"status": "invalid_watchlist", "error": str(exc), "matched_drops": [], "matched_recalls": []}
    terms = [str(x.get("medicine", x) if isinstance(x, dict) else x).strip().lower() for x in entries if x]
    terms = [t for t in terms if len(t) >= 3]
    matched_drops = [d for d in drops if any(t in d.get("medicine", "").lower() for t in terms)]
    matched_recalls = [
        r for r in recalls
        if any(t in (r.get("product_description", "") + " " + r.get("reason_for_recall", "")).lower() for t in terms)
    ]
    return {"status": "ok", "terms_checked": len(terms), "matched_drops": matched_drops, "matched_recalls": matched_recalls}


def main() -> int:
    digest = {
        "generated_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "disclaimer": "MedRate helps people compare medicine prices. We provide information, not medical advice.",
        "official_recall_portals": OFFICIAL_RECALL_PORTALS,
        "price_drops": detect_price_drops(PRICE_HISTORY_CSV, MIN_DROP_PERCENT),
        "us_fda_recalls": fetch_us_fda_recalls(),
    }
    digest["watchlist_matches"] = match_watchlist(
        WATCHLIST_JSON,
        digest["price_drops"].get("drops", []),
        digest["us_fda_recalls"].get("items", []),
    )
    OUTPUT_JSON.write_text(json.dumps(digest, indent=2, ensure_ascii=False), encoding="utf-8")
    print(
        f"Wrote {OUTPUT_JSON.name}: "
        f"{len(digest['price_drops'].get('drops', []))} price drops, "
        f"{digest['us_fda_recalls'].get('count', 0)} US FDA recalls "
        f"(status: {digest['us_fda_recalls'].get('status')})."
    )
    maybe_send_email_digest(digest)
    return 0


if __name__ == "__main__":
    sys.exit(main())