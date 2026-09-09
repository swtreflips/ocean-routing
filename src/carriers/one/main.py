import os
import sys
os.environ['GDAL_DATA'] = os.path.join(f'{os.sep}'.join(sys.executable.split(os.sep)[:-1]), 'Library', 'share', 'gdal')

import json
import time
import random
import shutil
import requests
import pandas as pd
import geopandas as gpd
from pathlib import Path
from datetime import datetime, timedelta, timezone
from geopy.geocoders import Nominatim
import undetected_chromedriver as uc
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC

from utils import (
    load_progress,
    geocode_city,
    resolve_missing_locations,
    build_voronoi_lookup,
    get_unique_filename,
    get_unique_path,
    assign_snapshot,
    build_schedule_rows,
    build_canonical_record,
    get_unresolved,
)




def safe_to_csv(df, path, retries=5, backoff=1.0, **kwargs):
    """to_csv that retries on PermissionError (OneDrive sync / Excel locks)."""
    for attempt in range(retries):
        try:
            df.to_csv(path, **kwargs)
            return
        except PermissionError:
            if attempt == retries - 1:
                raise
            wait = backoff * (attempt + 1)
            print(f"🔒 CSV locked ({path}), retrying in {wait}s...")
            time.sleep(wait)


# In notebooks, use the notebook's working directory as a stand-in for __file__
# --- Project root (Schedules/) ---
PROJECT_ROOT = Path(__file__).resolve().parents[3]

# --- Shared folders ---
DATA_DIR = PROJECT_ROOT / "data"
LOG_DIR = PROJECT_ROOT / "src" / "data" / "one" / "log"
RAW_DIR = PROJECT_ROOT / "src" / "data" / "one" / "raw"
PROCESSING_DIR = PROJECT_ROOT / "src" / "data" / "one"
TABLES_DIR = PROJECT_ROOT / "src" / "data" / "tables"
CSV_DIR = PROJECT_ROOT / "src" / "data" / "one" / "csvs"
CANONICAL_DIR = PROJECT_ROOT / "src" / "data" / "one" / "canonical"
# --- Carrier-specific folder (cosco/) ---
CARRIER_DIR = Path(__file__).resolve().parent

# --- Ensure output dirs exist (gitignored, so a fresh clone lacks them) ---
for d in (LOG_DIR, RAW_DIR, PROCESSING_DIR, TABLES_DIR, CSV_DIR, CANONICAL_DIR):
    d.mkdir(parents=True, exist_ok=True)



run_timestamp = datetime.now(timezone.utc)
today = run_timestamp.date()
today_iso = today.strftime("%Y-%m-%d")
today_str = today.strftime("%m.%d.%y")  # e.g. 09.15.25
query_timestamp = run_timestamp.strftime("%Y-%m-%dT%H:%M:%SZ")
filename_timestamp = run_timestamp.strftime("%Y-%m-%d_%H%M%S")

progress_file = get_unique_filename(LOG_DIR / f"ONE{today_str}.csv")



# Log set up
logfile = get_unique_filename(LOG_DIR / f"one_run_{today_str}.log")
sys.stdout = open(logfile, "w", encoding="utf-8", buffering=1)  # auto-flush
sys.stderr = sys.stdout

# --- Inputs (shared data) ---
quotes_file = DATA_DIR / "quotes.csv"
locations_file = DATA_DIR / "locations.csv"

# --- Inputs (carrier-specific) ---
voronoi_file = CARRIER_DIR / "assets" / "one_yards.geojson"


# --- Load data ---
quotes = pd.read_csv(quotes_file)
locations = pd.read_csv(locations_file)


gdf_voronoi = gpd.read_file(voronoi_file)


# --- Geocoder ---
geolocator = Nominatim(user_agent="voronoi_lookup")


# --- Step 1: Load or initialize progress ---
quotes_progress = load_progress(quotes_file, progress_file)

# --- Step 2: Resolve missing destinations ---
locations = resolve_missing_locations(quotes_progress, locations, locations_file, geocode_city, geolocator)

