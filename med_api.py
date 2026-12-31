"""
med_api.py — Tri-Country FastAPI Backend for MedRate (India + USA + Australia)
Loads BOTH:
  - medicines_clean.csv     (245,960 Indian medicines, INR ₹)
  - us_medicines_clean.csv  (33,622 real US Medicaid NADAC NDCs, USD $)

Install once (Windows Command Prompt):
    py -m pip install fastapi uvicorn pydantic

Run:
    py med_api.py
    (Starts on http://127.0.0.1:8000 — keep this window open while using med_finder.html)
"""

import csv
import difflib
import gzip
import re
import statistics
import time
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import uvicorn

SCRIPT_DIR = Path(__file__).resolve().parent


def find_file(filename: str) -> Optional[Path]:
    """Locate a CSV (or .csv.gz) file reliably on Windows/macOS/Linux/Render."""
    candidates = [
        SCRIPT_DIR / filename,
        SCRIPT_DIR / f"{filename}.gz",
        SCRIPT_DIR.parent / filename,
        SCRIPT_DIR.parent / f"{filename}.gz",
        Path.cwd() / filename,
        Path.cwd() / f"{filename}.gz",
        Path.home() / "Downloads" / filename,
        Path.home() / "Downloads" / f"{filename}.gz",
        SCRIPT_DIR / f"{filename}.csv",
        Path.home() / "Downloads" / f"{filename}.csv",
    ]
    for c in candidates:
        if c.exists() and c.is_file():
            return c
    return None


# Global INN <-> Country Name Alias Map (works across IN, US, UK, CA, EU)
GLOBAL_SALT_ALIASES = {
    "acetaminophen": "paracetamol",
    "apap": "paracetamol",
    "tylenol": "paracetamol",
    "panadol": "paracetamol",
    "doliprane": "paracetamol",
    "amoxicillin": "amoxycillin",
    "albuterol": "salbutamol",
    "epinephrine": "adrenaline",
    "lidocaine": "lignocaine",
    "furosemide": "frusemide",
    "glyburide": "glibenclamide",
    "levothyroxine": "thyroxine",
    "acetylsalicylic": "aspirin",
    "acetysalicylic": "aspirin",
    "diclofenac_potassium": "diclofenac",
    "diclofenac_sodium": "diclofenac",
    "omeprazol": "omeprazole",
    "pantoprazol": "pantoprazole",
    "azithromicin": "azithromycin",
    "paracitamol": "paracetamol",
    "paracitmol": "paracetamol",
    "paracetmol": "paracetamol",
    "parasetamol": "paracetamol",
    "paracitamole": "paracetamol",
    "crocin": "paracetamol",
    "dolo": "paracetamol",
    "ibuprofan": "ibuprofen",
    "cetrizine": "cetirizine",
    "cetirizin": "cetirizine",
    "metformine": "metformin",
}

# Travel Translator Hints (shown alongside matched salt)
GLOBAL_EQUIVALENTS = {
    "paracetamol": {
        "us_ca": "Acetaminophen (e.g., Tylenol / store generic)",
        "uk_au": "Paracetamol (e.g., Panadol / Calpol)",
        "eu": "Paracetamol / Doliprane (FR) / Ben-u-ron (DE)",
    },
    "amoxycillin": {
        "us_ca": "Amoxicillin (Rx required)",
        "uk_au": "Amoxicillin (Rx required)",
        "eu": "Amoxicillin (Rx required)",
    },
    "ibuprofen": {
        "us_ca": "Ibuprofen (e.g., Advil / Motrin)",
        "uk_au": "Ibuprofen (e.g., Nurofen)",
        "eu": "Ibuprofen (e.g., Brufen / Nurofen)",
    },
    "salbutamol": {
        "us_ca": "Albuterol (Rx required)",
        "uk_au": "Salbutamol (e.g., Ventolin)",
        "eu": "Salbutamol (e.g., Ventolin)",
    },
    "pantoprazole": {
        "us_ca": "Pantoprazole (e.g., Protonix, Rx)",
        "uk_au": "Pantoprazole (Rx)",
        "eu": "Pantoprazole (e.g., Pantoloc)",
    },
    "azithromycin": {
        "us_ca": "Azithromycin (e.g., Z-Pak, Rx)",
        "uk_au": "Azithromycin (Rx)",
        "eu": "Azithromycin (Rx)",
    },
    "cetirizine": {
        "us_ca": "Cetirizine (e.g., Zyrtec, OTC)",
        "uk_au": "Cetirizine (e.g., Piriteze, OTC)",
        "eu": "Cetirizine (e.g., Zyrtec)",
    },
    "metformin": {
        "us_ca": "Metformin (e.g., Glucophage, Rx)",
        "uk_au": "Metformin (Rx)",
        "eu": "Metformin (Rx)",
    },
}

