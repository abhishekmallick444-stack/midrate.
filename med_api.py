#!/usr/bin/env python3
"""
MedRate FastAPI Backend v5.1 — India (INR) · USA (USD) · Australia (AUD) · UK (GBP)

Supports plain .csv, .csv.gz, and .zip datasets automatically:
  - India:     medicines_clean.csv(.gz/.zip), in_medicines_clean.csv(.gz/.zip), or IN_CSV env var
  - USA:       us_medicines_clean.csv(.gz/.zip), us_nadac*.csv, or US_CSV env var
  - Australia: au_medicines_clean.csv(.gz/.zip), au_pbs*.csv, or AU_CSV env var
  - UK:        uk_nhs_medicines.csv(.gz/.zip), or UK_CSV env var

Run on Render:
  uvicorn med_api:app --host 0.0.0.0 --port $PORT
"""

from __future__ import annotations

import csv
import gzip
import io
import os
import re
import statistics
import zipfile
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from fastapi import FastAPI, Query
from fastapi.middleware.cors import CORSMiddleware

BASE_DIR = Path(__file__).resolve().parent

COUNTRY_META: Dict[str, Dict[str, str]] = {
    "IN": {"currency": "INR", "data_source": "India Retail MRP"},
    "US": {"currency": "USD", "data_source": "CMS Medicaid NADAC (Wholesale)"},
    "AU": {"currency": "AUD", "data_source": "Australia PBS (Avg Script Cost)"},
    "UK": {"currency": "GBP", "data_source": "UK NHSBSA Drug Tariff Part VIIIA"},
}

ALIASES: Dict[str, str] = {
    "acetaminophen": "paracetamol",
    "paracitamol": "paracetamol",
    "paracetmol": "paracetamol",
    "albuterol": "salbutamol",
    "epinephrine": "adrenaline",
    "furosemide": "frusemide",
    "lignocaine": "lidocaine",
    "dolo 650": "paracetamol 650",
    "calpol": "paracetamol",
    "crocin": "paracetamol",
    "tylenol": "paracetamol",
    "panadol": "paracetamol",
    "augmentin": "amoxicillin clavulanic",
    "pan 40": "pantoprazole 40",
    "glycomet": "metformin",
}

FORM_PATTERNS = [
    ("tablet", r"\b(?:tab|tabs|tablet|tablets)\b"),
    ("capsule", r"\b(?:cap|caps|capsule|capsules)\b"),
    ("syrup", r"\b(?:syrup|suspension|solution|drops|liquid|elixir)\b"),
    ("injection", r"\b(?:inj|injection|vial|ampoule|infusion|prefilled|pre-filled)\b"),
    ("cream", r"\b(?:cream|ointment|gel|lotion|paste)\b"),
    ("inhaler", r"\b(?:inhaler|inhalation|respules|rotacap|spray)\b"),
    ("sachet", r"\b(?:sachet|sachets|powder|granules)\b"),
]

RELEASE_PATTERNS = [
    ("er", r"\b(?:er|xr|xl|sr|cr|mr|pr|dr|retard|sustained|extended|modified-release|gastro-resistant|prolonged)\b"),
]


def norm_text(s: str) -> str:
    t = re.sub(r"[^a-z0-9.+/%\s]", " ", (s or "").lower())
    return re.sub(r"\s+", " ", t).strip()


def apply_aliases(q: str) -> str:
    t = norm_text(q)
    for src, dst in ALIASES.items():
        if src in t:
            t = t.replace(src, dst)
    return re.sub(r"\s+", " ", t).strip()


def detect_form(text: str) -> str:
    low = (text or "").lower()
    for form, pat in FORM_PATTERNS:
        if re.search(pat, low):
            return form
    return "medicine"


def detect_release(text: str) -> str:
    low = (text or "").lower()
    for rel, pat in RELEASE_PATTERNS:
        if re.search(pat, low):
            return rel
    return "ir"


def to_float(val: Any) -> Optional[float]:
    if val is None:
        return None
    s = re.sub(r"[₹$£A,\s]", "", str(val).strip())
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def parse_pack_units(pack_str: str) -> float:
    s = (pack_str or "").lower()
    m_mult = re.search(r"(\d+(?:\.\d+)?)\s*[x×]\s*(\d+(?:\.\d+)?)", s)
    if m_mult:
        return max(1.0, float(m_mult.group(1)) * float(m_mult.group(2)))
    m = re.search(r"(\d+(?:\.\d+)?)", s)
    if m:
        v = float(m.group(1))
        return v if v > 0 else 1.0
    return 1.0