# --- Step 3: Build Voronoi lookup ---
lookup = build_voronoi_lookup(quotes_progress, locations, gdf_voronoi)

# --- Step 4: Fill LastCY only if missing ---
quotes_progress["LastCY"] = quotes_progress.apply(
    lambda row: row["LastCY"] if pd.notnull(row["LastCY"]) else lookup.get(row["Final Destination"]),
    axis=1
)

# --- Step 5: Hand off to API loop (in-memory; no intermediate disk write) ---
print("✅ Geocoding complete.")
print(quotes_progress[["ID", "Final Destination", "LastCY", "status"]])

# API Call Script
cities_file = CARRIER_DIR / "assets" / "one_cities.json"

quotes = quotes_progress

# Ensure tracking columns exist
if "LastCY" not in quotes.columns:
    quotes["LastCY"] = None
if "status" not in quotes.columns:
    quotes["status"] = "pending"
if "result_file" not in quotes.columns:
    quotes["result_file"] = None

quotes["result_file"] = quotes["result_file"].astype("string")


# api calls

import requests
import json
import time
import random
import pandas as pd

from pathlib import Path

# --- Dynamic dates ---
fromDate = today_iso
toDate = (today + timedelta(days=14)).strftime("%Y-%m-%d")
snapshot_date = assign_snapshot(today_iso)
# Between routes within a sweep. Cut from (2.5, 5): the probe found 1.5s gaps and 8s
# gaps produce the same 429 rate, so the extra wait was buying wall-clock, not success.
DELAY_RANGE = (1.0, 2.0)

# --- Load your one_cities.json ---
with open(CARRIER_DIR / "assets" / "one_cities.json", "r", encoding="utf-8") as f:
    allonecities = json.load(f)

# --- API constants ---
URL = "https://ecomm.one-line.com/api/v1/schedule/point-to-point"
BASE = "https://ecomm.one-line.com/"

# Full modern-Chrome fingerprint. The old two-token UA
# ("Mozilla/5.0 (Windows NT 10.0; Win64; x64)") with no sec-ch-ua / sec-fetch-*
# is the profile ONE's Cloudflare edge buckets into its aggressive 429 rate class.
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/139.0.0.0 Safari/537.36")

HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": BASE,
    "Origin": "https://ecomm.one-line.com",
    "User-Agent": UA,
    "sec-ch-ua": '"Chromium";v="139", "Not;A=Brand";v="99", "Google Chrome";v="139"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-origin",
}

# Seeds only. sessLocale/usrCntCd are UI prefs; AKA_A2=A is a static Akamai
# client-capability flag (leftover from an older ONE stack), not a session token.
# The cookie that actually matters is Cloudflare's __cf_bm bot-management token,
# which only arrives via the bootstrap GET below.
SEED_COOKIES = {"sessLocale": "en", "usrCntCd": "US", "AKA_A2": "A"}

# Sweep tuning, set from a 3-arm calibration probe against the live endpoint
# (45 requests, one route sequence, cookies held constant across arms):
#
#   reuse conn @1.5s gaps : 73% 429     reuse conn @8s gaps : 80% 429
#   new conn   @1.5s gaps : 87% 429     after a 240s idle   : 70% 429
#
# All within noise of each other at n=15. Pacing does not help, cycling the TCP
# connection does not help, and idling does not help -- so the 429s are an ambient
# server-side condition, not a budget this client can pace itself around. Every
# request also came back from the same Cloudflare PoP (BOG) and NONE carried a
# Retry-After, so there is nothing to honour and no node to route around.
#
# Consequences: waiting longer buys nothing, so retry cheaply and often rather
# than backing off; the only real lever is issuing fewer requests in the first
# place (hence the route de-dup below).
MAX_SWEEPS = 10                                   # a route gets up to 10 shots across the run
SWEEP_COOLDOWNS = [15, 20, 30, 30, 45, 45, 60, 60, 60]   # short: idling doesn't restore the rate


