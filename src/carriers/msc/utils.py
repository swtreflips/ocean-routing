from pathlib import Path
from datetime import datetime
import calendar
import sys
import pandas as pd
import geopandas as gpd
from geopy.geocoders import Nominatim
import json
import hashlib

# Make the shared `src/` packages importable (portdb resolver lives in src/common).
_SRC = Path(__file__).resolve().parents[2]            # ocean-routing/src
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))
from common.portdb import normalize_ports, get_unresolved, resolve_by_unlocode  # noqa: E402


def _trim_vessel(raw):
    """Strip the trailing voyage code from an MSC vessel string.

    MSC consistently emits the vessel and voyage as 'VESSELNAME/VOYAGE'
    (e.g. 'MSC AMEERA III/HV624R' -> 'MSC AMEERA III'). 100% of distinct
    MSC vessel strings surveyed (297 across 3506 occurrences) use this
    exact shape, with exactly one '/' per string -- the split is therefore
    unambiguous. The 'TBN/TBN' placeholder (To Be Named -- vessel not yet
    assigned) becomes 'TBN'.

        'MSC AMEERA III/HV624R' -> 'MSC AMEERA III'
        'ANTWERP/81E'           -> 'ANTWERP'
        'JADE I/8E'             -> 'JADE I'   (model number preserved)
        'TBN/TBN'               -> 'TBN'
    """
    if not raw or not isinstance(raw, str):
        return raw
    if "/" in raw:
        return raw.split("/", 1)[0].strip()
    return raw


CARRIER_DIR = Path(__file__).resolve().parent

# === LOAD DATA ===
with open(CARRIER_DIR / "assets" / "msc_cities.json", "r", encoding="utf-8") as f:
    hapag_cities = json.load(f)

# === PORT NORMALIZATION (see NORM.md) ===
PORT_NAMES = [
    "Charleston, SC",
    "Houston, TX",
    "Los Angeles, CA",
    "Miami, FL",
    "New Orleans, LA",
    "New York, NY",
    "Norfolk, VA",
    "Oakland, CA",
    "Savannah, GA",
    "Tampa, FL",
    "Jacksonville, FL",
    "Mobile, AL",
    "Tacoma, WA",
    "Philadelphia, PA",
    "Boston, MA",
    "Long Beach, CA",
    "Seattle, WA",
    "Baltimore, MD",
    "Prince Rupert, BC",
    "Vancouver, BC",
    "Port Everglades, FL"
]
_PORT_LOOKUP = {p.lower(): p for p in PORT_NAMES}
_PORT_LOOKUP.update({p.split(",", 1)[0].strip().lower(): p for p in PORT_NAMES})


def normalize_pod(pod):
    """
    Normalize a port string to 'City Title Case, ST'.

    1. Lookup against PORT_NAMES (case-insensitive; accepts bare 'city'
       or full 'city, st').
    2. Fallback: if the value has a 2-letter state suffix, title-case
       the city and uppercase the state code.
    3. Otherwise title-case the whole value.

    Empty / None passes through unchanged.
    """
    if not pod:
        return pod
    raw = str(pod).strip()
    hit = _PORT_LOOKUP.get(raw.lower())
    if hit:
        return hit
    if "," in raw:
        city, _, state = raw.rpartition(",")
        state = state.strip().upper()
        if len(state) == 2 and state.isalpha():
            return f"{city.strip().title()}, {state}"
    return raw.title()

# Functions
def get_month_periods(year, month): 
    """Return reference dates for a given month: start, mid, end.""" 
    start = datetime(year, month, 1) 
    mid = datetime(year, month, 15) 
    last_day = calendar.monthrange(year, month)[1] 
    end = datetime(year, month, last_day) 
    return {'start': start, 'mid': mid, 'end': end}