def build_salt_key(raw_salt: str, brand_name: str = "") -> str:
    base = raw_salt.strip() if raw_salt and raw_salt.strip() else brand_name
    key = apply_aliases(base)
    key = re.sub(r"\b(?:tablets?|capsules?|syrup|suspension|solution|injection|cream|ointment|gel|oral|sugar free)\b", "", key)
    key = re.sub(r"\s+", " ", key).strip(" -/,")
    return key or norm_text(brand_name)


def pick_col(header_map: Dict[str, str], candidates: Tuple[str, ...]) -> Optional[str]:
    for c in candidates:
        if c in header_map:
            return header_map[c]
    for c in candidates:
        for norm_h, orig_h in header_map.items():
            if c in norm_h:
                return orig_h
    return None


def iter_candidate_dirs() -> List[Path]:
    dirs = [BASE_DIR]
    if (BASE_DIR / "data").exists():
        dirs.append(BASE_DIR / "data")
    return dirs


def find_dataset_file(
    env_var: str,
    exact_names: Tuple[str, ...],
    glob_patterns: Tuple[str, ...],
    exclude_paths: Iterable[Optional[Path]] = (),
    exclude_prefixes: Tuple[str, ...] = (),
) -> Optional[Path]:
    excluded = {p.resolve() for p in exclude_paths if p is not None}

    env_val = os.getenv(env_var, "").strip()
    if env_val:
        p = Path(env_val)
        if not p.is_absolute():
            p = BASE_DIR / p
        if p.exists():
            return p

    for name in exact_names:
        for folder in iter_candidate_dirs():
            p = folder / name
            if p.exists() and p.resolve() not in excluded:
                return p

    matches: List[Path] = []
    for pattern in glob_patterns:
        for folder in iter_candidate_dirs():
            for p in folder.glob(pattern):
                if not p.is_file():
                    continue
                if p.resolve() in excluded:
                    continue
                low_name = p.name.lower()
                if any(low_name.startswith(pref) for pref in exclude_prefixes):
                    continue
                matches.append(p)

    if matches:
        # Prefer the largest matching dataset file (avoids tiny helper CSVs)
        matches.sort(key=lambda x: x.stat().st_size, reverse=True)
        return matches[0]
    return None


def open_csv_text_stream(path: Path) -> io.TextIOBase:
    """Open plain .csv, .csv.gz, or the first .csv inside a .zip archive."""
    low = path.name.lower()
    if low.endswith(".gz"):
        return gzip.open(path, "rt", encoding="utf-8-sig", errors="replace", newline="")
    if low.endswith(".zip"):
        zf = zipfile.ZipFile(path, "r")
        csv_members = [m for m in zf.namelist() if m.lower().endswith(".csv") and not m.startswith("__MACOSX")]
        if not csv_members:
            zf.close()
            raise ValueError(f"No CSV file found inside {path.name}")
        raw_bytes = zf.read(csv_members[0])
        zf.close()
        return io.StringIO(raw_bytes.decode("utf-8-sig", errors="replace"))
    return path.open("r", encoding="utf-8-sig", errors="replace", newline="")