app = FastAPI(title="MedRate Global Medicine API (India + USA)", version="3.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class CountryDB:
    def __init__(self, code: str, currency: str, source_label: str):
        self.code = code
        self.currency = currency
        self.source_label = source_label
        self.csv_path: Optional[Path] = None
        self.records: List[dict] = []
        self.by_group: Dict[tuple, List[dict]] = defaultdict(list)
        self.group_median: Dict[tuple, float] = {}
        self.brand_lower_list: List[str] = []
        self.token_index: Dict[str, List[int]] = defaultdict(list)

    def clear(self):
        self.records.clear()
        self.by_group.clear()
        self.group_median.clear()
        self.brand_lower_list.clear()
        self.token_index.clear()

    def load(self, csv_path: Optional[Path]) -> None:
        self.clear()
        self.csv_path = csv_path
        if not csv_path or not csv_path.exists():
            print(f"[{self.code}] CSV not found — skipping {self.code} dataset.")
            return

        t0 = time.time()
        opener = (lambda p: gzip.open(p, "rt", encoding="utf-8-sig", newline="")) if str(csv_path).endswith(".gz") else (lambda p: p.open("r", encoding="utf-8-sig", newline=""))
        with opener(csv_path) as f:
            for row in csv.DictReader(f):
                try:
                    mrp = float(row.get("mrp", 0) or 0)
                    ppu = float(row.get("price_per_unit", 0) or 0)
                    pack_size = float(row.get("pack_size", 1) or 1)
                except ValueError:
                    continue
                if mrp <= 0 or ppu <= 0:
                    continue

                digits = 4 if self.currency == "USD" and ppu < 0.1 else (3 if self.currency == "USD" else 2)
                rec = {
                    "brand_name": row["brand_name"],
                    "salt_key": row["salt_key"],
                    "salt_display": row["salt_display"],
                    "form": row["form"],
                    "release_type": row["release_type"],
                    "manufacturer": row.get("manufacturer", ""),
                    "pack_size": int(pack_size) if pack_size.is_integer() else pack_size,
                    "pack_label": row.get("pack_label", ""),
                    "mrp": round(mrp, digits),
                    "price_per_unit": round(ppu, digits),
                    "brand_lower": row["brand_name"].lower(),
                    "salt_lower": row["salt_key"].replace("_", " ").replace("+", " "),
                    "otc_flag": row.get("otc_flag", ""),
                    "as_of_date": row.get("as_of_date", ""),
                    "country": self.code,
                    "currency": self.currency,
                }
                idx = len(self.records)
                self.records.append(rec)
                self.brand_lower_list.append(rec["brand_lower"])

                gkey = (rec["salt_key"], rec["form"], rec["release_type"])
                self.by_group[gkey].append(rec)

                words = set(re.findall(r"[a-z0-9]{2,}", f"{rec['brand_lower']} {rec['salt_lower']}"))
                for w in words:
                    self.token_index[w].append(idx)

        for gkey, items in self.by_group.items():
            items.sort(key=lambda x: x["price_per_unit"])
            prices = [x["price_per_unit"] for x in items]
            self.group_median[gkey] = statistics.median(prices) if prices else 0.0

        print(f"[{self.code}] Loaded {len(self.records):,} medicines across {len(self.by_group):,} salt groups from {csv_path.name} in {time.time() - t0:.2f}s.")


DBS: Dict[str, CountryDB] = {
    "IN": CountryDB("IN", "INR", "India MRP"),
    "US": CountryDB("US", "USD", "US Medicaid NADAC"),
    "AU": CountryDB("AU", "AUD", "Australia PBS (Jul–Sep 2026)"),
}


def normalize_query(q: str, keep_brand_for_in: bool = True) -> str:
    q = (q or "").lower().strip()
    q = re.sub(r"(\d+)\s*(mg|mcg|g|ml)\b", r"\1\2", q)
    tokens = re.findall(r"[a-z0-9.+]+", q)
    mapped = []
    for tok in tokens:
        if keep_brand_for_in and tok == "dolo":
            mapped.append(tok)
        else:
            mapped.append(GLOBAL_SALT_ALIASES.get(tok, tok))
    return " ".join(mapped)


def get_global_info(salt_key: str) -> Optional[dict]:
    for base, info in GLOBAL_EQUIVALENTS.items():
        if base in salt_key:
            return info
    return None


def pick_db(country: str) -> CountryDB:
    c = (country or "IN").upper().strip()
    db = DBS.get(c)
    if db and db.records:
        return db
    # Fallback to IN if requested country isn't loaded
    if DBS["IN"].records:
        return DBS["IN"]
    if DBS["US"].records:
        return DBS["US"]
    if DBS["AU"].records:
        return DBS["AU"]
    return DBS["IN"]


def find_matching_indices(db: CountryDB, query: str, limit: int = 12) -> List[int]:
    keep_dolo = db.code == "IN"
    norm = normalize_query(query, keep_brand_for_in=keep_dolo)
    if not norm:
        return []
    tokens = [t for t in re.findall(r"[a-z0-9]{2,}", norm)]
    if not tokens:
        return []

    # Exact / prefix brand match shortcut
    exact_hits = []
    for idx, bl in enumerate(db.brand_lower_list):
        if bl == norm:
            exact_hits.append((200, -db.records[idx]["price_per_unit"], idx))
        elif bl.startswith(norm):
            exact_hits.append((120, -db.records[idx]["price_per_unit"], idx))
    if exact_hits:
        exact_hits.sort(reverse=True)
        return [x[2] for x in exact_hits[:limit]]

    # Inverted token index + full fuzzy fallback
    candidate_sets = []
    for tok in tokens:
        hits = db.token_index.get(tok)
        if not hits:
            close_keys = difflib.get_close_matches(tok, list(db.token_index.keys()), n=3, cutoff=0.72)
            merged = []
            for ck in close_keys:
                merged.extend(db.token_index[ck])
            hits = merged
        if hits:
            candidate_sets.append(set(hits))

    if not candidate_sets:
        return []

    intersect = set.intersection(*candidate_sets) if len(candidate_sets) > 1 else candidate_sets[0]
    pool = intersect if len(intersect) >= 1 else set.union(*candidate_sets)

    scored = []
    for idx in pool:
        r = db.records[idx]
        bl = r["brand_lower"]
        score = 0
        if norm == bl:
            score += 200
        elif bl.startswith(norm):
            score += 120
        elif norm in bl:
            score += 60
        for tok in tokens:
            if tok in bl:
                score += 15
            if tok in r["salt_lower"]:
                score += 12
        if r["release_type"] == "normal":
            score += 3
        scored.append((score, -r["price_per_unit"], idx))

    scored.sort(reverse=True)
    return [x[2] for x in scored[:limit]]


def format_substitutes(db: CountryDB, salt_key: str, form: str, release_type: str, ref_ppu: Optional[float] = None, limit: int = 40) -> dict:
    gkey = (salt_key, form, release_type)
    items = db.by_group.get(gkey, [])
    if not items:
        return {"count": 0, "items": [], "country": db.code, "currency": db.currency, "data_source": db.source_label}

    median_ppu = db.group_median.get(gkey, items[0]["price_per_unit"])
    base_ppu = ref_ppu if (ref_ppu and ref_ppu > 0) else median_ppu
    digits = 4 if db.currency == "USD" and median_ppu < 0.1 else (3 if db.currency == "USD" else 2)

    out = []
    for r in items[:limit]:
        ppu = r["price_per_unit"]
        outlier = False
        if len(items) >= 5 and median_ppu > 0:
            if ppu > median_ppu * 3.5 or ppu < median_ppu * 0.12:
                outlier = True
        sav_unit = round(base_ppu - ppu, digits)
        sav_pct = round(((base_ppu - ppu) / base_ppu) * 100, 1) if base_ppu > 0 else 0.0
        out.append({
            "brand_name": r["brand_name"],
            "manufacturer": r["manufacturer"],
            "pack_size": r["pack_size"],
            "pack_label": r["pack_label"],
            "mrp": r["mrp"],
            "price_per_unit": ppu,
            "savings_per_unit": sav_unit,
            "savings_pct": sav_pct,
            "outlier_verify_mrp": outlier,
            "otc_flag": r.get("otc_flag", ""),
        })

    return {
        "country": db.code,
        "currency": db.currency,
        "data_source": db.source_label,
        "salt_key": salt_key,
        "salt_display": items[0]["salt_display"],
        "form": form,
        "release_type": release_type,
        "total_matches": len(items),
        "median_price_per_unit": round(median_ppu, digits),
        "global_equivalents": get_global_info(salt_key),
        "items": out,
    }


def load_all_databases(in_path: Optional[Path] = None, us_path: Optional[Path] = None, au_path: Optional[Path] = None) -> None:
    DBS["IN"].load(in_path if in_path is not None else find_file("medicines_clean.csv"))
    DBS["US"].load(us_path if us_path is not None else find_file("us_medicines_clean.csv"))
    DBS["AU"].load(au_path if au_path is not None else find_file("au_medicines_clean.csv"))


@app.get("/")
def health():
    in_n = len(DBS["IN"].records)
    us_n = len(DBS["US"].records)
    au_n = len(DBS["AU"].records)
    return {
        "status": "ok" if (in_n + us_n + au_n) > 0 else "csv_missing",
        "medicines_loaded": in_n + us_n + au_n,
        "in_loaded": in_n,
        "us_loaded": us_n,
        "au_loaded": au_n,
        "unique_salt_groups": len(DBS["IN"].by_group) + len(DBS["US"].by_group) + len(DBS["AU"].by_group),
        "countries": [c for c, d in DBS.items() if d.records],
        "expected_folder": str(SCRIPT_DIR),
    }


@app.get("/api/search")
def search(
    q: str = Query(..., min_length=2),
    country: str = Query("IN"),
    limit: int = Query(12, ge=1, le=50),
):
    db = pick_db(country)
    indices = find_matching_indices(db, q, limit=limit)
    results = []
    for idx in indices:
        r = db.records[idx]
        gkey = (r["salt_key"], r["form"], r["release_type"])
        results.append({
            "brand_name": r["brand_name"],
            "salt_key": r["salt_key"],
            "salt_display": r["salt_display"],
            "form": r["form"],
            "release_type": r["release_type"],
            "manufacturer": r["manufacturer"],
            "pack_size": r["pack_size"],
            "pack_label": r["pack_label"],
            "mrp": r["mrp"],
            "price_per_unit": r["price_per_unit"],
            "currency": db.currency,
            "country": db.code,
            "substitute_count": len(db.by_group.get(gkey, [])),
        })
    return {
        "query": q,
        "country": db.code,
        "currency": db.currency,
        "normalized_query": normalize_query(q, keep_brand_for_in=(db.code == "IN")),
        "results": results,
    }


@app.get("/api/substitutes")
def substitutes(
    brand: Optional[str] = None,
    salt_key: Optional[str] = None,
    form: Optional[str] = None,
    release_type: Optional[str] = None,
    country: str = Query("IN"),
    limit: int = Query(40, ge=1, le=150),
):
    db = pick_db(country)
    ref_record = None
    if brand:
        hits = find_matching_indices(db, brand, limit=1)
        if not hits:
            raise HTTPException(status_code=404, detail=f"No medicine found matching '{brand}' in {db.code}")
        ref_record = db.records[hits[0]]
        salt_key = ref_record["salt_key"]
        form = ref_record["form"]
        release_type = ref_record["release_type"]

    if not (salt_key and form and release_type):
        raise HTTPException(status_code=400, detail="Provide either ?brand=... or ?salt_key=...&form=...&release_type=...")

    ref_ppu = ref_record["price_per_unit"] if ref_record else None
    data = format_substitutes(db, salt_key, form, release_type, ref_ppu=ref_ppu, limit=limit)
    if ref_record:
        data["reference"] = {
            "brand_name": ref_record["brand_name"],
            "manufacturer": ref_record["manufacturer"],
            "pack_label": ref_record["pack_label"],
            "mrp": ref_record["mrp"],
            "price_per_unit": ref_record["price_per_unit"],
        }
    return data


@app.on_event("startup")
def _startup():
    load_all_databases()


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8000, reload=False)