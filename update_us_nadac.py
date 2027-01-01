#!/usr/bin/env python3
"""
Weekly updater for us_medicines_clean.csv using the official US CMS Medicaid NADAC dataset.
Source: https://data.medicaid.gov/dataset/fbb83258-11c7-47f5-8b18-5f8e79f7e704

Safety rules:
- Keeps only the latest Effective Date row per NDC with NADAC Per Unit > 0.
- Refuses to overwrite us_medicines_clean.csv if fewer than MIN_ROWS valid NDCs are parsed.
- Outputs columns directly compatible with med_api.py.
"""

import csv
import io
import json
import sys
import urllib.request
from datetime import datetime
from pathlib import Path

DATASET_ID = "fbb83258-11c7-47f5-8b18-5f8e79f7e704"
METASTORE_URL = f"https://data.medicaid.gov/api/1/metastore/schemas/dataset/items/{DATASET_ID}"
OUTPUT_CSV = Path("us_medicines_clean.csv")
MIN_ROWS = 15000


def fetch_json(url: str) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "MedRate-DataUpdater/1.0"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


def find_csv_download_url(meta: dict) -> str:
    dists = meta.get("distribution") or []
    for d in dists:
        dl = d.get("downloadURL") or d.get("accessURL") or ""
        fmt = (d.get("format") or "").lower()
        media = (d.get("mediaType") or "").lower()
        if dl.endswith(".csv") or "csv" in fmt or "csv" in media:
            return dl
    raise RuntimeError("Could not find CSV downloadURL in CMS Medicaid NADAC metadata.")


def parse_date(s: str):
    for fmt in ("%m/%d/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime((s or "").strip(), fmt)
        except ValueError:
            continue
    return datetime.min


def main():
    print(f"Fetching metadata from {METASTORE_URL} ...")
    meta = fetch_json(METASTORE_URL)
    csv_url = find_csv_download_url(meta)
    print(f"Downloading latest NADAC CSV from {csv_url} ...")

    req = urllib.request.Request(csv_url, headers={"User-Agent": "MedRate-DataUpdater/1.0"})
    latest_by_ndc = {}

    with urllib.request.urlopen(req, timeout=180) as resp:
        text_stream = io.TextIOWrapper(resp, encoding="utf-8", errors="replace", newline="")
        reader = csv.DictReader(text_stream)
        for row in reader:
            ndc = (row.get("NDC") or row.get("ndc") or "").strip()
            desc = (row.get("NDC Description") or row.get("ndc_description") or "").strip()
            ppu_raw = (row.get("NADAC Per Unit") or row.get("nadac_per_unit") or "").strip()
            unit = (row.get("Pricing Unit") or row.get("pricing_unit") or "EA").strip() or "EA"
            eff_raw = (row.get("Effective Date") or row.get("effective_date") or "").strip()
            as_of = (row.get("As of Date") or row.get("as_of_date") or "").strip()

            if not ndc or not desc or not ppu_raw:
                continue
            try:
                ppu = float(ppu_raw)
            except ValueError:
                continue
            if ppu <= 0:
                continue

            eff_dt = parse_date(eff_raw)
            prev = latest_by_ndc.get(ndc)
            if prev is None or eff_dt >= prev[0]:
                latest_by_ndc[ndc] = (
                    eff_dt,
                    {
                        "brand_name": desc,
                        "salt_name": desc,
                        "manufacturer": "US CMS Medicaid NADAC",
                        "pack_label": f"1 {unit}",
                        "price_per_unit": f"{ppu:.5f}",
                        "effective_date": eff_raw,
                        "as_of_date": as_of,
                        "ndc": ndc,
                    },
                )

    count = len(latest_by_ndc)
    print(f"Parsed {count:,} unique valid NDCs with positive NADAC prices.")
    if count < MIN_ROWS:
        print(f"ABORT: Row count {count:,} is below safety threshold {MIN_ROWS:,}. Keeping existing CSV.")
        sys.exit(1)

    tmp_path = OUTPUT_CSV.with_suffix(".csv.tmp")
    fieldnames = [
        "brand_name",
        "salt_name",
        "manufacturer",
        "pack_label",
        "price_per_unit",
        "effective_date",
        "as_of_date",
        "ndc",
    ]
    rows_sorted = sorted((v[1] for v in latest_by_ndc.values()), key=lambda r: r["brand_name"])
    with tmp_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows_sorted)

    tmp_path.replace(OUTPUT_CSV)
    print(f"SUCCESS: Updated {OUTPUT_CSV} ({count:,} unique NDCs).")


if __name__ == "__main__":
    main()