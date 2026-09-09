import os
import sys
os.environ['GDAL_DATA'] = os.path.join(f'{os.sep}'.join(sys.executable.split(os.sep)[:-1]), 'Library', 'share', 'gdal')

import os
import sys
import json
import time
import random
import shutil
import requests
import pandas as pd
import geopandas as gpd
import undetected_chromedriver as uc
from pathlib import Path
from datetime import date, datetime, timedelta, timezone
from geopy.geocoders import Nominatim

from utils import (
    load_progress,
    geocode_city,
    resolve_missing_locations,
    build_voronoi_lookup,
    get_unique_filename,
    get_unique_path,
    assign_snapshot,
    get_locations,
    parse_locations,
    build_legs,
    parse_transports,
    extract_location,
    parse_summary_panel,
    extract_transport,
    extract_cutoffs,
    extract_request_metadata,
    is_location_li,
    process_html_file,
    transform_html_to_json,
    batch_transform_processing_dir,
    build_canonical_record,
    get_unresolved,
    chrome_major,
)

def normalize_city_state(value):
    """Normalize 'boston, ma' -> 'Boston, MA'.
    Drops a trailing 2-letter country code ('norfolk, va, US' -> 'Norfolk, VA').
    """
    if not isinstance(value, str) or "," not in value:
        return value
    parts = [p.strip() for p in value.split(",")]
    if len(parts) >= 3 and len(parts[-1]) == 2 and parts[-1].isalpha():
        parts = parts[:-1]
    if len(parts) < 2:
        return value
    city = ", ".join(parts[:-1]).title()
    state = parts[-1].upper()
    return f"{city}, {state}"


def normalize_date(value):
    """Parse mixed CMA date formats and emit MM/DD/YYYY (zero-padded).
    Handles 'Tuesday, 16-JUN-2026', '06/23/2026', '01-MAY-2026, 09:00 PM'.
    Returns '' for empty/None; returns the original string if unparseable.
    """
    if not value:
        return ""
    parsed = pd.to_datetime(value, errors="coerce")
    if pd.isna(parsed):
        return value
    return parsed.strftime("%m/%d/%Y")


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


# --- Project root (Schedules/) ---
PROJECT_ROOT = Path(__file__).resolve().parents[3]

# --- Shared folders ---
DATA_DIR = PROJECT_ROOT / "data"
LOG_DIR = PROJECT_ROOT / "src" / "data" / "cma" / "log"
RAW_DIR = PROJECT_ROOT / "src" / "data" / "cma" / "raw"
PROCESSING_DIR = PROJECT_ROOT / "src" / "data" / "cma"
TABLES_DIR = PROJECT_ROOT / "src" / "data" / "tables"
CSV_DIR = PROJECT_ROOT / "src" / "data" / "cma" / "csvs"
CANONICAL_DIR = PROJECT_ROOT / "src" / "data" / "cma" / "canonical"
HTML_DIR = PROJECT_ROOT / "src" / "data" / "cma" / "html"
# --- Carrier-specific folder (cosco/) ---
CARRIER_DIR = Path(__file__).resolve().parent

# --- Ensure output dirs exist (gitignored, so a fresh clone lacks them) ---
for d in (LOG_DIR, RAW_DIR, PROCESSING_DIR, TABLES_DIR, CSV_DIR, CANONICAL_DIR, HTML_DIR):
    d.mkdir(parents=True, exist_ok=True)


run_timestamp = datetime.now(timezone.utc)
today = run_timestamp.date()
today_iso = today.strftime("%Y-%m-%d")   # for assign_snapshot
today_str = today.strftime("%m.%d.%y")   # for log filenames
query_timestamp = run_timestamp.strftime("%Y-%m-%dT%H:%M:%SZ")
filename_timestamp = run_timestamp.strftime("%Y-%m-%d_%H%M%S")   # Windows-safe