def bootstrap_session():
    """Open a Session and GET the app root so Cloudflare sets __cf_bm.

    v1 sent a bare requests.get() per pair: a fresh TLS handshake every time,
    every Set-Cookie discarded. The edge saw N identical cold anonymous clients
    and rate-limited accordingly. A Session reuses the connection and keeps
    whatever ONE hands back.
    """
    s = requests.Session()
    s.headers.update(HEADERS)
    s.cookies.update(SEED_COOKIES)
    page_headers = {
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-User": "?1",
        "Upgrade-Insecure-Requests": "1",
    }
    try:
        r = s.get(BASE, headers=page_headers, timeout=30)
        print(f"🍪 Bootstrap GET {BASE} → {r.status_code}, cookies: {len(s.cookies)}")
    except Exception as e:
        print(f"⚠️ Bootstrap GET failed (continuing on seed cookies): {e}")
    return s


def _scrape_route(pol_name, pod_name, pol_code, pod_code, label):
    """One attempt at one route. Returns (status, schedules).

    status is one of:
      'done'        -> schedules fetched
      'no_records'  -> HTTP 200, but ONE has nothing for this route
      'pending'     -> TRANSIENT (429 / 5xx / network) -> requeue for the next sweep
      'error_<x>'   -> non-transient; surfaced, not requeued
    """
    global session

    params = {
        "porCode": pol_code,
        "delCode": pod_code,
        "rcvTermCode": "Y",
        "deTermCode": "Y",
        "tsFlag": "",
        "fromDate": fromDate,
        "toDate": toDate,
        "polCode": "",
        "podCode": "",
        "polYardCode": "",
        "podYardCode": "",
        "standardizationEtaEtb": "false",
        "cargoNature": "GP",
        "searchType": "List",
    }

    try:
        resp = session.get(URL, params=params, timeout=60)
    except requests.exceptions.RequestException as e:
        print(f"🌐 [{label}] {pol_name} → {pod_name}: {type(e).__name__} (transient → requeue)")
        return "pending", None

    code = resp.status_code
    print(f"📡 [{label}] {pol_name} → {pod_name}: {code}")

    if code == 429 or code >= 500:
        return "pending", None          # server-side; a later sweep gets another draw

    if code in (401, 403):
        # The only statuses that mean our identity was rejected -- the one case where
        # re-priming earns its extra request. A 429 does NOT: the probe showed a fresh
        # cookie changes nothing, so re-priming there just spends a draw while throttled.
        print(f"🍪 [{label}] {code} → re-priming session...")
        session = bootstrap_session()
        return "pending", None

    if code != 200:
        return f"error_{code}", None

    try:
        schedules = resp.json().get("scheduleLines", [])
    except ValueError:
        print(f"⚠️ [{label}] Bad JSON for {pol_name} → {pod_name}")
        return "error_badjson", None

    if not sum(len(line.get("sailInfo", [])) for line in schedules):
        return "no_records", None
    return "done", schedules


# --- Collapse quote rows to DISTINCT routes ---------------------------------
# ONE is queried per (POL, LastCY), and several quotes routinely share one route
# (many inland Final Destinations resolve to the same Last CY). v1 called the API
# once per quote ROW, which both wasted draws against a high 429 rate and let two
# rows overwrite each other's raw file. Query each route once, then fan the single
# response back out to every quote that asked for it.
routes = {}          # (pol_name, pod_name) -> {"codes": (pol, pod), "rows": [idx, ...]}
for idx, row in quotes.iterrows():
    if row["status"] != "pending":
        continue

    pol_name = row["Port of Loading"]
    pod_name = row["LastCY"]
    pol_code = allonecities.get(pol_name, {}).get("code")
    pod_code = allonecities.get(pod_name, {}).get("code")

    if not pol_code or not pod_code:
        quotes.at[idx, "status"] = "skipped_not_found"
        print(f"⚠️ Missing code for {pol_name} or {pod_name} → skipped_not_found")
        continue

    routes.setdefault(
        (pol_name, pod_name), {"codes": (pol_code, pod_code), "rows": []}
    )["rows"].append(idx)

