#!/usr/bin/env python3
"""
Auto24.ee Polite Academic Web Scraper & Data Normalizer (v3)
============================================================

Extracts used vehicle specifications from Auto24.ee and maps them to a standardized
tabular schema compatible with the eBay Kleinanzeigen used cars dataset.

Key v3 Upgrades:
1. Damage / Accident History (`damaged`) & Detail Backfilling (`--backfill-details`):
   - `parse_search_row()` no longer hardcodes `damaged = False` unconditionally; it detects
     card-level damage markers ("avariiline"/"avarii") as `True` and leaves unverified cards
     as `None` (`pd.NA`) until detail-page enrichment confirms `True` or `False`.
   - `enrich_from_detail_html()` populates `damaged`, `month`, `mileage_km`, `power_kw`,
     `power_ps`, `engine_liters`, `trim`, `vat_included`, `category`, and `body_type`.
   - `--backfill-details` enriches existing dataset rows missing detail-page attributes.
2. Engine Displacement (`engine_liters`) & Trim / Equipment Text (`trim`):
   - Extracts numeric displacement in liters (`2.0`, `3.0`, `4.4`) from `span.engine` or
     detail-page `cm³` specifications instead of discarding everything except kW.
   - Extracts trim/edition keywords (`span.model-trim`, e.g., `AMG`, `M-Sport`, `Autobiography`,
     `Luxury Plus`, `GT`, `Long`, `Cross Country`) plus engine badges (`M-HEV`, `PHEV`, `V8`, `kWh`).
3. VAT Flag (`vat_included`) & Price Parsing (`parse_price_and_vat`):
   - Distinguishes VAT-included (`sisaldab KM`) vs. VAT-excluded (`käibemaksuta`, `+ KM`,
     `lisandub KM`) prices and optionally normalizes net prices to VAT-included (22% Estonian VAT).
4. True SUV vs. Wagon Separation (`category` & `body_type`):
   - Stores Auto24 vehicle `category` (`passenger` a=100, `suv` a=109, `commercial` a=101).
   - Overrides `body_type = "suv"` when scraped from `a=109`, when detail page reports
     `Liik: maastur`, or when `(make, model)` matches known SUV model lines (Range Rover,
     Macan, X5, G 350, Q7, XC90, RAV4, CR-V, Tiguan, Kodiaq, etc.) that Auto24 search cards
     otherwise label as `universaal` (`wagon`).
   - Provides `--repair-csv` to retroactively fix SUV `body_type` and unverified `damaged` flags
     on existing CSV/Parquet snapshots.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import random
import re
import sys
import time
from typing import Any, Iterable
from urllib.parse import urljoin

from bs4 import BeautifulSoup, Tag
from curl_cffi import requests as cffi_requests
import pandas as pd
from tenacity import (
    before_sleep_log,
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_random_exponential,
)

# ---------------------------------------------------------------------------
# Logging Configuration
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("auto24_scraper")

# ---------------------------------------------------------------------------
# Constants, Categories & Decoupled DOM Selectors
# ---------------------------------------------------------------------------
BASE_URL = "https://www.auto24.ee"
SEARCH_PATH = "/kasutatud/nimekiri.php"
ITEMS_PER_PAGE = 50
KW_TO_PS_FACTOR = 1.35962
ESTONIAN_VAT_RATE = 0.22

# Auto24 category parameter (`a=<code>`) mapping
CATEGORY_CODES: dict[str, int] = {
    "passenger": 100,      # Sõiduautod (Passenger cars)
    "suv": 109,            # Maasturid (SUVs)
    "commercial": 101,     # Kaubikud (Commercial vans)
    "all_cars": 100109,    # Sõiduautod + Maasturid combined
}


@dataclass(frozen=True)
class Selectors:
    """Decoupled CSS selectors for Auto24.ee search and detail pages."""

    # Search list page (`/kasutatud/nimekiri.php`)
    result_row: str = "div.result-row"
    main_link: str = "a.main"
    row_link: str = "a.row-link, a.small-image"
    model_span: str = "span.model"
    engine_span: str = "span.engine"
    trim_span: str = "span.model-trim, .title .model-trim"
    price_span: str = ".finance .price, .pv .price"
    finance_block: str = ".finance, .pv"
    year_span: str = ".extra span.year, .tbl-columns span.year"
    mileage_span: str = ".extra span.mileage"
    fuel_span: str = ".extra span.fuel"
    fuel_short_span: str = ".extra span.fuel_short_icon, .tbl-columns span.fuel_short_icon"
    transmission_span: str = ".extra span.transmission"
    transmission_short_span: str = (
        ".extra span.transmission_short_icon, .tbl-columns span.transmission_short_icon"
    )
    bodytype_span: str = ".extra span.bodytype"
    drivetrain_span: str = ".extra span.drive"
    paginator_counter: str = ".paginator .page-cntr"
    next_page_link: str = ".paginator__next a[rel='next'], a[rel='next']"

    # Vehicle detail page (`/soidukid/<id>`)
    detail_table_rows: str = "table.main-data tr, .main-data tr"
    detail_label: str = "td.label, .label"
    detail_value: str = "td.field .value, td.value, .value, td.field"
    detail_title: str = "h1, .v-title"
    detail_other_info: str = ".other-info, .accident-info, .vehicle-condition"


SELECTORS = Selectors()

# ---------------------------------------------------------------------------
# Estonian -> Standardized English Translation Maps (eBay Kleinanzeigen aligned)
# ---------------------------------------------------------------------------
FUEL_MAP: list[tuple[str, str]] = [
    ("pistikhübriid", "plug_in_hybrid"),
    ("hübriid", "hybrid"),
    ("elekter", "electric"),
    ("bensiin", "petrol"),
    ("diisel", "diesel"),
    ("cng", "cng"),
    ("maagaas", "cng"),
    ("lpg", "lpg"),
    ("vedelgaas", "lpg"),
    ("gaas", "lpg"),
    ("vesinik", "hydrogen"),
    ("etanool", "other"),
]

FUEL_SHORT_MAP: dict[str, str] = {
    "b": "petrol",
    "d": "diesel",
    "e": "electric",
    "h": "hybrid",
    "h/b": "hybrid",
    "h/d": "hybrid",
    "ph": "plug_in_hybrid",
    "g": "cng",
}

TRANSMISSION_MAP: list[tuple[str, str]] = [
    ("poolautomaat", "semi_automatic"),
    ("automaat", "automatic"),
    ("manuaal", "manual"),
]

TRANSMISSION_SHORT_MAP: dict[str, str] = {
    "a": "automatic",
    "m": "manual",
    "p": "semi_automatic",
}

BODY_TYPE_MAP: list[tuple[str, str]] = [
    ("mahtuniversaal", "minivan"),
    ("universaal", "wagon"),
    ("luukpära", "hatchback"),
    ("sedaan", "sedan"),
    ("kabriolett", "cabrio"),
    ("kupee", "coupe"),
    ("maastur", "suv"),
    ("pikap", "pickup"),
    ("kaubik", "van"),
    ("väikebuss", "bus"),
    ("limusiin", "sedan"),
    ("targa", "cabrio"),
]

DRIVETRAIN_MAP: list[tuple[str, str]] = [
    ("nelikvedu", "awd"),
    ("esivedu", "fwd"),
    ("tagavedu", "rwd"),
]

# Known SUV makes and model patterns that Auto24 search cards label as `universaal` (wagon)
ALWAYS_SUV_MAKES: set[str] = {"Jeep", "Land Rover"}

KNOWN_SUV_MODEL_PATTERNS: list[tuple[str | None, re.Pattern[str]]] = [
    ("BMW", re.compile(r"^(?:X[1-7](?:\b|M|\d|[a-z])|iX[123]?\b|XM\b)", re.IGNORECASE)),
    ("Audi", re.compile(r"^(?:Q[2-8](?:\b|\d|[a-z])|SQ[2-8]\b|RS\s*Q[38]\b|e-tron\b)", re.IGNORECASE)),
    (
        "Mercedes-Benz",
        re.compile(
            r"^(?:GL[ABCEKS](?:\b|\d)|GL\s*\d|ML\s*\d|M\s*\d|G\s*\d{2,3}\b|G\s*63\b|G\s*55\b|G\s*400\b|G\s*350\b|G\s*500\b|G-klass\b|EQ[BCEQS]\s*SUV\b|EQC(?:\b|\d)|EQB(?:\b|\d))",
            re.IGNORECASE,
        ),
    ),
    ("Volvo", re.compile(r"^(?:XC\s*(?:40|60|70|90)\b|EX\s*(?:30|40|90)\b|EC\s*40\b)", re.IGNORECASE)),
    (
        "Volkswagen",
        re.compile(
            r"^(?:Tiguan\b|Touareg\b|T-Roc\b|T-Cross\b|Taigo\b|ID\.\s*[45]\b|Atlas\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "Toyota",
        re.compile(
            r"^(?:RAV\s*4\b|Land\s*Cruiser\b|C-HR\b|Highlander\b|Yaris\s*Cross\b|Corolla\s*Cross\b|bZ4X\b|4Runner\b|FJ\s*Cruiser\b)",
            re.IGNORECASE,
        ),
    ),
    ("Porsche", re.compile(r"^(?:Macan\b|Cayenne\b)", re.IGNORECASE)),
    ("Skoda", re.compile(r"^(?:Kodiaq\b|Karoq\b|Kamiq\b|Enyaq\b|Yeti\b)", re.IGNORECASE)),
    ("Honda", re.compile(r"^(?:CR-V\b|HR-V\b|ZR-V\b|e:Ny1\b|Pilot\b)", re.IGNORECASE)),
    (
        "Kia",
        re.compile(r"^(?:Sportage\b|Sorento\b|Niro\b|Stonic\b|XCeed\b|EV6\b|EV9\b|Telluride\b)", re.IGNORECASE),
    ),
    (
        "Hyundai",
        re.compile(r"^(?:Tucson\b|Santa\s*Fe\b|Kona\b|Bayon\b|Ioniq\s*5\b|ix35\b|Terracan\b)", re.IGNORECASE),
    ),
    ("Mazda", re.compile(r"^(?:CX-(?:3|30|5|60|7|80|9)\b|MX-30\b)", re.IGNORECASE)),
    (
        "Nissan",
        re.compile(r"^(?:Qashqai\b|X-Trail\b|Juke\b|Murano\b|Pathfinder\b|Ariya\b|Patrol\b|Terrano\b)", re.IGNORECASE),
    ),
    (
        "Ford",
        re.compile(r"^(?:Kuga\b|Puma\b|Explorer\b|Edge\b|EcoSport\b|Bronco\b|Mustang\s*Mach-E\b)", re.IGNORECASE),
    ),
    ("Subaru", re.compile(r"^(?:Forester\b|XV\b|Crosstrek\b|Solterra\b|Tribeca\b)", re.IGNORECASE)),
    ("Lexus", re.compile(r"^(?:RX\b|NX\b|UX\b|RZ\b|GX\b|LX\b)", re.IGNORECASE)),
    (
        "Mitsubishi",
        re.compile(r"^(?:Outlander\b|ASX\b|Eclipse\s*Cross\b|Pajero\b)", re.IGNORECASE),
    ),
    ("Peugeot", re.compile(r"^(?:2008\b|3008\b|4008\b|5008\b|e-2008\b|e-3008\b|e-5008\b)", re.IGNORECASE)),
    (
        "Renault",
        re.compile(r"^(?:Captur\b|Kadjar\b|Koleos\b|Austral\b|Arkana\b|Symbioz\b|Rafale\b)", re.IGNORECASE),
    ),
    ("Citroen", re.compile(r"^(?:C3\s*Aircross\b|C4\s*Cactus\b|C5\s*Aircross\b)", re.IGNORECASE)),
    ("Dacia", re.compile(r"^(?:Duster\b|Bigster\b)", re.IGNORECASE)),
    ("Suzuki", re.compile(r"^(?:Vitara\b|Grand\s*Vitara\b|S-Cross\b|SX4\b|Jimny\b)", re.IGNORECASE)),
    ("Cupra", re.compile(r"^(?:Formentor\b|Ateca\b|Terramar\b|Tavascan\b)", re.IGNORECASE)),
    ("Seat", re.compile(r"^(?:Arona\b|Ateca\b|Tarraco\b)", re.IGNORECASE)),
    ("Alfa Romeo", re.compile(r"^(?:Stelvio\b|Tonale\b|Junior\b)", re.IGNORECASE)),
    ("Jaguar", re.compile(r"^(?:F-Pace\b|E-Pace\b|I-Pace\b)", re.IGNORECASE)),
    ("Maserati", re.compile(r"^(?:Levante\b|Grecale\b)", re.IGNORECASE)),
    ("Bentley", re.compile(r"^(?:Bentayga\b)", re.IGNORECASE)),
    ("Lamborghini", re.compile(r"^(?:Urus\b)", re.IGNORECASE)),
    ("Rolls-Royce", re.compile(r"^(?:Cullinan\b)", re.IGNORECASE)),
    ("Aston Martin", re.compile(r"^(?:DBX\b)", re.IGNORECASE)),
    ("Cadillac", re.compile(r"^(?:Escalade\b|XT[456]\b|SRX\b|Lyriq\b)", re.IGNORECASE)),
    ("Chevrolet", re.compile(r"^(?:Tahoe\b|Suburban\b|Captiva\b|TrailBlazer\b|Equinox\b|Traverse\b)", re.IGNORECASE)),
    ("Dodge", re.compile(r"^(?:Durango\b|Journey\b|Nitro\b)", re.IGNORECASE)),
    ("Tesla", re.compile(r"^(?:Model\s*[XY]\b)", re.IGNORECASE)),
]

# Schema column ordering and pandas nullable dtypes
SCHEMA_DTYPES: dict[str, str] = {
    "listing_id": "string",
    "category": "string",
    "make": "string",
    "model": "string",
    "trim": "string",
    "year": "Int64",
    "month": "Int64",
    "price_eur": "Float64",
    "latest_price_eur": "Float64",
    "vat_included": "boolean",
    "mileage_km": "Int64",
    "engine_liters": "Float64",
    "power_kw": "Float64",
    "power_ps": "Float64",
    "fuel_type": "string",
    "transmission": "string",
    "body_type": "string",
    "drivetrain": "string",
    "damaged": "boolean",
    "scraped_at": "string",
    "is_sold": "boolean",
    "sold_checked_at": "string",
    "sold_at": "string",
}


@dataclass
class VehicleRecord:
    """Normalized vehicle listing aligned with the eBay Kleinanzeigen dataset schema."""

    listing_id: str
    category: str | None = "passenger"
    make: str | None = None
    model: str | None = None
    trim: str | None = None
    year: int | None = None
    month: int | None = None
    price_eur: float | None = None
    latest_price_eur: float | None = None
    vat_included: bool | None = True
    mileage_km: int | None = None
    engine_liters: float | None = None
    power_kw: float | None = None
    power_ps: float | None = None
    fuel_type: str | None = None
    transmission: str | None = None
    body_type: str | None = None
    drivetrain: str | None = None
    damaged: bool | None = None
    scraped_at: str = ""
    is_sold: bool | None = False
    sold_checked_at: str | None = None
    sold_at: str | None = None


# ---------------------------------------------------------------------------
# Pure Normalization & Parsing Functions
# ---------------------------------------------------------------------------
def clean_whitespace(text: str | None) -> str:
    """Collapse standard and non-breaking spaces into single spaces."""
    if not text:
        return ""
    return re.sub(r"[\s\xa0\u202f]+", " ", text).strip()


def extract_listing_id(href: str | None) -> str | None:
    """
    Extract unique numeric/alphanumeric listing ID from Auto24 URL paths.
    Examples:
      '/soidukid/4364079' -> '4364079'
      '/kasutatud/auto.php?id=4364079' -> '4364079'
    """
    if not href:
        return None
    match = re.search(r"(?:/soidukid/|id=)(\d+)", href)
    return match.group(1) if match else None


def parse_price_and_vat(
    raw_price: str | None,
    normalize_vat: bool = False,
    vat_rate: float = ESTONIAN_VAT_RATE,
) -> tuple[float | None, bool | None]:
    """
    Parse Estonian price string and detect whether VAT (käibemaks) is included.
    Returns `(price_eur, vat_included)`:
    - `vat_included = False` when markers like 'käibemaksuta', 'lisandub KM', '+ KM',
      '+KM', 'ilma KM', '0% KM', or 'neto' are present.
    - `vat_included = True` when 'sisaldab KM' or standard consumer price is shown.
    - When `normalize_vat=True` and `vat_included is False`, multiplies net price by
      `(1 + vat_rate)` so all prices are comparable on a VAT-included basis.
    """
    cleaned = clean_whitespace(raw_price)
    if not cleaned:
        return None, None

    lower = cleaned.lower()
    vat_excluded_markers = (
        "käibemaksuta",
        "ei sisalda käibemaksu",
        "lisandub km",
        "lisandub käibemaks",
        "+ km",
        "+km",
        "ilma km",
        "ilma käibemaksuta",
        "netohind",
    )
    vat_included_markers = (
        "sisaldab km",
        "sis. km",
        "sis km",
        "koos km",
        "koos käibemaksuga",
        "km 22%",
        "km 20%",
        "km 24%",
    )

    if any(m in lower for m in vat_excluded_markers):
        vat_included: bool | None = False
    elif any(m in lower for m in vat_included_markers):
        vat_included = True
    else:
        vat_included = True

    # Strip percentage tokens like "22%" or "20%" before extracting price number
    without_pct = re.sub(r"\b\d+(?:[.,]\d+)?\s*%", "", cleaned)
    compact = re.sub(r"(?<=\d)\s+(?=\d)", "", without_pct)
    match = re.search(r"(\d+(?:[.,]\d+)?)", compact)
    if not match:
        return None, None
    val = float(match.group(1).replace(",", "."))
    if val <= 0:
        return None, None

    if normalize_vat and vat_included is False:
        val = round(val * (1.0 + vat_rate), 2)

    return val, vat_included


def parse_price_eur(raw_price: str | None, normalize_vat: bool = False) -> float | None:
    """
    Parse Estonian price strings into float EUR.
    Examples:
      '27 800 €' -> 27800.0
      '12\xa0500\xa0EUR (sisaldab KM 22%)' -> 12500.0
    """
    price, _ = parse_price_and_vat(raw_price, normalize_vat=normalize_vat)
    return price


def parse_mileage_km(raw_mileage: str | None, year: int | None = None) -> int | None:
    """
    Parse Estonian odometer strings into integer kilometers, correcting obvious unit typos
    on older vehicles when `year` is provided.
    Examples:
      '89 271 km' -> 89271
      '180\xa0000\xa0km' -> 180000
      '285 km' (with year=2016) -> 285000
      '1 km' (with year=2016) -> None (placeholder)
    """
    cleaned = clean_whitespace(raw_mileage)
    if not cleaned:
        return None
    compact = re.sub(r"(?<=\d)\s+(?=\d)", "", cleaned)
    match = re.search(r"(\d+)", compact)
    if not match:
        return None
    val = int(match.group(1))
    return normalize_mileage_km(val, year)


def normalize_mileage_km(mileage_km: int | None, year: int | None = None) -> int | None:
    """
    Clean suspiciously low odometer values on older vehicles (e.g. year <= 2023):
    - `mileage_km <= 0`: None
    - `1 <= mileage_km < 50` on a vehicle 3+ years old (`year <= 2023`): placeholder -> None
    - `50 <= mileage_km < 1000` on a vehicle 3+ years old (`year <= 2023`): seller typed
      thousands (e.g. '285' for 285,000 km) -> `mileage_km * 1000`.
    """
    if mileage_km is None or mileage_km <= 0:
        return None
    if year is not None and year <= 2023:
        if mileage_km < 50:
            return None
        if mileage_km < 1000:
            return mileage_km * 1000
    return mileage_km


def parse_registration_date(raw_date: str | None) -> tuple[int | None, int | None]:
    """
    Parse initial registration string into (year, month).
    Examples:
      '06/2019' -> (2019, 6)
      '2019'    -> (2019, None)
    """
    cleaned = clean_whitespace(raw_date)
    if not cleaned:
        return None, None
    mm_yyyy = re.search(r"\b(0?[1-9]|1[0-2])\s*/\s*((?:19|20)\d{2})\b", cleaned)
    if mm_yyyy:
        return int(mm_yyyy.group(2)), int(mm_yyyy.group(1))
    yyyy = re.search(r"\b((?:19|20)\d{2})\b", cleaned)
    if yyyy:
        return int(yyyy.group(1)), None
    return None, None


def parse_power_kw_and_ps(raw_engine: str | None) -> tuple[float | None, float | None]:
    """
    Extract engine power in kW (or convert from PS/hj if only horsepower is given)
    and compute metric horsepower (PS).
    Examples:
      '2.0 129kW' -> (129.0, 175.4)
      '3.0 R6 (210 kW)' -> (210.0, 285.5)
    """
    cleaned = clean_whitespace(raw_engine)
    if not cleaned:
        return None, None
    match = re.search(r"(\d+(?:[.,]\d+)?)\s*kW\b", cleaned, flags=re.IGNORECASE)
    if match:
        kw = float(match.group(1).replace(",", "."))
        if kw > 0:
            return kw, round(kw * KW_TO_PS_FACTOR, 1)

    # Fallback if only hj / PS / hp is present
    hp_match = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:hj|ps|hp)\b", cleaned, flags=re.IGNORECASE)
    if hp_match:
        ps = float(hp_match.group(1).replace(",", "."))
        if ps > 0:
            return round(ps / KW_TO_PS_FACTOR, 1), round(ps, 1)

    return None, None


def parse_engine_displacement_l(raw_engine: str | None) -> float | None:
    """
    Extract engine displacement in liters from Auto24 engine strings or detail-page cm³.
    Examples:
      '2.0 129kW' -> 2.0
      '3.0 V6 TDI 210kW' -> 3.0
      '4,4 V8 460 kW' -> 4.4
      '2993 cm³ (210 kW)' -> 3.0
      '1968 cm3' -> 2.0
    """
    cleaned = clean_whitespace(raw_engine)
    if not cleaned:
        return None

    # 1. Check for cubic centimeters (`cm³` or `cm3` or `ccm`)
    cc_match = re.search(r"\b(\d{3,4})\s*(?:cm³|cm3|ccm)\b", cleaned, flags=re.IGNORECASE)
    if cc_match:
        cc = int(cc_match.group(1))
        if 400 <= cc <= 9000:
            return round(cc / 1000.0, 1)

    # 2. Remove kW, kWh, hj, PS tokens first so e.g. '77.4 kWh' is not mistaken for liters
    stripped = re.sub(
        r"\d+(?:[.,]\d+)?\s*(?:kWh|kW|hj|ps|hp|Nm)\b",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )

    # 3. Match decimal liter format like '2.0', '3.0', '4.4', '1.5'
    liter_match = re.search(r"(?:^|\s)(\d[.,]\d)(?:\b|\s|L|l)", stripped)
    if liter_match:
        liters = float(liter_match.group(1).replace(",", "."))
        if 0.4 <= liters <= 9.0:
            return round(liters, 1)

    return None


def parse_trim_and_engine_tags(raw_trim: str | None, raw_engine: str | None) -> str | None:
    """
    Combine model trim text (`span.model-trim`, e.g., 'AMG Line', 'M-Sport', 'Autobiography',
    'Luxury Plus', 'Cross Country', 'GT', 'Long') with non-displacement/non-kW descriptors
    from `span.engine` (e.g., 'V8', 'M-HEV', 'PHEV', '77kWh', 'BiTurbo').
    """
    parts: list[str] = []
    trim_clean = clean_whitespace(raw_trim)
    if trim_clean:
        parts.append(trim_clean)

    engine_clean = clean_whitespace(raw_engine)
    if engine_clean:
        # Remove standard power tokens (129kW) and decimal liter tokens (2.0) and cm³ tokens
        rem = re.sub(r"\b\d+(?:[.,]\d+)?\s*(?:kW|hj|ps|hp)\b", "", engine_clean, flags=re.IGNORECASE)
        rem = re.sub(r"\b\d{3,4}\s*(?:cm³|cm3|ccm)\b", "", rem, flags=re.IGNORECASE)
        rem = re.sub(r"(?:^|\s)\d[.,]\d(?:\b|\s)", " ", rem)
        rem = re.sub(r"[()]", " ", rem)
        rem = clean_whitespace(rem)
        if rem and rem.lower() not in trim_clean.lower():
            parts.append(rem)

    combined = clean_whitespace(" ".join(parts))
    return combined if combined else None


def normalize_fuel_type(raw_fuel: str | None, raw_short: str | None = None) -> str | None:
    """Translate Estonian fuel description into standardized English category."""
    cleaned = clean_whitespace(raw_fuel).lower()
    if cleaned:
        for est_term, eng_term in FUEL_MAP:
            if est_term in cleaned:
                return eng_term
        return "other"
    short_clean = clean_whitespace(raw_short).lower()
    if short_clean and short_clean in FUEL_SHORT_MAP:
        return FUEL_SHORT_MAP[short_clean]
    return None


def normalize_transmission(
    raw_transmission: str | None, raw_short: str | None = None
) -> str | None:
    """Translate Estonian gearbox description into standardized English category."""
    cleaned = clean_whitespace(raw_transmission).lower()
    if cleaned:
        for est_term, eng_term in TRANSMISSION_MAP:
            if est_term in cleaned:
                return eng_term
    short_clean = clean_whitespace(raw_short).lower()
    if short_clean and short_clean in TRANSMISSION_SHORT_MAP:
        return TRANSMISSION_SHORT_MAP[short_clean]
    return None


VALID_ENGLISH_BODY_TYPES: set[str] = {
    "minivan",
    "wagon",
    "hatchback",
    "sedan",
    "cabrio",
    "coupe",
    "suv",
    "pickup",
    "van",
    "bus",
    "other",
}


def normalize_body_type(raw_body: str | None) -> str | None:
    """Translate Estonian body type into standardized English category (or preserve English)."""
    cleaned = clean_whitespace(raw_body).lower()
    if not cleaned:
        return None
    if cleaned in VALID_ENGLISH_BODY_TYPES:
        return cleaned
    for est_term, eng_term in BODY_TYPE_MAP:
        if est_term in cleaned:
            return eng_term
    return "other"


def is_known_suv_model(make: str | None, model: str | None, trim: str | None = None) -> bool:
    """
    Return True if `(make, model)` belongs to a true SUV / crossover model line that
    Auto24 search cards commonly mislabel as `universaal` (`wagon`).
    """
    if not make:
        return False
    norm_make = normalize_make(make) or ""
    if norm_make in ALWAYS_SUV_MAKES:
        return True
    model_str = clean_whitespace(model)
    if not model_str:
        return False

    for target_make, pattern in KNOWN_SUV_MODEL_PATTERNS:
        if target_make == norm_make and pattern.search(model_str):
            return True

    # Also check explicit SUV/Allroad/Cross Country crossover markers if labeled wagon
    combined = f"{model_str} {clean_whitespace(trim)}".lower()
    if "suv" in combined.split():
        return True
    return False


def resolve_category_and_body_type(
    raw_body: str | None,
    category: str | None = None,
    liik: str | None = None,
    make: str | None = None,
    model: str | None = None,
    trim: str | None = None,
) -> tuple[str, str | None]:
    """
    Resolve standardized `(category, body_type)` by combining:
    1. Auto24 search category (`a=109` -> `suv`, `a=101` -> `commercial`, `a=100` -> `passenger`)
    2. Detail-page `Liik` (`maastur` -> `suv`, `kaubik` -> `commercial`)
    3. Known SUV model classification (fixes Range Rover, Macan, X5, G 350, RAV4, etc.
       when search cards report `Keretüüp: universaal` / `wagon`).
    """
    resolved_cat = (category or "passenger").lower()
    liik_clean = clean_whitespace(liik).lower()

    if "maastur" in liik_clean or resolved_cat == "suv":
        resolved_cat = "suv"
    elif "kaubik" in liik_clean or resolved_cat == "commercial":
        resolved_cat = "commercial"

    body = normalize_body_type(raw_body)

    if resolved_cat == "suv":
        # If the vehicle is in Auto24's SUV category (a=109 / Liik: maastur),
        # override 'wagon'/'hatchback'/'other'/None to 'suv' (preserve 'pickup'/'coupe'/'cabrio' if explicit)
        if body in {None, "wagon", "hatchback", "sedan", "other", "suv"}:
            body = "suv"
    elif resolved_cat == "commercial" and body in {None, "other"}:
        body = "van"
    elif body in {"van", "bus"} and resolved_cat == "passenger":
        resolved_cat = "commercial"
    elif is_known_suv_model(make, model, trim) and body in {None, "wagon", "hatchback", "other"}:
        resolved_cat = "suv"
        body = "suv"

    return resolved_cat, body


def normalize_drivetrain(raw_drive: str | None) -> str | None:
    """Translate Estonian drivetrain term into fwd / rwd / awd."""
    cleaned = clean_whitespace(raw_drive).lower()
    if not cleaned:
        return None
    for est_term, eng_term in DRIVETRAIN_MAP:
        if est_term in cleaned:
            return eng_term
    return None


def normalize_make(raw_make: str | None) -> str | None:
    """Normalize vehicle make while preserving uppercase acronyms (BMW, VW, BYD, MAN)."""
    cleaned = clean_whitespace(raw_make)
    if not cleaned:
        return None
    upper_acronyms = {"BMW", "VW", "BYD", "GMC", "MG", "DS", "MAN", "GAZ", "UAZ", "VAZ", "ZAZ"}
    if cleaned.upper() in upper_acronyms:
        return cleaned.upper()
    return (
        "-".join(word.capitalize() for word in cleaned.split("-"))
        if "-" in cleaned
        else cleaned.title()
    )


def detect_damage_in_text(text: str | None) -> bool:
    """
    Return True if Estonian accident/damage keywords appear in text,
    excluding negations such as 'avariivaba' (accident-free), 'ilma avariita',
    or 'ei ole avariiline'.
    """
    if not text:
        return False
    lower = clean_whitespace(text).lower()
    # Strip negated accident phrases first so they never trigger a positive match
    lower = re.sub(
        r"\b(?:avariivaba\w*|ilma\s+avarii\w*|(?:ei\s+ole|pole)\s+(?:olnud\s+|osalenud\s+)?avarii\w*)\b",
        " ",
        lower,
    )
    return bool(
        re.search(
            r"\b(?:avarii(?:line|lised|järgne)?|taastamiskõlbmatu|mahakandmisele)\b",
            lower,
        )
    )


def detect_sold_status(status_code: int, html: str) -> bool:
    """
    Determine whether an Auto24 listing detail response indicates a sold/inactive vehicle.
    Auto24 returns HTTP 410 Gone or 404 Not Found (with 'See sõiduk on juba müüdud!')
    once a listing is sold or removed.
    """
    if status_code in {404, 410}:
        return True
    lower_html = html.lower()
    sold_markers = (
        "see sõiduk on juba müüdud",
        "kuulutus ei ole aktiivne",
        "kuulutust ei leitud",
    )
    return any(marker in lower_html for marker in sold_markers)


# ---------------------------------------------------------------------------
# HTML Parsing (Search Result Rows & Detail Pages)
# ---------------------------------------------------------------------------
def parse_search_row(
    row: Tag,
    scraped_at: str | None = None,
    category: str = "passenger",
    normalize_vat: bool = False,
) -> VehicleRecord | None:
    """
    Parse a single `<div class="result-row">` element from an Auto24 search page.
    Returns None if no valid `listing_id` is found.
    """
    main_anchor = row.select_one(SELECTORS.main_link)
    fallback_anchor = row.select_one(SELECTORS.row_link)
    href = (
        main_anchor.get("href")
        if main_anchor and main_anchor.get("href")
        else (fallback_anchor.get("href") if fallback_anchor else None)
    )
    listing_id = extract_listing_id(str(href) if href else None)
    if not listing_id:
        return None

    now_iso = scraped_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    make_raw: str | None = None
    model_raw: str | None = None
    engine_raw: str | None = None

    if main_anchor:
        model_el = main_anchor.select_one(SELECTORS.model_span)
        engine_el = main_anchor.select_one(SELECTORS.engine_span)
        model_raw = clean_whitespace(model_el.get_text()) if model_el else None
        engine_raw = clean_whitespace(engine_el.get_text()) if engine_el else None

        for span in main_anchor.find_all("span", recursive=False):
            classes = set(span.get("class") or [])
            if not classes.intersection({"model", "engine"}):
                make_raw = clean_whitespace(span.get_text())
                break

    trim_el = row.select_one(SELECTORS.trim_span)
    trim_raw = clean_whitespace(trim_el.get_text()) if trim_el else None

    year_el = row.select_one(SELECTORS.year_span)
    mileage_el = row.select_one(SELECTORS.mileage_span)
    price_el = row.select_one(SELECTORS.price_span)
    finance_el = row.select_one(SELECTORS.finance_block)
    fuel_el = row.select_one(SELECTORS.fuel_span)
    fuel_short_el = row.select_one(SELECTORS.fuel_short_span)
    trans_el = row.select_one(SELECTORS.transmission_span)
    trans_short_el = row.select_one(SELECTORS.transmission_short_span)
    body_el = row.select_one(SELECTORS.bodytype_span)
    drive_el = row.select_one(SELECTORS.drivetrain_span)

    year, month = parse_registration_date(year_el.get_text() if year_el else None)
    power_kw, power_ps = parse_power_kw_and_ps(engine_raw)
    engine_liters = parse_engine_displacement_l(engine_raw)
    trim = parse_trim_and_engine_tags(trim_raw, engine_raw)

    # Combine price span text with finance block context to catch '+ KM' / 'käibemaksuta' notes
    price_text = price_el.get_text(" ", strip=True) if price_el else ""
    finance_context = finance_el.get_text(" ", strip=True) if finance_el else price_text
    parsed_price, _ = parse_price_and_vat(price_text, normalize_vat=False)
    _, vat_included = parse_price_and_vat(finance_context, normalize_vat=False)
    if normalize_vat and parsed_price is not None and vat_included is False:
        parsed_price = round(parsed_price * (1.0 + ESTONIAN_VAT_RATE), 2)

    make_norm = normalize_make(make_raw)
    resolved_category, resolved_body = resolve_category_and_body_type(
        raw_body=body_el.get_text() if body_el else None,
        category=category,
        make=make_norm,
        model=model_raw,
        trim=trim,
    )

    # Check if card text mentions accident/damage; otherwise leave None until detail page is checked
    row_text = row.get_text(" ", strip=True)
    damaged_flag: bool | None = True if detect_damage_in_text(row_text) else None

    return VehicleRecord(
        listing_id=listing_id,
        category=resolved_category,
        make=make_norm,
        model=model_raw or None,
        trim=trim,
        year=year,
        month=month,
        price_eur=parsed_price,
        latest_price_eur=parsed_price,
        vat_included=vat_included,
        mileage_km=parse_mileage_km(mileage_el.get_text() if mileage_el else None, year=year),
        engine_liters=engine_liters,
        power_kw=power_kw,
        power_ps=power_ps,
        fuel_type=normalize_fuel_type(
            fuel_el.get_text() if fuel_el else None,
            fuel_short_el.get_text() if fuel_short_el else None,
        ),
        transmission=normalize_transmission(
            trans_el.get_text() if trans_el else None,
            trans_short_el.get_text() if trans_short_el else None,
        ),
        body_type=resolved_body,
        drivetrain=normalize_drivetrain(drive_el.get_text() if drive_el else None),
        damaged=damaged_flag,
        scraped_at=now_iso,
        is_sold=False,
        sold_checked_at=now_iso,
        sold_at=None,
    )


def parse_search_page(
    html: str,
    category: str = "passenger",
    normalize_vat: bool = False,
) -> tuple[list[VehicleRecord], int | None]:
    """
    Parse all vehicle rows and total page count from an Auto24 search page HTML.
    Returns `(records, max_pages)`.
    """
    soup = BeautifulSoup(html, "html.parser")
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    records: list[VehicleRecord] = []

    for row in soup.select(SELECTORS.result_row):
        record = parse_search_row(
            row,
            scraped_at=now_iso,
            category=category,
            normalize_vat=normalize_vat,
        )
        if record:
            records.append(record)

    max_pages: int | None = None
    cntr = soup.select_one(SELECTORS.paginator_counter)
    if cntr:
        match = re.search(r"\(\s*\d+\s*/\s*(\d+)\s*\)", cntr.get_text())
        if match:
            max_pages = int(match.group(1))

    return records, max_pages


def enrich_from_detail_html(
    record: VehicleRecord,
    html: str,
    normalize_vat: bool = False,
) -> VehicleRecord:
    """
    Enrich an existing `VehicleRecord` using the vehicle's individual detail page HTML.
    Populates `damaged` (True/False), `month`, `mileage_km`, `power_kw`, `power_ps`,
    `engine_liters`, `trim`, `vat_included`, `category`, and `body_type` (`Liik: maastur`).
    Strictly ignores PII fields (`Reg. number`, `VIN-kood`, seller details).
    """
    soup = BeautifulSoup(html, "html.parser")

    liik_raw: str | None = None
    keretyyp_raw: str | None = None

    # Extract trim from detail page title if still missing
    if not record.trim:
        title_trim_el = soup.select_one("h1 .model-trim, .v-title .model-trim, .model-trim")
        if title_trim_el:
            record.trim = clean_whitespace(title_trim_el.get_text()) or None

    for tr in soup.select(SELECTORS.detail_table_rows):
        label_el = tr.select_one(SELECTORS.detail_label)
        value_el = tr.select_one(SELECTORS.detail_value)
        if not label_el or not value_el:
            continue

        label = clean_whitespace(label_el.get_text()).lower().rstrip(":")
        value = clean_whitespace(value_el.get_text())

        if "reg. number" in label or "vin" in label or "tehasetähis" in label:
            continue

        if label == "liik" or "sõiduki liik" in label:
            liik_raw = value
        elif "keretüüp" in label:
            keretyyp_raw = value
        elif "esmane reg" in label:
            year, month = parse_registration_date(value)
            if year:
                record.year = year
            if month:
                record.month = month
        elif "mootor" in label:
            kw, ps = parse_power_kw_and_ps(value)
            if kw is not None:
                record.power_kw, record.power_ps = kw, ps
            liters = parse_engine_displacement_l(value)
            if liters is not None:
                record.engine_liters = liters
            record.trim = parse_trim_and_engine_tags(record.trim, value)
        elif "kütus" in label and record.fuel_type is None:
            record.fuel_type = normalize_fuel_type(value)
        elif "läbisõidumõõdiku" in label:
            mileage = parse_mileage_km(value, year=record.year)
            if mileage is not None:
                record.mileage_km = mileage
        elif "vedav sild" in label and record.drivetrain is None:
            record.drivetrain = normalize_drivetrain(value)
        elif "käigukast" in label and record.transmission is None:
            record.transmission = normalize_transmission(value)
        elif "soodushind" in label or label == "hind":
            parsed_price, vat_inc = parse_price_and_vat(value, normalize_vat=normalize_vat)
            if vat_inc is not None:
                record.vat_included = vat_inc
            if parsed_price is not None and ("soodushind" in label or record.price_eur is None):
                record.price_eur = parsed_price
                record.latest_price_eur = parsed_price

    # Resolve category and body_type combining Liik ('maastur' -> SUV) and Keretüüp
    resolved_cat, resolved_body = resolve_category_and_body_type(
        raw_body=keretyyp_raw or record.body_type,
        category=record.category,
        liik=liik_raw,
        make=record.make,
        model=record.model,
        trim=record.trim,
    )
    record.category = resolved_cat
    if resolved_body is not None:
        record.body_type = resolved_body

    # Detail page has been inspected: set damaged=True if accident markers exist, else False
    page_text = soup.get_text(" ", strip=True)
    record.damaged = True if detect_damage_in_text(page_text) else False

    return record


# ---------------------------------------------------------------------------
# Persistent State & Incremental Dataset Manager
# ---------------------------------------------------------------------------
class IncrementalStorage:
    """
    Manages cross-session deduplication, incremental checkpointing, and dataset persistence.
    Ensures running the script across multiple days only collects unseen listings and appends
    them cleanly to the target CSV or Parquet dataset.
    """

    def __init__(self, output_path: Path, state_path: Path) -> None:
        self.output_path = output_path
        self.state_path = state_path
        self.seen_ids: set[str] = set()
        self.last_completed_page: int = 0
        self.total_runs: int = 0
        self._load_existing_state()

    def _load_existing_state(self) -> None:
        """Load previously scraped `listing_id`s from state JSON and existing output file."""
        if self.state_path.exists():
            try:
                data = json.loads(self.state_path.read_text(encoding="utf-8"))
                self.seen_ids.update(str(x) for x in data.get("seen_ids", []))
                self.last_completed_page = int(data.get("last_completed_page", 0))
                self.total_runs = int(data.get("total_runs", 0))
            except Exception as exc:
                logger.warning("Could not parse state file %s: %s", self.state_path, exc)

        if self.output_path.exists():
            try:
                existing_df = self._read_dataset(self.output_path)
                if "listing_id" in existing_df.columns:
                    ids_from_file = (
                        existing_df["listing_id"].dropna().astype(str).unique().tolist()
                    )
                    self.seen_ids.update(ids_from_file)
                logger.info(
                    "Loaded %d existing records from %s (total unique seen IDs: %d).",
                    len(existing_df),
                    self.output_path,
                    len(self.seen_ids),
                )
            except Exception as exc:
                logger.warning("Could not read existing output file %s: %s", self.output_path, exc)

    @staticmethod
    def _read_dataset(path: Path) -> pd.DataFrame:
        suffix = path.suffix.lower()
        if suffix == ".parquet":
            return pd.read_parquet(path)
        return pd.read_csv(path, dtype={"listing_id": "string"})

    @classmethod
    def ensure_schema(cls, df: pd.DataFrame) -> pd.DataFrame:
        """Ensure all schema columns exist with their proper nullable pandas dtypes."""
        for col, dtype in SCHEMA_DTYPES.items():
            if col not in df.columns:
                if col == "is_sold":
                    df[col] = pd.Series([False] * len(df), dtype=dtype)
                elif col == "vat_included":
                    df[col] = pd.Series([True] * len(df), dtype=dtype)
                elif col == "category":
                    df[col] = pd.Series(["passenger"] * len(df), dtype=dtype)
                elif col == "latest_price_eur" and "price_eur" in df.columns:
                    df[col] = df["price_eur"].astype(dtype)
                else:
                    df[col] = pd.Series([pd.NA] * len(df), dtype=dtype)
            else:
                df[col] = df[col].astype(dtype)
        if "latest_price_eur" in df.columns and "price_eur" in df.columns:
            df["latest_price_eur"] = df["latest_price_eur"].fillna(df["price_eur"])
        return df[list(SCHEMA_DTYPES.keys())]

    @classmethod
    def records_to_dataframe(cls, records: Iterable[VehicleRecord]) -> pd.DataFrame:
        rows = [asdict(r) for r in records]
        df = pd.DataFrame(rows) if rows else pd.DataFrame(columns=list(SCHEMA_DTYPES.keys()))
        return cls.ensure_schema(df)

    def save_dataframe(self, df: pd.DataFrame) -> None:
        """Persist a standardized DataFrame to CSV or Parquet."""
        self.output_path.parent.mkdir(parents=True, exist_ok=True)
        normalized_df = self.ensure_schema(df)
        if self.output_path.suffix.lower() == ".parquet":
            normalized_df.to_parquet(self.output_path, index=False)
        else:
            normalized_df.to_csv(self.output_path, index=False, encoding="utf-8")

    def flush_checkpoint(
        self, new_records: list[VehicleRecord], current_page: int, run_finished: bool = False
    ) -> int:
        """
        Append `new_records` to the output CSV/Parquet file (deduplicating by `listing_id`)
        and persist the updated state file. Returns total row count in the dataset.
        """
        self.output_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.parent.mkdir(parents=True, exist_ok=True)

        new_df = self.records_to_dataframe(new_records)
        if self.output_path.exists() and self.output_path.stat().st_size > 0:
            existing_df = self.records_to_dataframe([])
            try:
                raw_existing = self._read_dataset(self.output_path)
                existing_df = self.ensure_schema(raw_existing)
            except Exception as exc:
                logger.warning("Error reading existing output during flush: %s", exc)

            combined_df = pd.concat([existing_df, new_df], ignore_index=True)
            combined_df = combined_df.drop_duplicates(subset=["listing_id"], keep="last")
        else:
            combined_df = new_df.drop_duplicates(subset=["listing_id"], keep="last")

        self.save_dataframe(combined_df)

        self.seen_ids.update(r.listing_id for r in new_records)
        self.last_completed_page = current_page
        if run_finished:
            self.total_runs += 1

        state_payload = {
            "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "output_file": str(self.output_path),
            "total_seen_ids": len(self.seen_ids),
            "last_completed_page": self.last_completed_page,
            "total_runs": self.total_runs,
            "seen_ids": sorted(self.seen_ids),
        }
        tmp_state = self.state_path.with_suffix(".tmp")
        tmp_state.write_text(json.dumps(state_payload, indent=2), encoding="utf-8")
        tmp_state.replace(self.state_path)

        return len(combined_df)


# ---------------------------------------------------------------------------
# Polite HTTP Scraper Client
# ---------------------------------------------------------------------------
class TransientHTTPError(Exception):
    """Raised on HTTP 403, 429, 502, 503, 504 to trigger session rotation & backoff."""


BROWSER_PROFILES = ("safari17_0", "edge101", "chrome124", "chrome120", "chrome116")


class Auto24Client:
    """Polite HTTP client impersonating browser TLS fingerprints with session rotation."""

    def __init__(self, min_delay: float = 8.0, max_delay: float = 12.0) -> None:
        self.min_delay = min_delay
        self.max_delay = max_delay
        self._profile_idx = 0
        self.session = cffi_requests.Session(impersonate=BROWSER_PROFILES[0])
        self.headers = {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "et-EE,et;q=0.9,en-US;q=0.8,en;q=0.7",
            "Referer": "https://www.auto24.ee/",
        }
        self._request_count = 0

    def _rotate_session(self) -> None:
        """Create a fresh TLS session with the next browser fingerprint profile."""
        self._profile_idx = (self._profile_idx + 1) % len(BROWSER_PROFILES)
        profile = BROWSER_PROFILES[self._profile_idx]
        try:
            self.session.close()
        except Exception:
            pass
        self.session = cffi_requests.Session(impersonate=profile)

    def polite_sleep(self) -> None:
        """Sleep for a randomized duration between `min_delay` and `max_delay` seconds."""
        if self._request_count > 0 and self.max_delay > 0:
            delay = random.uniform(self.min_delay, self.max_delay)
            logger.debug("Polite rate limit sleep: %.2fs", delay)
            time.sleep(delay)

    @retry(
        reraise=True,
        stop=stop_after_attempt(8),
        wait=wait_random_exponential(multiplier=2.0, min=3.0, max=45.0),
        retry=retry_if_exception_type((TransientHTTPError, cffi_requests.RequestsError)),
        before_sleep=before_sleep_log(logger, logging.WARNING),
    )
    def get_html(self, url: str, params: dict[str, Any] | None = None) -> str:
        """Fetch HTML with polite delay and automatic session rotation on 403/429/5xx."""
        self.polite_sleep()
        self._request_count += 1
        response = self.session.get(url, params=params, headers=self.headers, timeout=20)
        if response.status_code in {403, 429, 500, 502, 503, 504}:
            self._rotate_session()
            raise TransientHTTPError(f"HTTP {response.status_code} for {response.url}")
        response.raise_for_status()
        return response.text

    @retry(
        reraise=True,
        stop=stop_after_attempt(8),
        wait=wait_random_exponential(multiplier=2.0, min=3.0, max=45.0),
        retry=retry_if_exception_type((TransientHTTPError, cffi_requests.RequestsError)),
        before_sleep=before_sleep_log(logger, logging.WARNING),
    )
    def get_status_and_html(self, url: str) -> tuple[int, str]:
        """
        Fetch HTTP status code and HTML body without raising on HTTP 404 or 410 (Gone).
        Used by `--check-sold` and `--backfill-details` to inspect detail pages.
        """
        self.polite_sleep()
        self._request_count += 1
        response = self.session.get(url, headers=self.headers, timeout=20)
        if response.status_code in {403, 429, 500, 502, 503, 504}:
            self._rotate_session()
            raise TransientHTTPError(f"HTTP {response.status_code} for {response.url}")
        return response.status_code, response.text


# ---------------------------------------------------------------------------
# Offline Dataset Repair & Detail-Page Backfill Orchestrators
# ---------------------------------------------------------------------------
def repair_existing_dataframe(df: pd.DataFrame) -> tuple[pd.DataFrame, dict[str, int]]:
    """
    Offline repair pass for existing datasets scraped with v1/v2 search-card mode:
    1. Reclassifies true SUVs (Range Rover, Macan, X5, G 350, Q7, XC90, RAV4, CR-V, etc.)
       from `body_type = 'wagon'` to `body_type = 'suv'` and `category = 'suv'`.
    2. Recomputes missing `power_ps` from `power_kw` where available.
    3. Resets unverified search-card `damaged = False` (where `month` is NA, indicating
       `enrich_from_detail_html` was never run on that row) to `pd.NA` so uninspected
       rows are not falsely labeled as clean.
    Returns `(repaired_df, stats_dict)`.
    """
    df = IncrementalStorage.ensure_schema(df.copy())
    suv_fixed = 0
    damaged_reset = 0
    ps_recomputed = 0
    mileage_typos_fixed = 0

    for idx in df.index:
        make_val = str(df.at[idx, "make"]) if pd.notna(df.at[idx, "make"]) else None
        model_val = str(df.at[idx, "model"]) if pd.notna(df.at[idx, "model"]) else None
        trim_val = str(df.at[idx, "trim"]) if pd.notna(df.at[idx, "trim"]) else None
        cat_val = str(df.at[idx, "category"]) if pd.notna(df.at[idx, "category"]) else "passenger"
        body_val = str(df.at[idx, "body_type"]) if pd.notna(df.at[idx, "body_type"]) else None

        new_cat, new_body = resolve_category_and_body_type(
            raw_body=body_val,
            category=cat_val,
            make=make_val,
            model=model_val,
            trim=trim_val,
        )
        if new_body != body_val or new_cat != cat_val:
            df.at[idx, "category"] = new_cat
            if new_body is not None:
                df.at[idx, "body_type"] = new_body
            if new_body == "suv" and body_val != "suv":
                suv_fixed += 1

        # Fix obvious mileage unit typos (<1000 km on older cars year <= 2023)
        if pd.notna(df.at[idx, "mileage_km"]):
            raw_m = int(df.at[idx, "mileage_km"])
            yr = int(df.at[idx, "year"]) if pd.notna(df.at[idx, "year"]) else None
            norm_m = normalize_mileage_km(raw_m, yr)
            if norm_m != raw_m:
                df.at[idx, "mileage_km"] = norm_m if norm_m is not None else pd.NA
                mileage_typos_fixed += 1

        # Recompute power_ps if power_kw is present but power_ps is missing
        if pd.notna(df.at[idx, "power_kw"]) and pd.isna(df.at[idx, "power_ps"]):
            df.at[idx, "power_ps"] = round(float(df.at[idx, "power_kw"]) * KW_TO_PS_FACTOR, 1)
            ps_recomputed += 1

        # If `month` is NA and `damaged` is False, detail page was never fetched
        if (
            pd.isna(df.at[idx, "month"])
            and pd.notna(df.at[idx, "damaged"])
            and not bool(df.at[idx, "damaged"])
        ):
            df.at[idx, "damaged"] = pd.NA
            damaged_reset += 1

    stats = {
        "suv_reclassified": suv_fixed,
        "mileage_typos_fixed": mileage_typos_fixed,
        "unverified_damaged_reset_to_na": damaged_reset,
        "power_ps_recomputed": ps_recomputed,
    }
    return df, stats


def run_backfill_details(
    output_path: Path,
    state_path: Path,
    limit: int = 500,
    checkpoint_every: int = 20,
    min_delay: float = 4.0,
    max_delay: float = 7.0,
    normalize_vat: bool = False,
    block_size: int = 20,
    block_pause_min: float = 4.0,
    block_pause_max: float = 6.0,
) -> int:
    """
    Fetch individual detail pages (`/soidukid/<id>`) for existing dataset rows that lack
    detail-page attributes (`damaged` is NA, `month` is NA, `mileage_km` is NA, or `power_kw` is NA).
    Prioritizes active rows with missing `mileage_km` / `power_kw` or high asking prices first.
    """
    if not output_path.exists():
        logger.error("Dataset file %s does not exist.", output_path)
        return 0

    storage = IncrementalStorage(output_path=output_path, state_path=state_path)
    df = storage.ensure_schema(storage._read_dataset(output_path))

    client = Auto24Client(min_delay=min_delay, max_delay=max_delay)

    # Identify active rows needing detail enrichment (exclude EVs from engine_liters check!)
    is_electric = df["fuel_type"].fillna("").astype(str).str.lower() == "electric"
    missing_liters_non_ev = df["engine_liters"].isna() & (~is_electric)
    suspicious_low_mileage = (
        df["mileage_km"].notna()
        & (df["mileage_km"] < 1000)
        & df["year"].notna()
        & (df["year"] <= 2023)
    )

    needs_detail_mask = (
        (df["is_sold"].isna() | (df["is_sold"] == False))  # noqa: E712
        & df["damaged"].isna()
        & (
            df["month"].isna()
            | df["mileage_km"].isna()
            | suspicious_low_mileage
            | df["power_kw"].isna()
            | missing_liters_non_ev
        )
    )
    # Prioritize cars confirmed active in the latest full sweep (Wave 4: Nov 29-30), excluding 'other'
    latest_date_str = str(df["sold_checked_at"].dropna().max())[:10] if df["sold_checked_at"].notna().any() else ""
    is_recently_active = (
        df["sold_checked_at"].fillna("").astype(str).str.startswith(("2026-11-29", "2026-11-30", latest_date_str))
        if latest_date_str
        else pd.Series([True] * len(df), index=df.index)
    )
    is_car_or_van = df["body_type"].fillna("").astype(str) != "other"

    # Compute year-cohort median price to flag suspiciously cheap cars (likely hidden 'avariiline' damage)
    year_median_price = df.groupby("year")["price_eur"].transform("median")
    is_suspiciously_cheap = (
        df["price_eur"].notna()
        & year_median_price.notna()
        & (df["price_eur"] < 0.55 * year_median_price)
        & (df["year"] >= 2012)
    )

    candidates_df = df[needs_detail_mask].copy()
    idx_slice = candidates_df.index
    candidates_df["_priority"] = (
        is_recently_active.loc[idx_slice].astype(int) * 100
        + is_car_or_van.loc[idx_slice].astype(int) * 50
        + (candidates_df["mileage_km"].isna() | suspicious_low_mileage.loc[idx_slice]).astype(int) * 20
        + candidates_df["power_kw"].isna().astype(int) * 20
        + is_suspiciously_cheap.loc[idx_slice].astype(int) * 15
        + missing_liters_non_ev.loc[idx_slice].astype(int) * 5
    )
    candidates_df = candidates_df.sort_values(
        by=["_priority", "price_eur"], ascending=[False, False], na_position="last"
    )
    candidate_indices = candidates_df.index.tolist()
    if limit > 0:
        candidate_indices = candidate_indices[:limit]

    logger.info(
        "Starting --backfill-details | Candidates needing enrichment: %d | Running batch of: %d",
        int(needs_detail_mask.sum()),
        len(candidate_indices),
    )

    enriched_count = 0
    damaged_found = 0
    sold_found = 0

    try:
        for idx in candidate_indices:
            lid = str(df.at[idx, "listing_id"])
            detail_url = urljoin(BASE_URL, f"/soidukid/{lid}")
            try:
                status_code, html = client.get_status_and_html(detail_url)
            except Exception as exc:
                logger.warning("Skipping detail page for ID %s after retries: %s", lid, exc)
                continue
            now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

            if detect_sold_status(status_code, html):
                df.at[idx, "is_sold"] = True
                df.at[idx, "sold_checked_at"] = now_iso
                if pd.isna(df.at[idx, "sold_at"]):
                    df.at[idx, "sold_at"] = now_iso
                sold_found += 1
            else:
                # Build temporary VehicleRecord from current row and enrich
                rec = VehicleRecord(
                    listing_id=lid,
                    category=str(df.at[idx, "category"]) if pd.notna(df.at[idx, "category"]) else "passenger",
                    make=str(df.at[idx, "make"]) if pd.notna(df.at[idx, "make"]) else None,
                    model=str(df.at[idx, "model"]) if pd.notna(df.at[idx, "model"]) else None,
                    trim=str(df.at[idx, "trim"]) if pd.notna(df.at[idx, "trim"]) else None,
                    year=int(df.at[idx, "year"]) if pd.notna(df.at[idx, "year"]) else None,
                    month=int(df.at[idx, "month"]) if pd.notna(df.at[idx, "month"]) else None,
                    price_eur=float(df.at[idx, "price_eur"]) if pd.notna(df.at[idx, "price_eur"]) else None,
                    latest_price_eur=float(df.at[idx, "latest_price_eur"]) if pd.notna(df.at[idx, "latest_price_eur"]) else None,
                    vat_included=bool(df.at[idx, "vat_included"]) if pd.notna(df.at[idx, "vat_included"]) else True,
                    mileage_km=int(df.at[idx, "mileage_km"]) if pd.notna(df.at[idx, "mileage_km"]) else None,
                    engine_liters=float(df.at[idx, "engine_liters"]) if pd.notna(df.at[idx, "engine_liters"]) else None,
                    power_kw=float(df.at[idx, "power_kw"]) if pd.notna(df.at[idx, "power_kw"]) else None,
                    power_ps=float(df.at[idx, "power_ps"]) if pd.notna(df.at[idx, "power_ps"]) else None,
                    fuel_type=str(df.at[idx, "fuel_type"]) if pd.notna(df.at[idx, "fuel_type"]) else None,
                    transmission=str(df.at[idx, "transmission"]) if pd.notna(df.at[idx, "transmission"]) else None,
                    body_type=str(df.at[idx, "body_type"]) if pd.notna(df.at[idx, "body_type"]) else None,
                    drivetrain=str(df.at[idx, "drivetrain"]) if pd.notna(df.at[idx, "drivetrain"]) else None,
                    damaged=bool(df.at[idx, "damaged"]) if pd.notna(df.at[idx, "damaged"]) else None,
                )
                rec = enrich_from_detail_html(rec, html, normalize_vat=normalize_vat)

                df.at[idx, "category"] = rec.category
                df.at[idx, "trim"] = rec.trim if rec.trim is not None else pd.NA
                df.at[idx, "year"] = rec.year if rec.year is not None else pd.NA
                df.at[idx, "month"] = rec.month if rec.month is not None else pd.NA
                if rec.price_eur is not None:
                    df.at[idx, "price_eur"] = rec.price_eur
                if rec.latest_price_eur is not None:
                    df.at[idx, "latest_price_eur"] = rec.latest_price_eur
                df.at[idx, "vat_included"] = rec.vat_included if rec.vat_included is not None else True
                df.at[idx, "mileage_km"] = rec.mileage_km if rec.mileage_km is not None else pd.NA
                df.at[idx, "engine_liters"] = rec.engine_liters if rec.engine_liters is not None else pd.NA
                df.at[idx, "power_kw"] = rec.power_kw if rec.power_kw is not None else pd.NA
                df.at[idx, "power_ps"] = rec.power_ps if rec.power_ps is not None else pd.NA
                df.at[idx, "fuel_type"] = rec.fuel_type if rec.fuel_type is not None else pd.NA
                df.at[idx, "transmission"] = rec.transmission if rec.transmission is not None else pd.NA
                df.at[idx, "body_type"] = rec.body_type if rec.body_type is not None else pd.NA
                df.at[idx, "drivetrain"] = rec.drivetrain if rec.drivetrain is not None else pd.NA
                df.at[idx, "damaged"] = rec.damaged if rec.damaged is not None else False
                df.at[idx, "sold_checked_at"] = now_iso
                if rec.damaged:
                    damaged_found += 1

            enriched_count += 1
            if enriched_count % checkpoint_every == 0:
                storage.save_dataframe(df)
                logger.info(
                    "Backfill checkpoint saved | Processed: %d/%d | Damaged found: %d | Newly sold: %d",
                    enriched_count,
                    len(candidate_indices),
                    damaged_found,
                    sold_found,
                )
            if (
                block_size > 0
                and enriched_count % block_size == 0
                and enriched_count < len(candidate_indices)
            ):
                storage.save_dataframe(df)
                pause_mins = random.uniform(block_pause_min, block_pause_max)
                logger.info(
                    "=== Backfill block (%d/%d) saved. Pausing %.1f minutes before next block... ===",
                    enriched_count,
                    len(candidate_indices),
                    pause_mins,
                )
                client._rotate_session()
                time.sleep(pause_mins * 60.0)
    except KeyboardInterrupt:
        logger.warning("Interrupted by user (Ctrl+C). Saving --backfill-details progress...")
    finally:
        storage.save_dataframe(df)
        logger.info(
            "Finished --backfill-details | Processed: %d | Damaged found: %d | Newly sold: %d",
            enriched_count,
            damaged_found,
            sold_found,
        )

    return enriched_count


# ---------------------------------------------------------------------------
# Two-Phase Sold-Status Verification Orchestrator (`--check-sold`)
# ---------------------------------------------------------------------------
def reconcile_active_from_sweep(
    df: pd.DataFrame,
    live_prices: dict[str, float | None],
    checked_at_iso: str,
    live_records: dict[str, VehicleRecord] | None = None,
) -> tuple[int, int, list[int]]:
    """
    Pure helper for Phase 1 of `--check-sold`:
    - Marks any active row in `df` whose `listing_id` is in `live_prices` as still active
      (`is_sold = False`, `sold_checked_at = checked_at_iso`) and updates `latest_price_eur`.
    - When `live_records` is provided, also backfills `trim`, `engine_liters`, `vat_included`,
      `category`, and `body_type` (`suv`) onto existing rows!
    - Returns `(confirmed_active_count, price_changed_count, missing_candidate_indices)`.
    """
    active_mask = df["is_sold"].isna() | (df["is_sold"] == False)  # noqa: E712
    active_indices = df.index[active_mask].tolist()

    confirmed_active = 0
    price_changed = 0
    missing_indices: list[int] = []

    for idx in active_indices:
        lid = str(df.at[idx, "listing_id"])
        if lid in live_prices:
            df.at[idx, "is_sold"] = False
            df.at[idx, "sold_checked_at"] = checked_at_iso
            new_price = live_prices[lid]
            if new_price is not None:
                old_latest = df.at[idx, "latest_price_eur"]
                if pd.notna(old_latest) and float(old_latest) != float(new_price):
                    price_changed += 1
                df.at[idx, "latest_price_eur"] = new_price

            # Backfill newly extracted card attributes (trim, engine_liters, vat_included, suv)
            if live_records and lid in live_records:
                rec = live_records[lid]
                if rec.trim and ("trim" in df.columns) and pd.isna(df.at[idx, "trim"]):
                    df.at[idx, "trim"] = rec.trim
                if (
                    rec.engine_liters is not None
                    and ("engine_liters" in df.columns)
                    and pd.isna(df.at[idx, "engine_liters"])
                ):
                    df.at[idx, "engine_liters"] = rec.engine_liters
                if rec.vat_included is not None and ("vat_included" in df.columns):
                    df.at[idx, "vat_included"] = rec.vat_included
                if rec.category == "suv" and ("category" in df.columns):
                    df.at[idx, "category"] = "suv"
                if rec.body_type == "suv" and ("body_type" in df.columns):
                    df.at[idx, "body_type"] = "suv"
                if rec.damaged is True and ("damaged" in df.columns):
                    df.at[idx, "damaged"] = True

            confirmed_active += 1
        else:
            missing_indices.append(idx)

    return confirmed_active, price_changed, missing_indices


def run_check_sold(
    output_path: Path,
    state_path: Path,
    category: str = "passenger",
    sweep_pages: int = 60,
    start_sweep_page: int = 1,
    limit: int | None = 200,
    checkpoint_every: int = 50,
    min_delay: float = 8.0,
    max_delay: float = 12.0,
    normalize_vat: bool = False,
    block_size: int = 0,
    block_pause_min: float = 20.0,
    block_pause_max: float = 30.0,
    page_list: list[int] | None = None,
) -> tuple[int, int, int]:
    """
    Two-Phase Sold-Status & Price-Drop Verification:
    - Phase 1 (Search Sweep): Scans `sweep_pages` of search results (50 listings/page).
      Every dataset `listing_id` seen on those search pages is immediately confirmed
      active (`is_sold = False`), has its `latest_price_eur` updated, and backfills
      `trim`, `engine_liters`, and `suv` category at zero detail-page cost.
    - Phase 2 (Missing-ID Detail Check): Only the remaining active rows from `output_path`
      that were NOT seen in Phase 1 (up to `limit` detail checks) are requested individually
      via `/soidukid/<id>` to confirm whether they return `HTTP 410 Gone` ("Sold").
    Returns `(confirmed_active_in_sweep, detail_checked_count, newly_sold_count)`.
    """
    if not output_path.exists():
        logger.error("Dataset file %s does not exist. Scrape listings first.", output_path)
        return 0, 0, 0

    storage = IncrementalStorage(output_path=output_path, state_path=state_path)
    df = storage.ensure_schema(storage._read_dataset(output_path))
    client = Auto24Client(min_delay=min_delay, max_delay=max_delay)
    category_code = CATEGORY_CODES.get(category.lower(), 100)

    # -----------------------------------------------------------------------
    # Phase 1: Bulk Search-Page Sweep (50 cars per HTTP request)
    # -----------------------------------------------------------------------
    live_prices: dict[str, float | None] = {}
    live_records: dict[str, VehicleRecord] = {}
    new_records: list[VehicleRecord] = []
    pages_to_sweep = (
        page_list
        if page_list is not None
        else list(range(start_sweep_page, start_sweep_page + max(0, sweep_pages)))
    )
    if pages_to_sweep:
        logger.info(
            "Phase 1 (--check-sold): Sweeping %d search pages (category=%s) "
            "to bulk-confirm active cars & collect new entries...",
            len(pages_to_sweep),
            category,
        )
        search_url = urljoin(BASE_URL, SEARCH_PATH)
        pages_in_current_block = 0
        for idx_in_list, p_idx in enumerate(pages_to_sweep):
            offset = (p_idx - 1) * ITEMS_PER_PAGE
            params = {"bn": 2, "a": category_code, "ak": offset}
            try:
                html = client.get_html(search_url, params=params)
            except Exception as exc:
                logger.warning("Skipping sweep page %d after retries: %s", p_idx, exc)
                continue
            records, max_pages = parse_search_page(
                html, category=category, normalize_vat=normalize_vat
            )
            if not records:
                break
            new_on_page = 0
            for rec in records:
                live_prices[rec.listing_id] = rec.price_eur
                live_records[rec.listing_id] = rec
                if rec.listing_id not in storage.seen_ids:
                    storage.seen_ids.add(rec.listing_id)
                    new_records.append(rec)
                    new_on_page += 1
            pages_in_current_block += 1
            logger.info(
                "Sweep page %d: %d active seen (%d brand-new entries)",
                p_idx,
                len(records),
                new_on_page,
            )
            if max_pages is not None and p_idx >= max_pages:
                logger.info("Reached final search page (%d/%d).", p_idx, max_pages)
                break

            # If block_size is enabled, flush checkpoint to disk and pause between blocks
            if (
                block_size > 0
                and pages_in_current_block >= block_size
                and (p_idx + 1) < (start_sweep_page + sweep_pages)
            ):
                block_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                b_active, b_price, _ = reconcile_active_from_sweep(
                    df, live_prices, checked_at_iso=block_iso, live_records=live_records
                )
                if new_records:
                    new_df = storage.records_to_dataframe(new_records)
                    df = pd.concat([df, new_df], ignore_index=True).drop_duplicates(
                        subset=["listing_id"], keep="last"
                    )
                    new_records.clear()
                storage.save_dataframe(df)
                pause_mins = random.uniform(block_pause_min, block_pause_max)
                logger.info(
                    "=== Block checkpoint saved at page %d (Total rows: %d | Confirmed active so far: %d | "
                    "Price changes: %d). Pausing %.1f minutes before page %d... ===",
                    p_idx,
                    len(df),
                    b_active,
                    b_price,
                    pause_mins,
                    p_idx + 1,
                )
                client._rotate_session()
                time.sleep(pause_mins * 60.0)
                pages_in_current_block = 0

    sweep_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    confirmed_active, price_changed, missing_indices = reconcile_active_from_sweep(
        df, live_prices, checked_at_iso=sweep_iso, live_records=live_records
    )
    if new_records:
        new_df = storage.records_to_dataframe(new_records)
        df = pd.concat([df, new_df], ignore_index=True).drop_duplicates(
            subset=["listing_id"], keep="last"
        )
    storage.save_dataframe(df)
    logger.info(
        "Phase 1 complete | Search IDs seen: %d | Brand-new entries added: %d | "
        "Existing rows confirmed active: %d | Price changes detected: %d",
        len(live_prices),
        len(new_records),
        confirmed_active,
        price_changed,
    )

    # -----------------------------------------------------------------------
    # Phase 2: Targeted Detail-Page Check Only on Missing Candidates
    # -----------------------------------------------------------------------
    # Sort missing candidates by oldest `sold_checked_at` first so rows not seen in any
    # recent sweep are verified first (rather than relying on DataFrame row index).
    missing_sorted = (
        df.loc[missing_indices]
        .sort_values(by="sold_checked_at", ascending=True, na_position="first")
        .index.tolist()
        if missing_indices
        else []
    )
    candidates_to_verify = (
        missing_sorted[:limit]
        if (limit is not None and limit >= 0)
        else missing_sorted
    )
    logger.info(
        "Phase 2 (--check-sold): %d active rows were not in this sweep; "
        "verifying %d oldest-checked via detail pages (capped by --limit %s)...",
        len(missing_sorted),
        len(candidates_to_verify),
        limit,
    )

    detail_checked = 0
    newly_sold = 0

    try:
        for idx in candidates_to_verify:
            listing_id = str(df.at[idx, "listing_id"])
            detail_url = urljoin(BASE_URL, f"/soidukid/{listing_id}")

            status_code, html = client.get_status_and_html(detail_url)
            now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            sold = detect_sold_status(status_code, html)

            df.at[idx, "sold_checked_at"] = now_iso
            df.at[idx, "is_sold"] = sold
            if sold:
                if pd.isna(df.at[idx, "sold_at"]) or not str(df.at[idx, "sold_at"]).strip():
                    df.at[idx, "sold_at"] = now_iso
                newly_sold += 1

            detail_checked += 1

            if detail_checked % checkpoint_every == 0:
                storage.save_dataframe(df)
                logger.info(
                    "Phase 2 checkpoint saved | Detail-checked: %d/%d | Newly detected sold: %d",
                    detail_checked,
                    len(candidates_to_verify),
                    newly_sold,
                )

    except KeyboardInterrupt:
        logger.warning("Interrupted by user (Ctrl+C). Saving --check-sold progress...")
    finally:
        storage.save_dataframe(df)
        logger.info(
            "Finished --check-sold | Confirmed active via sweep: %d | Detail-checked: %d | "
            "Newly sold: %d | Total sold in dataset: %d/%d",
            confirmed_active,
            detail_checked,
            newly_sold,
            int((df["is_sold"] == True).sum()),  # noqa: E712
            len(df),
        )

    return confirmed_active, detail_checked, newly_sold


# ---------------------------------------------------------------------------
# Main Scraping Orchestrator
# ---------------------------------------------------------------------------
def run_scraper(
    category: str,
    limit: int,
    output_path: Path,
    state_path: Path,
    start_page: int = 1,
    resume_page: bool = False,
    fetch_details: bool = False,
    checkpoint_every: int = 50,
    min_delay: float = 8.0,
    max_delay: float = 12.0,
    normalize_vat: bool = False,
) -> int:
    """
    Collect up to `limit` NEW (previously unseen) vehicle listings from Auto24.ee.
    Returns the number of new listings collected in this session.
    """
    storage = IncrementalStorage(output_path=output_path, state_path=state_path)
    client = Auto24Client(min_delay=min_delay, max_delay=max_delay)

    category_code = CATEGORY_CODES.get(category.lower(), 100)
    page = (
        max(1, storage.last_completed_page + 1)
        if (resume_page and storage.last_completed_page > 0)
        else max(1, start_page)
    )

    logger.info(
        "Starting Auto24 scrape | Category: %s (a=%d) | Target NEW listings: %d | "
        "Already known IDs: %d | Starting page: %d | Fetch details: %s",
        category,
        category_code,
        limit,
        len(storage.seen_ids),
        page,
        fetch_details,
    )

    session_collected = 0
    buffer: list[VehicleRecord] = []
    max_pages: int | None = None

    try:
        while session_collected < limit:
            offset = (page - 1) * ITEMS_PER_PAGE
            params = {"bn": 2, "a": category_code, "ak": offset}
            search_url = urljoin(BASE_URL, SEARCH_PATH)

            logger.info("Fetching search page %d (offset ak=%d)...", page, offset)
            html = client.get_html(search_url, params=params)
            page_records, detected_max_pages = parse_search_page(
                html, category=category, normalize_vat=normalize_vat
            )

            if detected_max_pages is not None:
                max_pages = detected_max_pages

            if not page_records:
                logger.info("No listings found on page %d. Stopping pagination.", page)
                break

            new_on_page = 0
            skipped_on_page = 0

            for record in page_records:
                if record.listing_id in storage.seen_ids:
                    skipped_on_page += 1
                    continue

                if fetch_details:
                    detail_url = urljoin(BASE_URL, f"/soidukid/{record.listing_id}")
                    try:
                        detail_html = client.get_html(detail_url)
                        record = enrich_from_detail_html(
                            record, detail_html, normalize_vat=normalize_vat
                        )
                    except Exception as exc:
                        logger.warning(
                            "Could not enrich detail page for ID %s: %s",
                            record.listing_id,
                            exc,
                        )

                storage.seen_ids.add(record.listing_id)
                buffer.append(record)
                session_collected += 1
                new_on_page += 1

                if len(buffer) >= checkpoint_every:
                    total_in_file = storage.flush_checkpoint(buffer, current_page=page)
                    logger.info(
                        "Checkpoint saved: +%d new records flushed | Session progress: %d/%d | "
                        "Total dataset size: %d",
                        len(buffer),
                        session_collected,
                        limit,
                        total_in_file,
                    )
                    buffer.clear()

                if session_collected >= limit:
                    break

            logger.info(
                "Page %d summary: %d new collected, %d already-seen skipped (Session: %d/%d)",
                page,
                new_on_page,
                skipped_on_page,
                session_collected,
                limit,
            )

            if max_pages is not None and page >= max_pages:
                logger.info("Reached final search page (%d/%d).", page, max_pages)
                break

            page += 1

    except KeyboardInterrupt:
        logger.warning("Interrupted by user (Ctrl+C). Flushing remaining buffer before exit...")
    finally:
        if buffer or session_collected > 0:
            total_in_file = storage.flush_checkpoint(
                buffer, current_page=page, run_finished=True
            )
            buffer.clear()
            logger.info(
                "Run finished. Collected %d new listings this session. Total dataset size: %d rows (%s).",
                session_collected,
                total_in_file,
                output_path,
            )

    return session_collected


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------
def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Polite academic web scraper for Auto24.ee (v3) with multi-day incremental "
            "collection, detail-page enrichment, VAT/trim/displacement extraction, SUV separation, "
            "and two-phase sold-status tracking."
        )
    )
    parser.add_argument(
        "--category",
        type=str,
        default="passenger",
        choices=list(CATEGORY_CODES.keys()),
        help="Vehicle category to scrape: passenger (a=100), suv (a=109), commercial (a=101), all_cars.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=1000,
        help=(
            "Number of NEW listings to collect, or max rows to enrich/verify when "
            "--backfill-details or --check-sold is used (default: 1000)."
        ),
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("data/auto24_vehicles.csv"),
        help="Output dataset path (.csv or .parquet). Existing files are appended to, not overwritten.",
    )
    parser.add_argument(
        "--state-file",
        type=Path,
        default=Path("data/.auto24_state.json"),
        help="Path to persistent JSON state file tracking seen listing IDs and page bookmarks.",
    )
    parser.add_argument(
        "--start-page",
        type=int,
        default=1,
        help="Search result page number to start from (default: 1).",
    )
    parser.add_argument(
        "--resume-page",
        action="store_true",
        help="Start directly from the page after the last completed page recorded in --state-file.",
    )
    parser.add_argument(
        "--fetch-details",
        action="store_true",
        help=(
            "Fetch each unseen vehicle's individual detail page for registration month, "
            "verified damage status, and Liik (maastur/kaubik)."
        ),
    )
    parser.add_argument(
        "--backfill-details",
        action="store_true",
        help=(
            "Enrich existing rows in --output that are missing detail-page attributes "
            "(`damaged`, `month`, `mileage_km`, `power_kw`, `engine_liters`) up to --limit."
        ),
    )
    parser.add_argument(
        "--repair-csv",
        action="store_true",
        help=(
            "Run instant offline repair on --output: reclassify known SUVs (Range Rover, Macan, "
            "X5, G 350, Q7, XC90, RAV4, etc.) from `wagon` to `suv`, recompute missing `power_ps`, "
            "and reset unverified search-card `damaged = False` to `NA`."
        ),
    )
    parser.add_argument(
        "--normalize-vat",
        action="store_true",
        help="Normalize VAT-excluded prices ('käibemaksuta', '+ KM') to VAT-included (+22%% Estonian VAT).",
    )
    parser.add_argument(
        "--check-sold",
        action="store_true",
        help=(
            "Two-phase sold check: first sweeps search pages (50 cars/page) to confirm still-active "
            "listings, price drops, and card attributes, then checks detail pages only for missing IDs."
        ),
    )
    parser.add_argument(
        "--sweep-pages",
        type=int,
        default=60,
        help="Number of search pages (50 cars/page) to sweep in Phase 1 of --check-sold (default: 60).",
    )
    parser.add_argument(
        "--sweep-ranges",
        type=str,
        default=None,
        help="Optional comma-separated page ranges to sweep (e.g. '241-265,426-439').",
    )
    parser.add_argument(
        "--block-size",
        type=int,
        default=0,
        help="When > 0, saves a checkpoint and pauses between blocks of N search pages (e.g. 40).",
    )
    parser.add_argument(
        "--block-pause-min",
        type=float,
        default=20.0,
        help="Minimum pause in minutes between search page blocks when --block-size > 0 (default: 20.0).",
    )
    parser.add_argument(
        "--block-pause-max",
        type=float,
        default=30.0,
        help="Maximum pause in minutes between search page blocks when --block-size > 0 (default: 30.0).",
    )
    parser.add_argument(
        "--checkpoint-every",
        type=int,
        default=50,
        help="Flush newly collected or checked records to disk every N listings (default: 50).",
    )
    parser.add_argument(
        "--min-delay",
        type=float,
        default=8.0,
        help="Minimum polite delay in seconds between HTTP requests (default: 8.0).",
    )
    parser.add_argument(
        "--max-delay",
        type=float,
        default=12.0,
        help="Maximum polite delay in seconds between HTTP requests (default: 12.0).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.output.suffix.lower() not in {".csv", ".parquet"}:
        parser.error("--output must end with '.csv' or '.parquet'")

    if args.min_delay < 0 or args.max_delay < args.min_delay:
        parser.error("--max-delay must be >= --min-delay and non-negative")

    if args.repair_csv:
        storage = IncrementalStorage(output_path=args.output, state_path=args.state_file)
        df = storage._read_dataset(args.output)
        repaired_df, stats = repair_existing_dataframe(df)
        storage.save_dataframe(repaired_df)
        logger.info("Offline CSV repair complete for %s: %s", args.output, stats)
        return 0

    if args.backfill_details:
        run_backfill_details(
            output_path=args.output,
            state_path=args.state_file,
            limit=args.limit,
            checkpoint_every=args.checkpoint_every,
            min_delay=args.min_delay,
            max_delay=args.max_delay,
            normalize_vat=args.normalize_vat,
            block_size=args.block_size,
            block_pause_min=args.block_pause_min,
            block_pause_max=args.block_pause_max,
        )
        return 0

    if args.check_sold:
        parsed_page_list: list[int] | None = None
        if args.sweep_ranges:
            parsed_page_list = []
            for part in args.sweep_ranges.split(","):
                part = part.strip()
                if "-" in part:
                    start_p, end_p = part.split("-", 1)
                    parsed_page_list.extend(range(int(start_p), int(end_p) + 1))
                elif part:
                    parsed_page_list.append(int(part))
        run_check_sold(
            output_path=args.output,
            state_path=args.state_file,
            category=args.category,
            sweep_pages=args.sweep_pages,
            start_sweep_page=args.start_page,
            limit=args.limit,
            checkpoint_every=args.checkpoint_every,
            min_delay=args.min_delay,
            max_delay=args.max_delay,
            normalize_vat=args.normalize_vat,
            block_size=args.block_size,
            block_pause_min=args.block_pause_min,
            block_pause_max=args.block_pause_max,
            page_list=parsed_page_list,
        )
        return 0

    run_scraper(
        category=args.category,
        limit=args.limit,
        output_path=args.output,
        state_path=args.state_file,
        start_page=args.start_page,
        resume_page=args.resume_page,
        fetch_details=args.fetch_details,
        checkpoint_every=args.checkpoint_every,
        min_delay=args.min_delay,
        max_delay=args.max_delay,
        normalize_vat=args.normalize_vat,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