snapshot_date = assign_snapshot(today_iso)
progress_file = get_unique_filename(LOG_DIR / f"CMA{today_str}.csv")





# Log set up
logfile = get_unique_filename(LOG_DIR / f"CMA_run_{today_str}.log")
sys.stdout = open(logfile, "w", encoding="utf-8", buffering=1)  # auto-flush
sys.stderr = sys.stdout

# --- Inputs (shared data) ---
quotes_file = DATA_DIR / "quotes.csv"
locations_file = DATA_DIR / "locations.csv"

# --- Inputs (carrier-specific) ---
voronoi_file = CARRIER_DIR / "assets" / "cma_yards.geojson"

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

quotes = quotes_progress

# Ensure tracking columns exist
if "LastCY" not in quotes.columns:
    quotes["LastCY"] = None
if "status" not in quotes.columns:
    quotes["status"] = "pending"
if "result_file" not in quotes.columns:
    quotes["result_file"] = None

quotes["result_file"] = quotes["result_file"].astype("string")



# Session generator


def create_new_cma_session(headless=False):
    import undetected_chromedriver as uc
    import requests
    import time

    options = uc.ChromeOptions()
    if headless:
        options.headless = True
        options.add_argument("--window-size=1920,1080")

    # Detected at runtime; Chrome auto-updates, so a pinned major eventually breaks.
    driver = uc.Chrome(options=options, version_main=chrome_major())

    try:
        driver.get("https://www.cma-cgm.com/")
        time.sleep(4)
        driver.get("https://www.cma-cgm.com/ebusiness/schedules/routing-finder")
        time.sleep(7)

        headers = driver.execute_script("""
            return {
                "user-agent": navigator.userAgent,
                "accept-language": navigator.language || "en-US"
            };
        """)
        headers.update({
            "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "cache-control": "max-age=0",
            "content-type": "application/x-www-form-urlencoded",
            "origin": "https://www.cma-cgm.com",
            "referer": "https://www.cma-cgm.com/ebusiness/schedules/routing-finder",
        })

        cookies = {c["name"]: c["value"] for c in driver.get_cookies()}

        # --- create requests.Session() ---
        session = requests.Session()
        session.headers.update(headers)
        for k, v in cookies.items():
            session.cookies.set(k, v)

        return session  # ✅ return a Session, not tuple

    finally:
        driver.quit()

from bs4 import BeautifulSoup

today = date.today()                       # LOCAL date -> query window (SearchDate)
fromDate = today.strftime("%d-%b-%Y")
cities_file = CARRIER_DIR / "assets" / "cma_cities.json"

CMA_URL = "https://www.cma-cgm.com/ebusiness/schedules/routing-finder"

# Cadence tightened ~3.3x (was (3,8)), same proportion as the v2 scripts.
DELAY_RANGE = (0.9, 2.4)

# Sweep retry (like the v2 scripts): a stalled/failed response requeues for a later
# sweep instead of being silently dropped; a valid OK response with no schedules is a
# terminal 'no_records', cleanly distinct from a failure.
MAX_SWEEPS = 6                             # initial pass + up to 5 requeue sweeps
SWEEP_COOLDOWNS = [30, 60, 120, 240, 480]  # seconds before each requeue sweep

# ⚠️ CMA auth session only lasts ~20 requests before it starts 403ing, so recreate it
# every CALLS_PER_SESSION (proactive) and on a 403 (reactive) — matches CMA v2. (This
# replaces v1's older 50-call same-session cooldown, which assumed a ~70-call budget.)
CALLS_PER_SESSION = 17


def _new_session(state, stats, reason):
    """(Re)create the CMA session and reset the per-session call counter."""
    print(f"🔄 (Re)creating CMA session — {reason} (auth ~20-call limit)...")
    try:
        if state.get("session") is not None:
            state["session"].close()
    except Exception:
        pass
    state["session"] = create_new_cma_session()
    state["calls"] = 0
    stats["sessions"] += 1