class CountryIndex:
    def __init__(self, code: str) -> None:
        self.code = code
        self.items: List[Dict[str, Any]] = []
        self.by_salt: Dict[str, List[Dict[str, Any]]] = defaultdict(list)

    def add(self, item: Dict[str, Any]) -> None:
        self.items.append(item)
        self.by_salt[item["salt_key"]].append(item)

    def finalize(self) -> None:
        for _, group in self.by_salt.items():
            group.sort(key=lambda x: (x["price_per_unit"], x["mrp"]))
            ppus = [x["price_per_unit"] for x in group if x["price_per_unit"] > 0]
            med = statistics.median(ppus) if ppus else 0.0
            for x in group:
                x["outlier_verify_mrp"] = bool(len(ppus) >= 4 and med > 0 and x["price_per_unit"] < med * 0.25)

    def search(self, query: str, limit: int = 8) -> List[Dict[str, Any]]:
        q_raw = norm_text(query)
        q_alias = apply_aliases(query)
        tokens = [t for t in q_alias.split() if len(t) >= 2]
        if not q_raw:
            return []

        scored: List[Tuple[int, float, Dict[str, Any]]] = []
        seen_brands = set()
        for it in self.items:
            bn = it["_brand_norm"]
            sn = it["_salt_norm"]
            score = 0
            if bn == q_raw or sn == q_alias:
                score = 100
            elif bn.startswith(q_raw) or sn.startswith(q_alias):
                score = 80
            elif q_raw in bn or q_alias in sn:
                score = 60
            elif tokens and all(tok in bn or tok in sn for tok in tokens):
                score = 45
            if score > 0:
                dedup_key = (it["brand_name"].lower(), it["salt_key"])
                if dedup_key in seen_brands:
                    continue
                seen_brands.add(dedup_key)
                scored.append((-score, it["price_per_unit"], it))

        scored.sort(key=lambda x: (x[0], x[1]))
        return [
            {
                "brand_name": it["brand_name"],
                "salt_display": it["salt_display"],
                "salt_key": it["salt_key"],
                "price_per_unit": it["price_per_unit"],
                "substitute_count": len(self.by_salt.get(it["salt_key"], [])),
            }
            for _, _, it in scored[:limit]
        ]

    def substitutes(self, brand_query: str, limit: int = 40) -> Optional[Dict[str, Any]]:
        q_raw = norm_text(brand_query)
        q_alias = apply_aliases(brand_query)
        raw_tokens = [t for t in q_raw.split() if len(t) >= 2 and t not in ("tablet", "tablets", "tab", "capsule", "cap", "syrup", "mg", "ml")]
        tokens = [t for t in q_alias.split() if len(t) >= 2]
        if not q_raw:
            return None

        ref_item: Optional[Dict[str, Any]] = None
        best_score = 0
        for it in self.items:
            bn = it["_brand_norm"]
            sn = it["_salt_norm"]
            sc = 0
            if bn == q_raw:
                sc = 140
            elif bn.startswith(q_raw):
                sc = 125
            elif raw_tokens and all(tok in bn for tok in raw_tokens):
                sc = 115
            elif q_raw in bn:
                sc = 105
            elif sn == q_alias:
                sc = 90
            elif sn.startswith(q_alias):
                sc = 80
            elif q_alias in sn:
                sc = 70
            elif tokens and all(tok in bn or tok in sn for tok in tokens):
                sc = 50
            if sc > best_score:
                best_score = sc
                ref_item = it
                if sc == 140:
                    break

        if not ref_item:
            return None

        salt_key = ref_item["salt_key"]
        group = list(self.by_salt.get(salt_key, [ref_item]))
        if len(group) == 1 and tokens:
            extra = [
                it
                for it in self.items
                if it["salt_key"] != salt_key and all(tok in it["_salt_norm"] for tok in tokens)
            ]
            if extra:
                group.extend(extra[: limit - 1])
                group.sort(key=lambda x: (x["price_per_unit"], x["mrp"]))

        ppus = [x["price_per_unit"] for x in group if x["price_per_unit"] > 0 and not x["outlier_verify_mrp"]]
        median_ppu = round(statistics.median(ppus), 4) if ppus else ref_item["price_per_unit"]
        ref_ppu = ref_item["price_per_unit"] if ref_item["price_per_unit"] > 0 else median_ppu

        serialized = []
        for it in group[:limit]:
            save_pct = round(((ref_ppu - it["price_per_unit"]) / ref_ppu) * 100) if ref_ppu > 0 else 0
            serialized.append(
                {
                    "brand_name": it["brand_name"],
                    "manufacturer": it["manufacturer"],
                    "pack_size": it["pack_size"],
                    "pack_label": it["pack_label"],
                    "mrp": it["mrp"],
                    "price_per_unit": it["price_per_unit"],
                    "savings_pct": save_pct,
                    "outlier_verify_mrp": it["outlier_verify_mrp"],
                }
            )

        meta = COUNTRY_META[self.code]
        return {
            "query": brand_query,
            "country": self.code,
            "currency": meta["currency"],
            "data_source": meta["data_source"],
            "salt_key": salt_key,
            "salt_display": ref_item["salt_display"],
            "matched_salt": ref_item["salt_display"],
            "form": ref_item["form"],
            "release_type": ref_item["release_type"],
            "median_price_per_unit": median_ppu,
            "total_matches": len(group),
            "reference": {
                "brand_name": ref_item["brand_name"],
                "manufacturer": ref_item["manufacturer"],
                "mrp": ref_item["mrp"],
                "price_per_unit": ref_item["price_per_unit"],
                "pack_label": ref_item["pack_label"],
            },
            "items": serialized,
            "alternatives": serialized,
        }