n_rows = sum(len(r["rows"]) for r in routes.values())
print(f"\n🗺️  {n_rows} pending quote row(s) → {len(routes)} distinct route(s) to query.")

# Prime the session before the first sweep. _scrape_route reads (and, on 401/403,
# reassigns) this module-level `session`.
session = bootstrap_session()

# --- Multi-sweep drain ------------------------------------------------------
try:
    route_state = {k: "pending" for k in routes}
    route_data = {}

    for sweep in range(1, MAX_SWEEPS + 1):
        todo = [k for k, v in route_state.items() if v == "pending"]
        if not todo:
            break

        label = f"sweep {sweep}/{MAX_SWEEPS}"
        print(f"\n--- {label}: {len(todo)} route(s) to attempt ---")

        resolved = 0
        for key in todo:
            pol_name, pod_name = key
            pol_code, pod_code = routes[key]["codes"]
            status, schedules = _scrape_route(pol_name, pod_name, pol_code, pod_code, label)
            route_state[key] = status
            if status == "done":
                route_data[key] = schedules
            if status != "pending":
                resolved += 1
            time.sleep(random.uniform(*DELAY_RANGE))

        still = sum(1 for v in route_state.values() if v == "pending")
        print(f"--- {label} done: {resolved} resolved, {still} still throttled ---")

        if still == 0:
            break
        # No zero-progress bail-out here (v3 has one): at the 429 rates measured, a
        # whole sweep resolving nothing is well within chance, so stopping on it
        # would abandon routes that a later draw would have won.
        if sweep < MAX_SWEEPS:
            cd = SWEEP_COOLDOWNS[min(sweep - 1, len(SWEEP_COOLDOWNS) - 1)]
            print(f"😴 cooldown {cd}s before sweep {sweep + 1}...")
            time.sleep(cd)

    # --- Fan each route's single response back out to its quote rows ---------
    for key, info in routes.items():
        pol_name, pod_name = key
        status = route_state[key]

        for idx in info["rows"]:
            quotes.at[idx, "status"] = status
            if status != "done":
                continue

            row = quotes.loc[idx]
            schedules = route_data[key]
            wrapped_data = {
                "query_date": query_timestamp,
                "snapshot_date": snapshot_date.strftime("%Y-%m-%d"),
                "LastCY": pod_name,
                "OFQ": row.get("ID"),
                "FinalDestination": row.get("Final Destination"),
                "PortofLoading": pol_name,
                "schedules": schedules,
            }

            pol_short = pol_name.replace(" ", "")[:5]
            pod_short = pod_name.replace(" ", "")[:5]
            # get_unique_path: rows sharing a route must not clobber each other's file
            out = get_unique_path(
                PROCESSING_DIR / f"ONE_{pol_short}_{pod_short}_{filename_timestamp}.json"
            )
            with open(out, "w", encoding="utf-8") as f:
                json.dump(wrapped_data, f, ensure_ascii=False, indent=2)

            quotes.at[idx, "result_file"] = str(out)
            count = sum(len(line.get("sailInfo", [])) for line in schedules)
            print(f"✅ Saved {count} schedules for {row.get('ID')} → {out.name}")

    stuck = [k for k, v in route_state.items() if v == "pending"]
    if stuck:
        print(f"\n⚠️ {len(stuck)} route(s) still throttled after {MAX_SWEEPS} sweeps "
              f"(left pending — a re-run will retry them):")
        for pol_name, pod_name in stuck:
            print(f"   • {pol_name} → {pod_name}")

    print("📊 All quotes processed.")
except (Exception, KeyboardInterrupt) as e:
    crash_file = get_unique_filename(progress_file.with_stem(progress_file.stem + "_CRASH"))
    safe_to_csv(quotes, crash_file, index=False)
    print(f"💥 Run failed: {e}")
    print(f"📋 Partial progress saved to: {crash_file}")
    raise