def _pace():
    s = random.uniform(*DELAY_RANGE)
    print(f"⏳ Sleeping {s:.2f}s")
    time.sleep(s)


def _has_schedules(html_text):
    """True if the 200 HTML actually carries route cards — the same selector the
    transform uses. Lets us tell an OK-but-empty result from a real failure."""
    try:
        return len(BeautifulSoup(html_text, "lxml").select("article.card-route-horizontal")) > 0
    except Exception:
        # If parsing hiccups, fall back to a cheap substring check.
        return "card-route-horizontal" in html_text


def _scrape_pair(idx, row, state, stats):
    """Query one quote (its POL x LastCY location combos). Save the HTML per combo that
    returns schedules. Session recreated every CALLS_PER_SESSION calls + on 403.

    Returns status:
      'done'              -> at least one combo saved a 200 HTML with schedules
      'no_records'        -> every combo returned a valid 200 with NO schedules
      'skipped_not_found' -> POL or LastCY has no CMA location
      'pending'           -> a combo hit a TRANSIENT failure (403 / 429 / 5xx / timeout) — requeue
      'error'             -> no 200 at all and nothing transient (unexpected)
    """
    pol_name = row["Port of Loading"]
    pod_name = row["LastCY"]
    print(f"[{idx}] POL='{pol_name}' | LastCY='{pod_name}'")
    pol_locations = get_locations(pol_name)
    pod_locations = get_locations(pod_name)

    if not pol_locations or not pod_locations:
        print(f"⚠️ Missing CMA locations for {pol_name} or {pod_name}")
        return "skipped_not_found"

    saved_any = empty_any = transient_any = False
    for pol in pol_locations:
        for pod in pod_locations:
            safe_pol = pol_name.replace(" ", "_").replace(",", "").lower()
            safe_pod = pod["placeName"].replace(" ", "_").replace(",", "").lower()
            out_file = PROCESSING_DIR / f"cma_{idx}_{safe_pol}_{safe_pod}.html"
            if out_file.exists():
                saved_any = True          # already scraped this combo this run (idempotent requeue)
                continue

            if state["calls"] >= CALLS_PER_SESSION:
                _new_session(state, stats, f"reached {state['calls']} calls")

            payload = {
                "ActualPOLDescription": pol["description"],
                "ActualPODDescription": pod["description"],
                "ActualPOLType": pol["type"],
                "ActualPODType": pod["type"],
                "polDescription": pol["description"],
                "podDescription": pod["description"],
                "IsDeparture": "True",
                "SearchDate": fromDate,
                "searchRange": "5",
            }
            if pod["type"].startswith("Ramp"):
                payload["podType"] = "Ramp"

            stats["calls"] += 1
            state["calls"] += 1
            try:
                response = state["session"].post(CMA_URL, data=payload, timeout=30)
            except Exception as e:
                print(f"💥 {pol_name} → {pod['placeName']}: {e} (transient → requeue)")
                transient_any = True
                _pace()
                continue

            code = response.status_code
            print(f"📡 {pol_name} → {pod['placeName']}: {code}")
            if code == 200:
                if _has_schedules(response.text):
                    meta_comment = (
                        "<!-- "
                        f"POL={pol_name} | LastCY={pod['placeName']} | "
                        f"FinalDestination={row.get('Final Destination')} | OFQ={row.get('ID')} | "
                        f"snapshot_date={snapshot_date} | query_date={query_timestamp}"
                        " -->\n"
                    )
                    out_file.write_text(meta_comment + response.text, encoding="utf-8")
                    print(f"  ✅ saved {out_file.name} (has schedules)")
                    saved_any = True
                else:
                    print("  ◽ 200 but no schedules (no_records)")
                    empty_any = True
            elif code == 403:
                print("  ⛔ 403 — CMA blocked; re-creating session and requeuing")
                transient_any = True
                _new_session(state, stats, "403 block")
            elif code == 429 or code >= 500:
                print(f"  ⚠️ {code} (transient → requeue)")
                transient_any = True
            # else: other 4xx — skip this combo

            _pace()

    if transient_any:
        return "pending"
    if saved_any:
        return "done"
    if empty_any:
        return "no_records"
    return "error"


