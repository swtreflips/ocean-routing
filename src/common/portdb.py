"""
Shared port-name resolver backed by the ``world_ports`` table in Supabase.

Carriers emit transshipment / route ports as raw, inconsistent strings
(``"Ramp bangkok, TH"``, ``"busan, korea, KR"``, ``"kaohsiung, TAIWAN , CHINA"``).
``normalize_port`` rewrites these to the single canonical name used as
``world_ports.canonical_name`` (e.g. ``"Bangkok, Thailand"``,
``"Busan, Republic Of Korea"``, ``"Long Beach, CA"``).

Resolution is principled, not a hardcoded table: match on the city *name*
(disambiguated by a country hint) against the port db. Genuine exceptions live in
``port_overrides.json``. Unresolved strings are kept verbatim and recorded for
later curation via :func:`get_unresolved`.

SOURCE OF TRUTH
---------------
``world_ports`` is the source. It is also what ``set_schedule_geoms`` matches
POL / POD / last CY against to attach geometry, so normalising against anything
else means a name can normalise cleanly and still fail to get a geom -- the two
must agree by construction, not by being kept in sync by hand.

Resolution order, first hit wins:

  1. ``world_ports`` over the network (needs SUPABASE_URL / SUPABASE_KEY)
  2. ``.portdb_cache.json`` -- the last good snapshot, written on every successful
     fetch. Lets a scraper run offline, and keeps 13 carriers from each hammering
     the DB on every run.
  3. ``portdbCanonical.json`` -- the bundled seed, kept as a floor so a scrape can
     never hard-fail on a network problem.

Set ``PORTDB_SOURCE=local`` to force (3) and skip the network entirely.
:func:`get_source` reports which one was actually used -- log it, because a silent
fall back to a stale snapshot is exactly the failure worth noticing.
"""

import json
import os
import re
import sys
from collections import defaultdict
from pathlib import Path

_DB_PATH = Path(__file__).resolve().parents[2] / "portdbCanonical.json"
_CACHE_PATH = Path(__file__).resolve().parents[2] / ".portdb_cache.json"
_OVERRIDES_PATH = Path(__file__).resolve().parent / "port_overrides.json"

_TABLE = "world_ports"
_PAGE = 1000          # PostgREST caps a page; paginate rather than assume it all fits
_source = None        # which of the three sources _load() actually used

_RAMP_RE = re.compile(r"^(?:ramp|rail)\s+", re.IGNORECASE)
_PAREN_RE = re.compile(r"\([^)]*\)")                  # terminal qualifiers, e.g. (NORTH HARBOUR)
_GENERIC_SUFFIXES = (" PORT", " TERMINAL", " PT")     # tried only as a relaxation fallback

# Lazy-built singletons (populated by _load()).
_by_name_cc = None   # (NAME, CC)      -> [canonical_key, ...]
_by_name = None      # NAME / ALT NAME -> [canonical_key, ...]
_by_unlocode = None  # UNLOCODE        -> canonical_key   (unique by construction)
_country_word = None # COUNTRY NAME    -> {CC, ...}
_key_cc = None       # canonical_key   -> CC
_overrides = None    # lowercased raw  -> canonical_key

_unresolved = set()  # raw strings normalize_port could not resolve


def _row_to_entry(r):
    """One ``world_ports`` row -> the entry shape the indexes are built from.

    Deliberately identical to the shape ``portdbCanonical.json`` already uses, so
    the live table and the bundled seed are interchangeable and the index-building
    code below never has to know which one it got.
    """
    meta = r.get("metadata") or {}
    return {
        "name": r.get("name") or "",
        "unlocode": r.get("unlocode") or "",
        "alternativeNames": meta.get("alternativeNames") or [],
        "country": {
            "code": r.get("country_code") or "",
            "name": r.get("country_name") or "",
        },
    }