def load_country_csv(path: Optional[Path], country_code: str) -> CountryIndex:
    idx = CountryIndex(country_code)
    if not path or not path.exists():
        return idx

    with open_csv_text_stream(path) as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames:
            return idx
        hmap = {re.sub(r"\s+", " ", (h or "").strip().lower()): h for h in reader.fieldnames}

        col_brand = pick_col(hmap, ("brand_name", "medicine", "drug_name", "ndc description", "name", "product"))
        col_salt = pick_col(hmap, ("salt_name", "salt_display", "salt_key", "active_ingredient", "short_composition1", "generic"))
        col_salt2 = pick_col(hmap, ("short_composition2",))
        col_mfg = pick_col(hmap, ("manufacturer", "manufacturer_name", "category", "company", "supplier"))
        col_pack = pick_col(hmap, ("pack_label", "pack_size_label", "pack_size", "quantity", "max_qty", "pricing unit"))
        col_mrp = pick_col(hmap, ("price_gbp", "mrp", "price", "avg_price", "average_price", "basic price", "price(₹)"))
        col_ppu = pick_col(hmap, ("price_per_unit", "nadac per unit", "unit_price", "ppu"))
        col_form = pick_col(hmap, ("form", "dosage_form"))
        col_rel = pick_col(hmap, ("release_type",))

        for row in reader:
            brand = (row.get(col_brand) or "").strip() if col_brand else ""
            if not brand:
                continue

            salt_parts = []
            if col_salt and row.get(col_salt):
                salt_parts.append(str(row[col_salt]).strip())
            if col_salt2 and row.get(col_salt2):
                s2 = str(row[col_salt2]).strip()
                if s2:
                    salt_parts.append(s2)
            salt_display = " + ".join(salt_parts) if salt_parts else brand
            salt_key = build_salt_key(salt_display, brand)

            pack_label = (row.get(col_pack) or "").strip() if col_pack else "1 unit"
            pack_units = parse_pack_units(pack_label)

            mrp = to_float(row.get(col_mrp)) if col_mrp else None
            ppu = to_float(row.get(col_ppu)) if col_ppu else None

            if ppu is None and mrp is not None and mrp > 0:
                ppu = round(mrp / pack_units, 4)
            if mrp is None and ppu is not None and ppu > 0:
                mrp = round(ppu * pack_units, 2)
            if not ppu or ppu <= 0 or not mrp or mrp <= 0:
                continue

            mfg = (row.get(col_mfg) or "").strip() if col_mfg else COUNTRY_META[country_code]["data_source"]
            form = ((row.get(col_form) or "").strip().lower() if col_form else "") or detect_form(brand)
            rel = ((row.get(col_rel) or "").strip().lower() if col_rel else "") or detect_release(brand)

            idx.add(
                {
                    "brand_name": brand,
                    "salt_display": salt_display,
                    "salt_key": salt_key,
                    "manufacturer": mfg or COUNTRY_META[country_code]["data_source"],
                    "pack_size": int(pack_units) if pack_units.is_integer() else pack_units,
                    "pack_label": pack_label or str(pack_units),
                    "mrp": round(mrp, 2),
                    "price_per_unit": round(ppu, 4),
                    "form": form,
                    "release_type": rel,
                    "outlier_verify_mrp": False,
                    "_brand_norm": apply_aliases(brand),
                    "_salt_norm": apply_aliases(salt_display),
                }
            )

    idx.finalize()
    return idx