def _log_run_stats(quotes, stats, elapsed):
    """Run summary to the log: totals, wall-clock, throughput, session re-creations."""
    def _n(pred):
        return int(sum(1 for i in quotes.index if pred(quotes.at[i, "status"])))

    calls = stats["calls"]
    done = _n(lambda s: s == "done")
    no_records = _n(lambda s: s == "no_records")
    skipped = _n(lambda s: s == "skipped_not_found")
    pending = _n(lambda s: s == "pending")
    errors = _n(lambda s: s == "error")

    mins = elapsed / 60
    per_min = calls / mins if mins > 0 else 0.0
    min_per_100 = (mins / calls * 100) if calls > 0 else 0.0

    print("\n" + "=" * 48)
    print("RUN STATS")
    print("=" * 48)
    print(f"  quotes          : {len(quotes)} total")
    print(f"    done          : {done}")
    print(f"    no_records    : {no_records}")
    print(f"    skipped       : {skipped}")
    print(f"    error         : {errors}")
    print(f"    pending(left) : {pending}")
    print(f"  API calls       : {calls}  (a quote can fan out to several POL/POD combos)")
    print(f"  sessions used   : {stats['sessions']}  (re-created every {CALLS_PER_SESSION} calls / on 403)")
    print(f"  scrape elapsed  : {elapsed:.1f}s  ({mins:.2f} min)")
    print(f"  throughput      : {per_min:.1f} calls/min")
    print(f"                    {min_per_100:.2f} min per 100 calls")
    print("=" * 48)
    if pending:
        print(f"⚠️ {pending} quote(s) still pending after {MAX_SWEEPS} sweeps (no HTML saved for them).")


def scrape_quotes(quotes, state):
    """Multi-sweep drain of the pending quotes (the v2 retry model). Transient failures
    (403 / 429 / 5xx / timeout) requeue for the next sweep after an escalating cooldown;
    a whole sweep that resolves nothing aborts (CMA hard-blocking)."""
    stats = {"calls": 0, "sessions": 1}    # sessions: incremented on each re-create (1 = the initial)
    t0 = time.perf_counter()

    for sweep in range(1, MAX_SWEEPS + 1):
        pending_idx = [i for i in quotes.index if quotes.at[i, "status"] == "pending"]
        if not pending_idx:
            break
        print(f"\n--- sweep {sweep}/{MAX_SWEEPS}: {len(pending_idx)} pending quote(s) ---")
        resolved = 0
        for idx in pending_idx:
            status = _scrape_pair(idx, quotes.loc[idx], state, stats)
            quotes.at[idx, "status"] = status
            if status != "pending":
                resolved += 1

        still = sum(1 for i in quotes.index if quotes.at[i, "status"] == "pending")
        print(f"--- sweep {sweep} done: {resolved} resolved, {still} still pending ---")
        if still == 0:
            break
        if resolved == 0:
            print(f"🛑 zero progress this sweep — CMA blocking; stopping with {still} pending.")
            break
        if sweep < MAX_SWEEPS:
            cd = SWEEP_COOLDOWNS[min(sweep - 1, len(SWEEP_COOLDOWNS) - 1)]
            print(f"😴 cooldown {cd}s before requeue sweep {sweep + 1}...")
            time.sleep(cd)

    _log_run_stats(quotes, stats, time.perf_counter() - t0)


# === MAIN LOOP (sweep-driven) ===
state = {"session": create_new_cma_session(), "calls": 0}   # initial CMA auth session
try:
    scrape_quotes(quotes, state)
    print("🏁 All done.")