def _fetch_world_ports():
    """Pull ``world_ports`` into the portdb dict shape, or None if unavailable.

    Never raises. A port lookup failing is not a reason to lose a scrape, so every
    failure path here degrades to the cache or the bundled seed instead.
    """
    # Carriers do not all load .env before importing this module, and a missing
    # env var here is indistinguishable from "no network" -- it would silently
    # fall through to the bundled seed. Load it ourselves so the DB is actually
    # reached; load_dotenv never overrides an already-set variable.
    try:
        from dotenv import load_dotenv

        load_dotenv(_DB_PATH.parent / ".env")
    except Exception:  # noqa: BLE001 - dotenv is a convenience, not a requirement
        pass

    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_KEY")
    if not (url and key):
        print(
            "[portdb] SUPABASE_URL / SUPABASE_KEY not set; cannot read world_ports.",
            file=sys.stderr,
        )
        return None

    try:
        from supabase import create_client

        client = create_client(url, key)
        rows, start = [], 0
        while True:
            res = (
                client.table(_TABLE)
                .select("canonical_name,name,unlocode,country_code,country_name,metadata")
                .range(start, start + _PAGE - 1)
                .execute()
            )
            batch = res.data or []
            rows.extend(batch)
            if len(batch) < _PAGE:
                break
            start += _PAGE
    except Exception as e:  # noqa: BLE001 - see docstring
        print(f"[portdb] world_ports fetch failed ({e}); falling back.", file=sys.stderr)
        return None

    db = {}
    for r in rows:
        cname = (r.get("canonical_name") or "").strip()
        if cname:
            db[cname] = _row_to_entry(r)
    return db or None


def _load():
    """Build the lookup indexes once, from world_ports when reachable."""
    global _by_name_cc, _by_name, _by_unlocode, _country_word, _key_cc, _overrides, _source
    if _by_name_cc is not None:
        return

    # PORTDB_SOURCE pins the source explicitly, which is what makes the two
    # readings comparable when auditing a change. "local" means the BUNDLED seed,
    # not the cache -- the cache is a copy of world_ports, so comparing against it
    # would compare the DB with itself and always agree.
    pin = os.environ.get("PORTDB_SOURCE", "").strip().lower()

    db = None
    if pin in ("", "world_ports", "db"):
        db = _fetch_world_ports()
        if db:
            _source = "world_ports"
            try:
                _CACHE_PATH.write_text(
                    json.dumps(db, ensure_ascii=False, indent=1), encoding="utf-8"
                )
            except OSError:
                pass  # a read-only checkout is not a reason to fail the run

    if db is None and pin not in ("local", "bundled") and _CACHE_PATH.exists():
        try:
            db = json.loads(_CACHE_PATH.read_text(encoding="utf-8"))
            _source = "cache"
            print(f"[portdb] using cached snapshot ({len(db)} ports)", file=sys.stderr)
        except (OSError, ValueError):
            db = None

    if db is None:
        db = json.loads(_DB_PATH.read_text(encoding="utf-8"))
        _source = "bundled"
        print(f"[portdb] using bundled {_DB_PATH.name} ({len(db)} ports)", file=sys.stderr)

    _by_name_cc = defaultdict(list)
    _by_name = defaultdict(list)
    _by_unlocode = {}
    _country_word = defaultdict(set)
    _key_cc = {}

    for key, v in db.items():
        name = (v.get("name") or "").strip().upper()
        country = v.get("country") or {}
        cc = (country.get("code") or "").strip().upper()
        _key_cc[key] = cc
        code = (v.get("unlocode") or "").strip().upper()
        if code:
            _by_unlocode[code] = key
        if name:
            _by_name_cc[(name, cc)].append(key)
            _by_name[name].append(key)
        for alt in v.get("alternativeNames") or []:
            alt = (alt or "").strip().upper()
            if alt:
                _by_name[alt].append(key)
        cname = (country.get("name") or "").strip().upper()
        if cname and cc:
            _country_word[cname].add(cc)

    _overrides = {}
    if _OVERRIDES_PATH.exists():
        raw = json.loads(_OVERRIDES_PATH.read_text(encoding="utf-8"))
        _overrides = {k.strip().lower(): val for k, val in raw.items()}