# Discover US, AU, UK first so IN never accidentally picks up another country's file
US_FILE = find_dataset_file(
    "US_CSV",
    ("us_medicines_clean.csv", "us_medicines_clean.csv.gz", "us_medicines_clean.zip", "us_nadac_clean.csv", "us_nadac.csv"),
    ("us_*.csv", "us_*.csv.gz", "us_*.zip", "*nadac*.csv", "*nadac*.csv.gz"),
)
AU_FILE = find_dataset_file(
    "AU_CSV",
    ("au_medicines_clean.csv", "au_medicines_clean.csv.gz", "au_medicines_clean.zip", "au_pbs_clean.csv", "au_pbs.csv"),
    ("au_*.csv", "au_*.csv.gz", "au_*.zip", "*pbs*.csv", "*pbs*.csv.gz"),
    exclude_paths=(US_FILE,),
)
UK_FILE = find_dataset_file(
    "UK_CSV",
    ("uk_nhs_medicines.csv", "uk_nhs_medicines.csv.gz", "uk_nhs_medicines.zip", "uk_medicines_clean.csv"),
    ("uk_*.csv", "uk_*.csv.gz", "uk_*.zip"),
    exclude_paths=(US_FILE, AU_FILE),
)
IN_FILE = find_dataset_file(
    "IN_CSV",
    (
        "medicines_clean.csv",
        "medicines_clean.csv.gz",
        "medicines_clean.zip",
        "medicines_clean.csv.zip",
        "in_medicines_clean.csv",
        "in_medicines_clean.csv.gz",
        "in_medicines_clean.zip",
        "in_medicines.csv",
        "A_Z_medicines_dataset_of_India.csv",
        "A_Z_medicines_dataset_of_India.csv.gz",
        "A_Z_medicines_dataset_of_India.zip",
    ),
    ("*.csv", "*.csv.gz", "*.zip"),
    exclude_paths=(US_FILE, AU_FILE, UK_FILE),
    exclude_prefixes=("us_", "au_", "uk_", "part viiia", "med_api", "medrate_website"),
)

INDEXES: Dict[str, CountryIndex] = {
    "IN": load_country_csv(IN_FILE, "IN"),
    "US": load_country_csv(US_FILE, "US"),
    "AU": load_country_csv(AU_FILE, "AU"),
    "UK": load_country_csv(UK_FILE, "UK"),
}

app = FastAPI(title="MedRate API", version="5.1")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/")
def health() -> Dict[str, Any]:
    in_n = len(INDEXES["IN"].items)
    us_n = len(INDEXES["US"].items)
    au_n = len(INDEXES["AU"].items)
    uk_n = len(INDEXES["UK"].items)
    return {
        "status": "ok",
        "version": "5.1",
        "medicines_loaded": in_n + us_n + au_n + uk_n,
        "in_loaded": in_n,
        "us_loaded": us_n,
        "au_loaded": au_n,
        "uk_loaded": uk_n,
        "salt_groups": sum(len(idx.by_salt) for idx in INDEXES.values()),
        "expected_folder": str(BASE_DIR),
        "sources": {
            "IN": IN_FILE.name if IN_FILE else None,
            "US": US_FILE.name if US_FILE else None,
            "AU": AU_FILE.name if AU_FILE else None,
            "UK": UK_FILE.name if UK_FILE else None,
        },
        "available_data_files": sorted(
            p.name for d in iter_candidate_dirs() for p in d.iterdir()
            if p.is_file() and p.name.lower().endswith((".csv", ".gz", ".zip"))
        ),
    }


@app.get("/api/search")
def api_search(
    q: str = Query(..., min_length=1),
    country: str = Query("IN"),
    limit: int = Query(8, ge=1, le=50),
) -> Dict[str, Any]:
    cc = country.upper()
    if cc not in INDEXES or not INDEXES[cc].items:
        cc = "IN"
    return {
        "query": q,
        "country": cc,
        "currency": COUNTRY_META[cc]["currency"],
        "results": INDEXES[cc].search(q, limit=limit),
    }


@app.get("/api/substitutes")
def api_substitutes(
    brand: str = Query(..., min_length=1),
    country: str = Query("IN"),
    limit: int = Query(40, ge=1, le=100),
) -> Dict[str, Any]:
    cc = country.upper()
    if cc not in INDEXES or not INDEXES[cc].items:
        cc = "IN"
    res = INDEXES[cc].substitutes(brand, limit=limit)
    if not res:
        return {
            "query": brand,
            "country": cc,
            "currency": COUNTRY_META[cc]["currency"],
            "data_source": COUNTRY_META[cc]["data_source"],
            "salt_key": "",
            "salt_display": brand,
            "matched_salt": brand,
            "form": "medicine",
            "release_type": "ir",
            "median_price_per_unit": 0,
            "total_matches": 0,
            "reference": None,
            "items": [],
            "alternatives": [],
        }
    return res