def assign_snapshot(date_input):
    """
    Assign a snapshot period to a given date.
    - If within 5 days of the 1st → snap to that 1st.
    - If within 5 days of the 15th → snap to the 15th.
    - If day >= 28 → snap to the 1st of next month.
    - Otherwise → keep the original date.
    """
    date_input = datetime.strptime(date_input, '%Y-%m-%d')
    
    year, month = date_input.year, date_input.month
    periods = get_month_periods(year, month)

    # Snap near the 1st (only if in first 5 days of the month)
    if 1 <= date_input.day <= 5:
        return periods['start'].date()

    # Snap near the 15th
    if abs((date_input - periods['mid']).days) <= 5:
        return periods['mid'].date()

    # Snap to 1st of next month if late in month
    if date_input.day >= 28:
        if month == 12:
            return datetime(year + 1, 1, 1).date()
        else:
            return datetime(year, month + 1, 1).date()

    # Otherwise, keep original date
    return date_input.date()

def load_progress(quotes_file, progress_file):
    """
    Load existing progress file if it exists, otherwise 
    initialize from quotes.csv with the required columns.
    """
    if progress_file.exists():
        # Continue from saved progress
        quotes_progress = pd.read_csv(progress_file)
    else:
        # First run → start from quotes.csv
        quotes_progress = pd.read_csv(quotes_file).copy()

        if "LastCY" not in quotes_progress.columns:
            quotes_progress["LastCY"] = None

        if "status" not in quotes_progress.columns:
            quotes_progress["status"] = "pending"

        if "result_file" not in quotes_progress.columns:
            quotes_progress["result_file"] = None

    return quotes_progress


def get_unique_path(base_path: Path) -> Path:
    """
    Ensure the path is unique by appending (1), (2)... if needed.
    Example: file.json -> file(1).json -> file(2).json
    """
    if not base_path.exists():
        return base_path

    stem = base_path.stem
    suffix = base_path.suffix
    parent = base_path.parent

    counter = 1
    while True:
        new_name = f"{stem}({counter}){suffix}"
        candidate = parent / new_name
        if not candidate.exists():
            return candidate
        counter += 1

def get_unique_filename(base_path: Path) -> Path:
    """
    Ensure unique filename by appending A, B, C... if file exists.
    Example: COSCO09.22.25.csv -> COSCO09.22.25B.csv -> COSCO09.22.25C.csv
    """
    if not base_path.exists():
        return base_path
    
    stem = base_path.stem  # e.g. "COSCO09.22.25"
    suffix = base_path.suffix  # ".csv"
    
    letter = ord("A")
    while True:
        new_file = base_path.with_name(f"{stem}{chr(letter)}{suffix}")
        if not new_file.exists():
            return new_file
        letter += 1



def geocode_city(city_name, geolocator):
    """Return lat/lon for a city name using Nominatim."""
    try:
        loc = geolocator.geocode(f"{city_name}, USA")
        if loc:
            return loc.latitude, loc.longitude
    except Exception as e:
        print(f"Geocoding failed for {city_name}: {e}")
    return None, None

def resolve_missing_locations(quotes_progress, locations, locations_file, geocode_fn, geolocator):
    """
    Ensure all destinations in quotes_progress exist in locations.
    If missing, attempt to geocode and update the locations file.
    
    Returns:
        pd.DataFrame: Updated locations dataframe
    """
    # Only consider real (non-null) destinations. NaN/empty rows are valid in
    # quotes.csv (option 2: POL + LastCY already populated, no Voronoi needed)
    # — they must not be sent to the geocoder as the string "nan".
    dest_series = quotes_progress["Final Destination"].dropna()
    dest_present = {d for d in dest_series.unique() if str(d).strip()}
    missing = dest_present - set(locations["Place of Discharge"].dropna().unique())

    for city in missing:
        lat, lon = geocode_fn(city, geolocator)
        if lat and lon:
            print(f"✅ Geocoded {city}: {lat}, {lon}")
            new_row = pd.DataFrame([{
                "Place of Discharge": city,
                "Latitude": lat,
                "Longitude": lon,
                "Type": "Geocoded"
            }])
            locations = pd.concat([locations, new_row], ignore_index=True)
        else:
            print(f"⚠️ Could not geocode {city}")

    # Save & reload for consistency
    locations.to_csv(locations_file, index=False)
    updated_locations = pd.read_csv(locations_file)
    return updated_locations