except (Exception, KeyboardInterrupt) as e:
    crash_file = get_unique_filename(progress_file.with_stem(progress_file.stem + "_CRASH"))
    safe_to_csv(quotes, crash_file, index=False)
    print(f"💥 Run failed: {e}")
    print(f"📋 Partial progress saved to: {crash_file}")
    raise
finally:
    try:
        state["session"].close()
    except Exception:
        pass


# === AFTER CMA MAIN LOOP ===
batch_transform_processing_dir(PROCESSING_DIR, HTML_DIR)


def build_schedule_dataframe(processing_dir):
    """
    Reads all CMA_*.json files from processing_dir,
    extracts schedule data, and returns a combined DataFrame.
    """
    records = []

    for file in os.listdir(processing_dir):
        if not file.endswith(".json"):
            continue

        full_path = os.path.join(processing_dir, file)
        with open(full_path, "r", encoding="utf-8") as infile:
            data = json.load(infile)

        carrier = "CMA"

        # --- Wrapper-level fields ---
        request = data.get("request", {})
        port_of_loading = request.get("POL")
        last_cy = normalize_city_state(request.get("LastCY"))
        final_destination = request.get("FinalDestination")

        query_date_raw = request.get("query_date")
        snapshot_date_raw = request.get("snapshot_date")

        query_date = (
            pd.to_datetime(query_date_raw).strftime("%m/%d/%Y %H:%M:%S")
            if query_date_raw else ""
        )
        period = (
            pd.to_datetime(snapshot_date_raw).strftime("%m/%d/%Y")
            if snapshot_date_raw else ""
        )

        for schedule in data.get("schedules", []):
            legs = schedule.get("legs", [])
            summary = schedule.get("summary", {})
            cutoffs = schedule.get("cutoffs", {})

            # --- Maritime legs ---
            maritime_legs = [
                l for l in legs
                if l.get("transport", {}).get("mode") == "Maritime"
            ]
            maritime_count = len(maritime_legs)

            # --- Transport Type ---
            if maritime_count == 1:
                transport_type = "Direct"
            elif maritime_count > 1:
                transport_type = f"{maritime_count - 1} TS"
            else:
                transport_type = ""

            # --- Mother Vessel (first maritime leg) ---
            mother_vessel = (
                maritime_legs[0]["transport"].get("vessel")
                if maritime_count >= 1 else ""
            )

            # --- TS Vessel(s) ---
            ts_vessels = ""
            if maritime_count > 1:
                ts_vessels = "-".join(
                    l["transport"].get("vessel")
                    for l in maritime_legs[1:]
                    if l["transport"].get("vessel")
                )

            # --- TS Port(s) ---
            ts_ports = ""
            if maritime_count > 1:
                ts_ports = "-".join(
                    l["location"].get("city")
                    for l in maritime_legs[1:]
                    if l["location"].get("city")
                )

            # --- Last leg logic (POD + POD ETA) ---
            last_leg = legs[-1] if legs else None

            if last_leg and last_leg.get("transport", {}).get("mode") != "Maritime":
                port_of_discharge = normalize_city_state(last_leg.get("location", {}).get("city", ""))
                pod_eta = normalize_date(last_leg.get("location", {}).get("etd", ""))
            else:
                port_of_discharge = last_cy
                pod_eta = normalize_date(summary.get("eta", ""))

            # --- ETD & ETA ---
            etd = summary.get("etd", "")
            eta = summary.get("eta", "")

            # --- Cut-Off Date (Port) ---
            cut_off_date = normalize_date(cutoffs.get("Port", ""))

            # --- Build record ---
            record = {
                "Carrier": carrier,
                "Port of Loading": port_of_loading,
                "Port of Discharge": port_of_discharge,
                "Last CY": last_cy,
                "Final Destination": final_destination,
                "Query Date": query_date,
                "Period": period,
                "ETD": etd,
                "ETA": eta,
                "POD ETA": pod_eta,
                "Transit Time": summary.get("transit_days"),
                "Transport Type": transport_type,
                "TS Port(s)": ts_ports,
                "Mother Vessel": mother_vessel,
                "TS Vessel(s)": ts_vessels,
                "Cut-Off Date": cut_off_date,
            }

            records.append(record)

    # --- Consistent column order (same as HPL) ---
    cols = [
        "Carrier",
        "Port of Loading",
        "Port of Discharge",
        "Last CY",
        "Final Destination",
        "Query Date",
        "Period",
        "ETD",
        "ETA",
        "POD ETA",
        "Transit Time",
        "Transport Type",
        "TS Port(s)",
        "Mother Vessel",
        "TS Vessel(s)",
        "Cut-Off Date",
    ]

    return pd.DataFrame(records, columns=cols)