# --- Transform: collect CSV rows + canonical records in one pass ---
all_rows = []
all_canonical = []
for file in os.listdir(PROCESSING_DIR):
    if not file.endswith(".json") or not file.startswith("ONE_"):
        continue
    full_path = os.path.join(PROCESSING_DIR, file)
    all_rows.extend(build_schedule_rows(full_path))
    rec = build_canonical_record(full_path)
    if rec is not None:
        all_canonical.append(rec)

# Quote rows sharing a route produce one wrapped JSON each (they carry different
# Final Destinations, which the CSV needs) but collapse to ONE canonical: _query_uuid
# keys on (carrier, pol, last_cy, query_date) and ignores final_destination. Drop the
# repeats here so we don't write the same record to disk under several filenames.
_seen_ids = set()
_deduped = []
for rec in all_canonical:
    if rec["id"] in _seen_ids:
        continue
    _seen_ids.add(rec["id"])
    _deduped.append(rec)
if len(_deduped) < len(all_canonical):
    print(f"🧹 Collapsed {len(all_canonical)} canonical record(s) → {len(_deduped)} distinct route(s)")
all_canonical = _deduped

# --- Log any ports that couldn't be resolved against world_ports (see common/portdb.py) ---
unresolved = get_unresolved()
if unresolved:
    uf = get_unique_filename(LOG_DIR / f"ONE_unresolved_ports_{today_str}.csv")
    safe_to_csv(pd.DataFrame({"raw_port": unresolved}), uf, index=False)
    print(f"⚠️ {len(unresolved)} unresolved port(s) → {uf}")

try:
    # --- Write CSV
    df = pd.DataFrame(all_rows)
    for col in ["ETD", "ETA", "POD ETA"]:
        if col in df.columns:
            df[col] = pd.to_datetime(df[col], errors="coerce").dt.date

    csv_out = get_unique_filename(CSV_DIR / f"ONE_{filename_timestamp}.csv")
    safe_to_csv(df, csv_out, index=False)
    print(f"✅ Combined CSV created: {csv_out}")
    print(df.head())

    # --- Write canonical JSONs (one per query), with rollback on failure
    written_canonical = []
    try:
        for rec in all_canonical:
            pol5 = (rec["port_of_loading"] or "").replace(" ", "")[:5]
            last5 = (rec["last_cy"] or "").replace(" ", "")[:5]
            fname = f"ONE_{pol5}_{last5}_{filename_timestamp}.json"
            out = get_unique_path(CANONICAL_DIR / fname)
            with open(out, "w", encoding="utf-8") as f:
                json.dump(rec, f, indent=2, default=str)
            written_canonical.append(out)
    except Exception:
        for p in written_canonical:
            p.unlink(missing_ok=True)
        raise

    print(f"✅ Wrote {len(written_canonical)} canonical JSON(s) → {CANONICAL_DIR}")

    # --- Both outputs succeeded → archive raw JSONs
    for file in os.listdir(PROCESSING_DIR):
        if file.startswith("ONE_") and file.endswith(".json"):
            src = PROCESSING_DIR / file
            dst = get_unique_path(RAW_DIR / file)
            shutil.move(src, dst)
            print(f"📦 Moved {file} → {dst}")

    print("✅ All JSONs archived to RAW_DIR.")

    # --- Ingest newly written canonicals into Supabase (only new ones; ledger-tracked) ---
    try:
        sys.path.insert(0, str(PROJECT_ROOT / "src"))
        from ingest.ingest import ingest_new_canonicals
        ingest_new_canonicals("ONE")
    except Exception as e:
        # Ingestion is best-effort and crash-safe (re-runs retry un-ledgered files);
        # never let it sink an otherwise-successful scrape.
        print(f"⚠️ Supabase ingestion step failed (non-fatal): {e}")

except Exception as e:
    print(f"❌ Transform failed. JSONs kept in {PROCESSING_DIR}.")
    print("Error:", e)