"""
clean_us_medicines.py — Phase 1 US Data Cleaner for Medicaid NADAC CSV
Shrinks a 100 MB+ NADAC weekly CSV (1M+ historical rows) down to ONLY the
latest price per NDC and saves us_medicines_clean.csv in the same folder.

How to run (Windows Command Prompt):
    Put this file next to nadac-national-average-drug-acquisition-cost-12-30-2026.csv
    (or keep the CSV in Downloads) and run:
        py clean_us_medicines.py

Zero extra packages needed — uses only built-in Python libraries!
"""

import csv
import re
import time
from datetime import datetime
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
OUT_CSV = SCRIPT_DIR / "us_medicines_clean.csv"

# Normalize US names -> same INN base keys used by MedRate globally
US_NAME_NORMALIZE = {
    "acetaminophen": "paracetamol",
    "apap": "paracetamol",
    "amoxicillin": "amoxycillin",
    "albuterol": "salbutamol",
    "epinephrine": "adrenaline",
    "lidocaine": "lignocaine",
    "furosemide": "frusemide",
    "glyburide": "glibenclamide",
    "levothyroxine": "thyroxine",
}


def find_nadac_csv() -> Path:
    candidates = [
        SCRIPT_DIR / "nadac-national-average-drug-acquisition-cost-12-30-2026.csv",
        Path.cwd() / "nadac-national-average-drug-acquisition-cost-12-30-2026.csv",
        Path.home() / "Downloads" / "nadac-national-average-drug-acquisition-cost-12-30-2026.csv",
    ]
    for c in candidates:
        if c.exists():
            return c
    # Fallback: any *nadac*.csv in script folder, cwd, or Downloads
    for folder in (SCRIPT_DIR, Path.cwd(), Path.home() / "Downloads"):
        if folder.exists():
            hits = sorted(folder.glob("*nadac*.csv"))
            if hits:
                return hits[-1]
    return candidates[0]


def get_col(row: dict, *names: str) -> str:
    lower_map = {k.strip().lower(): v for k, v in row.items() if k is not None}
    for n in names:
        v = lower_map.get(n.lower())
        if v is not None:
            return str(v).strip()
    return ""


def parse_date(s: str) -> tuple[int, int, int]:
    s = (s or "").strip()
    for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%Y/%m/%d"):
        try:
            d = datetime.strptime(s, fmt)
            return (d.year, d.month, d.day)
        except ValueError:
            continue
    return (0, 0, 0)


def detect_release(desc: str) -> str:
    d = f" {desc.upper()} "
    if any(t in d for t in (" ER ", " EXTENDED", " XR ", " XL ", " 24HR ", " 24H ", " 12HR ", " 12H ", " 8 HOUR ", " 8HR ")):
        return "er"
    if any(t in d for t in (" SR ", " SUSTAINED", " CR ", " CONTROLLED")):
        return "sr"
    if any(t in d for t in (" DR ", " DELAYED")):
        return "dr"
    if any(t in d for t in (" EC ", " ENTERIC")):
        return "ec"
    if " ODT " in d or "DISINTEGRAT" in d:
        return "odt"
    return "normal"


def detect_form(desc: str) -> str:
    d = f" {desc.upper()} "
    if any(t in d for t in (" TABLET", " TAB ", " TB ", " TAB.", " CAPLET")):
        return "tablet"
    if any(t in d for t in (" CAPSULE", " CAP ", " CP ")):
        return "capsule"
    if any(t in d for t in (" SYRUP", " SOLUTION", " SOLN", " SUSP", " ELIXIR", " LIQUID")):
        return "syrup"
    if " SPRAY" in d:
        return "spray"
    if any(t in d for t in (" INJECT", " VIAL", " SYRINGE", " PEN ")):
        return "injection"
    if any(t in d for t in (" CREAM", " OINT", " GEL", " LOTION")):
        return "cream"
    if " DROP" in d:
        return "drops"
    return "other"