def build_voronoi_lookup(quotes_progress, locations, gdf_voronoi):
    """
    Build a lookup dict mapping Final Destination -> CityYard 
    by spatially joining destinations with Voronoi polygons.
    
    Args:
        quotes_progress (pd.DataFrame): Quotes progress dataframe.
        locations (pd.DataFrame): Locations with lat/lon.
        gdf_voronoi (gpd.GeoDataFrame): Voronoi polygons with 'CityYard'.
    
    Returns:
        dict: {Final Destination: CityYard}
    """
    # Step 1: Deduplicate destinations.
    # Drop rows where Final Destination is empty — those rows are using the
    # "LastCY filled directly" workflow and don't need a Voronoi lookup. If
    # nothing is left, return an empty mapping so main.py's apply() falls
    # through to the existing LastCY for every row.
    unique_dest = quotes_progress[["Final Destination"]].dropna().drop_duplicates()
    if unique_dest.empty:
        return {}

    # Step 2: Attach coordinates from locations (coerce keys to str for safe merge)
    unique_dest["Final Destination"] = unique_dest["Final Destination"].astype(str)
    locations = locations.copy()
    locations["Place of Discharge"] = locations["Place of Discharge"].astype(str)
    unique_dest = unique_dest.merge(
        locations,
        left_on="Final Destination",
        right_on="Place of Discharge",
        how="left"
    )

    # Step 3: Convert to GeoDataFrame and reproject to Voronoi CRS
    gdf_unique = gpd.GeoDataFrame(
        unique_dest,
        geometry=gpd.points_from_xy(unique_dest["Longitude"], unique_dest["Latitude"]),
        crs="EPSG:4326"
    )

    # Only reproject if different
    if gdf_voronoi.crs and gdf_voronoi.crs != gdf_unique.crs:
        gdf_unique = gdf_unique.to_crs(gdf_voronoi.crs)

    # Step 4: Spatial join with Voronoi polygons
    dest_with_yard = gpd.sjoin(
        gdf_unique, gdf_voronoi,
        how="left",
        predicate="within"
    )

    # Step 5: Build lookup dict
    lookup = dest_with_yard.set_index("Final Destination")["CityYard"].to_dict()

    return lookup


# === HELPERS ===
def get_locations(name):
    """
    Return a list of dicts like:
    [{"name": "MIAMI, FL", "code": "USMIA"}, {"name": "FORT LAUDERDALE, FL", "code": "USFLL"}]
    Handles single or multiple entries.
    """
    entry = hapag_cities.get(name)
    if isinstance(entry, list):
        return [
            {"name": e.get("businessLocationName"), "code": e.get("businessLocode")}
            for e in entry if e.get("businessLocode")
        ]
    elif isinstance(entry, dict):
        return [{"name": entry.get("businessLocationName"), "code": entry.get("businessLocode")}]
    return []


# === CANONICAL TRANSFORMATION HELPERS ===

def _iso_date_or_none(value):
    """Accept None, ISO date, or ISO datetime ('YYYY-MM-DDTHH:MM:SS' or with space). Return ISO date or None."""
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    date_part = s.split("T", 1)[0].split(" ", 1)[0]
    try:
        datetime.strptime(date_part, "%Y-%m-%d")
        return date_part
    except ValueError:
        return None


def _to_int_or_none(value):
    """int(float(value)) on success, None on None / non-numeric."""
    if value is None:
        return None
    try:
        return int(float(value))
    except (ValueError, TypeError):
        return None