def _city_forms(raw):
    """Raw string -> (ordered candidate city forms, country hints).

    Handles both shapes seen across carriers:
      - CMA:  'Ramp bangkok, TH'           -> (['BANGKOK'], ['TH'])
      - YML:  'MANILA (NORTH HARBOUR)'      -> (['MANILA'], [])
              'PIPAVAV (VICTOR) PORT'       -> (['PIPAVAV PORT', 'PIPAVAV'], [])

    The full form is always tried first; the suffix-stripped form is only a
    fallback, so a legitimate name ending in a generic word (e.g. 'BUSAN NEW
    PORT') still matches before it gets relaxed.
    """
    s = _RAMP_RE.sub("", raw.strip())
    s = _PAREN_RE.sub(" ", s)                          # drop (NORTH HARBOUR) etc.
    parts = [p.strip() for p in s.split(",") if p.strip()]
    city = " ".join(parts[0].split()).upper() if parts else ""
    hints = [p.upper() for p in parts[1:]]
    forms = [city] if city else []
    for suf in _GENERIC_SUFFIXES:
        if city.endswith(suf):
            base = city[: -len(suf)].strip()
            if base:
                forms.append(base)
    return forms, hints


def _country_codes(hints):
    """Turn country hints into a set of 2-letter codes.

    A 2-letter alpha token is taken as a code directly; any token matching a
    country name in the db contributes that country's code. This is why
    ``"kaohsiung, TAIWAN , CHINA"`` still resolves to Taiwan: the city-name match
    wins and the noisy country tokens never override it.
    """
    ccs = set()
    for h in hints:
        if len(h) == 2 and h.isalpha():
            ccs.add(h)
        if h in _country_word:
            ccs |= _country_word[h]
    return ccs


def resolve_port(raw):
    """Resolve a raw port string to a canonical portdb key.

    Returns ``(canonical_key | None, method)``. Pure: never mutates state.
    """
    _load()
    if not isinstance(raw, str) or not raw.strip():
        return None, "empty"

    override = _overrides.get(raw.strip().lower())
    if override:
        return override, "override"

    forms, hints = _city_forms(raw)
    if not forms:
        return None, "unresolved"
    ccs = _country_codes(hints)

    for city in forms:
        # 1) exact (name, country code), unambiguous
        for cc in ccs:
            cands = _by_name_cc.get((city, cc))
            if cands and len(set(cands)) == 1:
                return cands[0], "name+cc"

        # 2) exact name, unique across the whole db
        cands = list(dict.fromkeys(_by_name.get(city, [])))
        if len(cands) == 1:
            return cands[0], "name-unique"

        # 3) exact name filtered to the country hint, unique
        if ccs:
            filtered = list(dict.fromkeys(k for k in cands if _key_cc.get(k) in ccs))
            if len(filtered) == 1:
                return filtered[0], "name+cc-filter"

    return None, "unresolved"


def resolve_by_unlocode(code):
    """Resolve a UN/LOCODE (e.g. ``"MXZLO"``) to a canonical port name, or None.

    A UN/LOCODE identifies a port unambiguously, which name matching cannot: the
    world has a Manzanillo in Mexico (MXZLO) and another in Panama (PAMIT), and
    they are told apart only by the code or by reading the route. Prefer this over
    :func:`resolve_port` wherever a carrier supplies a code.

    Pure: unlike :func:`normalize_port`, a miss is not recorded as unresolved --
    callers fall back to name resolution, which does its own recording.
    """
    _load()
    if not isinstance(code, str) or not code.strip():
        return None
    return _by_unlocode.get(code.strip().upper())


def normalize_port(raw):
    """Return the canonical port name, or ``raw`` unchanged if unresolved.

    Unresolved (non-empty, string) inputs are recorded for :func:`get_unresolved`.
    """
    key, _method = resolve_port(raw)
    if key:
        return key
    if isinstance(raw, str) and raw.strip():
        _unresolved.add(raw.strip())
    return raw


def normalize_ports(seq):
    """Map :func:`normalize_port` over a sequence, preserving order."""
    return [normalize_port(p) for p in (seq or [])]


def get_unresolved():
    """Sorted snapshot of raw strings that could not be resolved this run."""
    return sorted(_unresolved)


def get_source():
    """Which port db this process actually resolved against.

    One of ``"world_ports"``, ``"cache"``, ``"bundled"``. Worth logging next to
    :func:`get_unresolved`: a run that quietly fell back to a stale snapshot will
    produce plausible-looking output, and this is the only thing that says so.
    """
    _load()
    return _source