def build_salt_key(desc: str) -> str:
    s = desc.lower()
    # Extract strengths like 650 mg, 500-125 mg, 55 mcg
    strengths = re.findall(r"(\d+(?:\.\d+)?)\s*(mg|mcg|g|ml|%|iu)\b", s)
    # Strip trailing form/release words to approximate core ingredient name
    core = re.sub(r"\b(\d+(?:\.\d+)?\s*(mg|mcg|g|ml|%|iu)?|tablet|tab|tb|capsule|cap|cp|syrup|solution|soln|susp|spray|cream|oint|gel|drops|er|sr|xr|dr|ec|odt|12hr|24hr|24h|8hr|hour|oral|extended|delayed|release)\b", " ", s)
    core = re.sub(r"[^a-z0-9+/\- ]+", " ", core)
    words = [w for w in core.split() if len(w) >= 3]
    if not words:
        words = [re.sub(r"[^a-z0-9]+", "", s)[:20]]
    base_name = "_".join(words[:3])
    for us_name, inn_name in US_NAME_NORMALIZE.items():
        if us_name in base_name:
            base_name = base_name.replace(us_name, inn_name)
    if strengths:
        st = "_".join(f"{num}{unit}" for num, unit in strengths[:2])
        return f"{base_name}_{st}"
    return base_name


def clean_nadac() -> None:
    src = find_nadac_csv()
    if not src.exists():
        print("=" * 60)
        print("ERROR: NADAC CSV not found!")
        print(f"Put nadac-national-average-drug-acquisition-cost-12-30-2026.csv in: {SCRIPT_DIR}")
        print(f"(Also checked: {Path.cwd()} and {Path.home() / 'Downloads'})")
        print("=" * 60)
        return

    print(f"Reading: {src}")
    t0 = time.time()
    latest_by_ndc: dict[str, tuple[tuple[int, int, int], dict]] = {}
    rows_read = 0
    rows_skipped = 0

    with src.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            rows_read += 1
            ndc = get_col(row, "NDC", "ndc")
            desc = get_col(row, "NDC Description", "ndc_description")
            ppu_str = get_col(row, "NADAC Per Unit", "nadac_per_unit")
            if not ndc or not desc or not ppu_str:
                rows_skipped += 1
                continue
            try:
                ppu = float(ppu_str.replace("$", "").replace(",", ""))
            except ValueError:
                rows_skipped += 1
                continue
            if ppu <= 0:
                rows_skipped += 1
                continue

            as_of = get_col(row, "As of Date", "as_of_date", "Effective Date", "effective_date")
            date_key = parse_date(as_of)

            prev = latest_by_ndc.get(ndc)
            if prev is None or date_key >= prev[0]:
                pricing_unit = get_col(row, "Pricing Unit", "pricing_unit") or "EA"
                otc = get_col(row, "OTC", "otc").upper()
                cls_rate = get_col(row, "Classification for Rate Setting", "classification_for_rate_setting").upper()
                latest_by_ndc[ndc] = (
                    date_key,
                    {
                        "brand_name": desc.title(),
                        "salt_key": build_salt_key(desc),
                        "salt_display": desc.title(),
                        "form": detect_form(desc),
                        "release_type": detect_release(desc),
                        "manufacturer": "US Brand (Rx/OTC)" if cls_rate == "B" else "US Generic",
                        "pack_size": 1,
                        "pack_label": f"per {pricing_unit}",
                        "mrp": round(ppu, 5),
                        "price_per_unit": round(ppu, 5),
                        "ndc": ndc,
                        "otc_flag": "OTC" if otc == "Y" else "Rx",
                        "class_type": cls_rate or "G",
                        "as_of_date": as_of,
                        "country": "US",
                        "currency": "USD",
                    },
                )

    fieldnames = [
        "brand_name", "salt_key", "salt_display", "form", "release_type",
        "manufacturer", "pack_size", "pack_label", "mrp", "price_per_unit",
        "ndc", "otc_flag", "class_type", "as_of_date", "country", "currency",
    ]
    kept = [v[1] for v in latest_by_ndc.values()]
    kept.sort(key=lambda x: (x["salt_key"], x["price_per_unit"]))

    with OUT_CSV.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(kept)

    unique_groups = len({(r["salt_key"], r["form"], r["release_type"]) for r in kept})
    print(f"Done in {time.time() - t0:.2f}s!")
    print(f"Read: {rows_read:,} historical rows -> Skipped: {rows_skipped:,}")
    print(f"Kept latest unique US NDCs: {len(kept):,} across {unique_groups:,} salt groups")
    print(f"Saved: {OUT_CSV}")


if __name__ == "__main__":
    clean_nadac()