def _schedule_uuid(carrier, pol, pod, etd_iso, mother_vessel, raw_schedule_id):
    """Deterministic 16-char hex id for one schedule (Supabase upsert-safe)."""
    fields = [carrier, pol, pod, etd_iso, mother_vessel, raw_schedule_id]
    key = "|".join("" if v is None else str(v) for v in fields)
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def _query_uuid(carrier, pol, last_cy, query_date):
    """Deterministic 16-char hex id for a whole query (top-level canonical id)."""
    fields = [carrier, pol, last_cy, query_date]
    key = "|".join("" if v is None else str(v) for v in fields)
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def _msc_parse_transit_days(s):
    """Parse '14 days' -> 14. Returns None if unparseable."""
    if not s:
        return None
    try:
        return int(str(s).strip().split()[0])
    except (ValueError, IndexError):
        return None


def _msc_parse_cutoff(s):
    """Parse 'Mon 2nd Feb 2026 10:00' -> '2026-02-02'. Returns None if unparseable."""
    if not s:
        return None
    parts = str(s).split()
    if len(parts) < 5:
        return None
    day = "".join(c for c in parts[1] if c.isdigit())
    if not day:
        return None
    try:
        return datetime.strptime(f"{day} {parts[2]} {parts[3]}", "%d %b %Y").strftime("%Y-%m-%d")
    except ValueError:
        return None


# Keywords in MSC vessel names that mark a leg as non-ocean (ground transport).
# MSC encodes Panama Canal land-bridge transfers as a fake vessel called "MSC TRUCK".
_MSC_GROUND_KEYWORDS = ("TRUCK", "RAIL", "ROAD", "DRAY")


def _msc_is_ocean(vessel_name):
    """Ocean if the vessel name doesn't contain a ground-mode keyword. TBN (To Be Named) stays ocean."""
    vn = (vessel_name or "").upper()
    return not any(kw in vn for kw in _MSC_GROUND_KEYWORDS)


def _msc_ground_label(vessel_name):
    """Map MSC ground 'vessel' names to short labels (matches ONE/MSK convention)."""
    vn = (vessel_name or "").upper()
    for kw, label in (("TRUCK", "TRUCK"), ("RAIL", "RAIL"), ("ROAD", "TRUCK"), ("DRAY", "TRUCK")):
        if kw in vn:
            return label
    return vn or "GROUND"


def _msc_leg_label(vessel_name, voyage_no):
    """For ocean legs return 'VESSEL/VOYAGE'; for ground legs return the short mode label."""
    if _msc_is_ocean(vessel_name):
        return f"{vessel_name or ''}/{voyage_no or ''}".strip(" /")
    return _msc_ground_label(vessel_name)