# --- Collect canonical records (CSV is built separately to preserve current format) ---
all_canonical = []
for file in os.listdir(PROCESSING_DIR):
    if not file.endswith(".json") or not file.startswith("cma_"):
        continue
    full_path = os.path.join(PROCESSING_DIR, file)
    rec = build_canonical_record(full_path)
    if rec is not None:
        all_canonical.append(rec)

# --- Log any ports that couldn't be resolved against world_ports (see common/portdb.py) ---
unresolved = get_unresolved()
if unresolved:
    uf = get_unique_filename(LOG_DIR / f"CMA_unresolved_ports_{today_str}.csv")
    safe_to_csv(pd.DataFrame({"raw_port": unresolved}), uf, index=False)
    print(f"⚠️ {len(unresolved)} unresolved port(s) → {uf}")

try:
    # --- STEP 1: CSV (unchanged format — same column order as HPL/MSK) ---
    df = build_schedule_dataframe(PROCESSING_DIR)
    output_file = get_unique_filename(CSV_DIR / f"CMA_{filename_timestamp}.csv")
    safe_to_csv(df, output_file, index=False, encoding="utf-8-sig")

    print(f"✅ Combined CSV created: {output_file}")
    print(df.head())

    # --- STEP 2: Canonical JSONs (one per query) with rollback on failure ---
    written_canonical = []
    try:
        for rec in all_canonical:
            pol5 = (rec["port_of_loading"] or "").replace(" ", "")[:5]
            last5 = (rec["last_cy"] or "").replace(" ", "")[:5]
            out = get_unique_path(CANONICAL_DIR / f"CMA_{pol5}_{last5}_{filename_timestamp}.json")
            with open(out, "w", encoding="utf-8") as f:
                json.dump(rec, f, indent=2, default=str)
            written_canonical.append(out)
    except Exception:
        for p in written_canonical:
            p.unlink(missing_ok=True)
        raise

    print(f"✅ Wrote {len(written_canonical)} canonical JSON(s) → {CANONICAL_DIR}")

    # --- STEP 3: Both outputs succeeded → archive raw JSONs ---
    for file in os.listdir(PROCESSING_DIR):
        if file.startswith("cma_") and file.endswith(".json"):
            src = PROCESSING_DIR / file
            dst = get_unique_path(RAW_DIR / file)
            shutil.move(src, dst)
            print(f"📦 Moved {file} → {dst}")

    print("✅ All JSONs archived to RAW_DIR.")

    # --- Ingest newly written canonicals into Supabase (only new ones; ledger-tracked) ---
    try:
        sys.path.insert(0, str(PROJECT_ROOT / "src"))
        from ingest.ingest import ingest_new_canonicals
        ingest_new_canonicals("CMA")
    except Exception as e:
        # Ingestion is best-effort and crash-safe (re-runs retry un-ledgered files);
        # never let it sink an otherwise-successful scrape.
        print(f"⚠️ Supabase ingestion step failed (non-fatal): {e}")

except Exception as e:
    print(f"❌ Transform failed. JSONs kept in {PROCESSING_DIR}.")
    print("Error:", e)