def _msc_legs(route):
    """
    Normalize an MSC route's port-event leg array into a clean voyage list:
      [{pol, pod, label, is_ocean, etd, eta}, ...]

    MSC's `RouteScheduleLegDetails` represents port events, not voyages. The vessel
    info on leg[i] is the one DEPARTING that port. The last leg is an arrival-only
    marker with no vessel. So for N port events we get N-1 voyages (or 1 if N==1).
    """
    raw_legs = sorted(route.get("RouteScheduleLegDetails", []) or [],
                      key=lambda l: l.get("LegSequence", 0))

    def port(leg_dict, which):
        """Port name for a leg, preferring MSC's UN/LOCODE over its port name.

        MSC supplies <which>PortUNCode alongside <which>PortName on every leg. The
        code identifies the port outright; the name does not. 'MANZANILLO' alone is
        MXZLO (Mexico, Pacific) or PAMIT (Panama, Caribbean) -- 2,900 km apart, and
        name matching cannot choose. Resolving the code here means ts_ports,
        route_ports and the CSV all inherit the right answer, because they are all
        derived from these leg dicts.

        Falls back to the raw name when the code is absent or unknown to the port
        db, so downstream normalize_ports() still applies and anything genuinely
        unresolvable still lands in the unresolved log.
        """
        if not leg_dict:
            return None
        name = leg_dict.get(which + "PortName")
        # MSC spells the arrival id 'ArrivalPortPortId' but the code 'ArrivalPortUNCode'.
        return resolve_by_unlocode(leg_dict.get(which + "PortUNCode")) or name
    n = len(raw_legs)
    if n == 0:
        return []
    if n == 1:
        leg = raw_legs[0]
        v = leg.get("Vessel") or {}
        vname = v.get("VesselName") or ""
        return [{
            "pol": port(leg, "Departure"),
            "pod": port(leg, "Arrival"),
            "label": _msc_leg_label(vname, leg.get("DepartureVoyageNo")),
            "is_ocean": _msc_is_ocean(vname),
            "etd": leg.get("EstimatedDepartureTime"),
            "eta": leg.get("EstimatedArrivalTime"),
        }]
    out = []
    for i in range(n - 1):
        leg = raw_legs[i]
        nxt = raw_legs[i + 1]
        v = leg.get("Vessel") or {}
        vname = v.get("VesselName") or ""
        out.append({
            "pol": port(leg, "Departure"),
            "pod": port(nxt, "Arrival") or port(nxt, "Departure"),
            "label": _msc_leg_label(vname, leg.get("DepartureVoyageNo")),
            "is_ocean": _msc_is_ocean(vname),
            "etd": leg.get("EstimatedDepartureTime"),
            "eta": nxt.get("EstimatedArrivalTime"),
        })
    return out


def _msc_legs_summary(legs):
    """
    Returns (transport_type, mother_vessel, ts_ports, ts_vessels,
             route_ports, vessel_sequence).

    Visible chain is ocean-only: every non-ocean leg (pre-ocean drayage,
    mid-route ground transfers like a Panama land-bridge, post-ocean inland
    delivery) is dropped from route_ports and vessel_sequence. Post-ocean
    inland is implicitly signaled downstream by `port_of_discharge != last_cy`.

    Invariants (when there is at least one ocean leg):
      len(vessel_sequence) == ocean_legs == transshipments + 1
      len(route_ports)     == ocean_legs + 1
      len(ts_ports)        == ocean_legs - 1 == transshipments
    """
    if not legs:
        return "Direct", None, [], [], [], []

    ocean = [lg for lg in legs if lg["is_ocean"]]
    n_ocean = len(ocean)

    if n_ocean == 0:
        return "Direct", None, [], [], [], []

    transport_type = "Direct" if n_ocean == 1 else f"{n_ocean - 1} TS"
    mother_vessel = ocean[0]["label"] or None
    ts_ports = [lg["pod"] for lg in ocean[:-1]]
    ts_vessels = [lg["label"] for lg in ocean[1:]]
    route_ports = [ocean[0]["pol"]] + [lg["pod"] for lg in ocean]
    vessel_sequence = [lg["label"] for lg in ocean]

    return transport_type, mother_vessel, ts_ports, ts_vessels, route_ports, vessel_sequence


def build_schedule_rows(file_path):
    """
    Read a wrapped MSC JSON and return flat CSV rows (one per Route).
    Uses the ocean-only TS rule, so MSC TRUCK Panama Canal crossings don't
    inflate the TS count.
    """
    with open(file_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    if not data.get("Data"):
        return []

    query_date_raw = data.get("query_date", "")
    query_date = (
        pd.to_datetime(query_date_raw).strftime("%m/%d/%Y %H:%M:%S")
        if query_date_raw else ""
    )

    wrap = {
        "Carrier": "MSC",
        "Port of Loading": data.get("PortOfLoading", ""),
        "Last CY": normalize_pod(data.get("LastCY", "")),
        "Final Destination": data.get("FinalDestination", ""),
        "Query Date": query_date,
        "Period": data.get("snapshot_date", ""),
    }

    rows = []
    for schedule in data.get("Data", []) or []:
        for route in schedule.get("Routes", []) or []:
            legs = _msc_legs(route)
            if not legs:
                continue
            transport_type, mother_vessel, ts_ports, ts_vessels, _, _ = _msc_legs_summary(legs)

            ocean = [lg for lg in legs if lg["is_ocean"]]
            pod = normalize_pod(ocean[-1]["pod"] if ocean else legs[-1]["pod"])
            pod_eta = _iso_date_or_none(ocean[-1]["eta"] if ocean else None)
            etd = _iso_date_or_none(legs[0]["etd"])
            eta = _iso_date_or_none(legs[-1]["eta"])
            cutoff_iso = _msc_parse_cutoff((route.get("CutOffs") or {}).get("ShippingInstructionsCutOffDate"))

            rows.append({
                **wrap,
                "Port of Discharge": pod or "",
                "ETD": etd or "",
                "ETA": eta or "",
                "POD ETA": pod_eta or "",
                "Transit Time": _msc_parse_transit_days(route.get("TotalTransitTime")),
                "Transport Type": transport_type,
                "TS Port(s)": " - ".join(p or "" for p in ts_ports),
                "Mother Vessel": mother_vessel or "",
                "TS Vessel(s)": " - ".join(v or "" for v in ts_vessels),
                "Cut-Off Date": cutoff_iso or "",
            })
    return rows


def build_canonical_record(file_path):
    """
    Read a wrapped MSC JSON and return ONE canonical record per query with routes
    nested under `schedules`. Returns None if no usable routes.
    """
    with open(file_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    if not data.get("Data"):
        return None

    pol = data.get("PortOfLoading")
    last_cy = normalize_pod(data.get("LastCY"))
    final_destination = data.get("FinalDestination")
    query_date = data.get("query_date")
    snapshot_date = data.get("snapshot_date")

    schedules = []
    for schedule in data.get("Data", []) or []:
        for route in schedule.get("Routes", []) or []:
            legs = _msc_legs(route)
            if not legs:
                continue
            transport_type, mother_vessel, ts_ports, ts_vessels, route_ports, vessel_sequence = _msc_legs_summary(legs)

            ocean = [lg for lg in legs if lg["is_ocean"]]
            pod = normalize_pod(ocean[-1]["pod"] if ocean else legs[-1]["pod"])
            pod_eta = _iso_date_or_none(ocean[-1]["eta"] if ocean else None)
            etd_iso = _iso_date_or_none(legs[0]["etd"])
            eta_iso = _iso_date_or_none(legs[-1]["eta"])
            cutoff_iso = _msc_parse_cutoff((route.get("CutOffs") or {}).get("ShippingInstructionsCutOffDate"))

            schedules.append({
                "id": _schedule_uuid("MSC", pol, pod, etd_iso, mother_vessel, route.get("DepartureVoyageNo")),
                "port_of_discharge": pod,
                "cutoff_date": cutoff_iso,
                "etd": etd_iso,
                "eta": eta_iso,
                "pod_eta": pod_eta,
                "transit_time_days": _msc_parse_transit_days(route.get("TotalTransitTime")),
                "transport_type": transport_type,
                "mother_vessel": _trim_vessel(mother_vessel),
                "ts_ports": normalize_ports(ts_ports),
                "ts_vessels": [_trim_vessel(v) for v in ts_vessels],
                "route_ports": normalize_ports(route_ports),
                "vessel_sequence": [_trim_vessel(v) for v in vessel_sequence],
            })

    if not schedules:
        return None

    return {
        "schema_version": 1,
        "id": _query_uuid("MSC", pol, last_cy, query_date),
        "carrier": {"code": "MSC", "name": "Mediterranean Shipping Company"},
        "query_date": query_date,
        "snapshot_date": snapshot_date,
        "port_of_loading": pol,
        "last_cy": last_cy,
        "final_destination": final_destination,
        "schedules": schedules,
    }
