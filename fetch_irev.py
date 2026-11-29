#!/usr/bin/env python3
"""
fetch_irev.py — pull current IReV upload coverage for the mock (or live) election
and write a dated snapshot. Runs on any machine with open internet: Google Colab,
a GitHub Actions runner, a laptop. It does NOT need Claude's cloud environment
(that one is blocked from INEC's servers) and it does NOT touch your own computer.

What it does, each run:
  1. Lists the elections in the batch from the IReV API.
  2. For each election in scope, lists its polling units and reads, per PU:
     the PU code, election type, place names, and the uploaded sheet's URL +
     upload timestamp (document.updated_at).
  3. Writes two files into ./snapshots/ :
        latest.json          — the current coverage map
        <YYYY-MM-DD>.json     — a dated copy (so we can diff day to day)
  4. Writes ./download_list.txt (one "relpath<TAB>url" per uploaded sheet),
     the same format your Colab downloader already reads, so the image-grab
     step is unchanged.

Coverage map shape (what the diff keys on):
    "coverage": { "<PU code>|<election type>": "<upload time or ''>", ... }
  An empty string means that slot has NOT uploaded a sheet yet.

-------------------------------------------------------------------------------
HONEST NOTE on field names
-------------------------------------------------------------------------------
The image-download format is lifted straight from your working notebook, so that
half is proven. The API-reading half is rebuilt from the documented endpoints and
from the data we already parsed successfully on 28 Nov — but this script has never
run against the live API from here (Claude's environment can't reach it). So the
JSON field names are gathered in FIELDS below, in ONE place. Run once with
`--probe` first: it prints the real shape of one election and one PU so any name
can be corrected in seconds before the first full run.
"""

import os, sys, json, time, urllib.request
from datetime import datetime, timezone

# ---------------------------------------------------------------------------
# Config (override with environment variables in the GitHub Action or Colab)
# ---------------------------------------------------------------------------
API      = os.environ.get("IREV_API", "https://dolphin-app-sleqh.ondigitalocean.app/api/v1")
BATCH    = os.environ.get("IREV_BATCH", "28112026")
# Comma-separated state names to keep (upper-case, as the API returns them),
# or "ALL" for every state. Defaults to Oyo only, which is what we watch today.
STATES   = os.environ.get("IREV_STATES", "OYO").upper()
OUTDIR   = os.environ.get("IREV_OUTDIR", os.path.join(os.path.dirname(__file__), "snapshots"))
LISTOUT  = os.environ.get("IREV_LIST",  os.path.join(os.path.dirname(__file__), "download_list.txt"))
UA       = {"User-Agent": "Mozilla/5.0 (NigeriaVotes coverage watch; civic transparency)"}
TIMEOUT  = 60

# ---------------------------------------------------------------------------
# Field map — the ONLY place JSON key names live. Fix here after --probe.
# Each entry is a list of candidate keys; the first one present on the object wins.
# ---------------------------------------------------------------------------
FIELDS = {
    "election_id":  ["id", "_id", "electionId"],
    "election_state": ["state", "state_name", "stateName"],   # may be absent; then we filter per-PU
    "pu_code":      ["pu_code", "puCode", "code", "pollingUnitCode"],
    "pu_type":      ["type", "election_type", "electionType", "category"],
    "pu_state":     ["state", "state_name", "stateName"],
    "pu_consti":    ["constituency", "senatorial_district", "election_name", "name"],
    "pu_lga":       ["lga", "lga_name", "lgaName"],
    "pu_ward":      ["ward", "ward_name", "wardName"],
    "pu_name":      ["pu_name", "puName", "name", "polling_unit"],
    "document":     ["document", "doc", "result", "sheet"],
    "doc_url":      ["url", "file", "path", "document_url"],
    "doc_time":     ["updated_at", "updatedAt", "uploaded_at", "uploadedAt", "created_at"],
}

NAME_KEYS = ["name", "state_name", "stateName", "title", "text", "label", "value",
             "code", "pu_code", "puCode"]

def as_text(v):
    """Coerce a picked value to a string. IReV returns some fields as nested
    objects (e.g. state = {id, name, ...}); drill for a readable name."""
    if v is None:
        return None
    if isinstance(v, str):
        return v
    if isinstance(v, dict):
        for k in NAME_KEYS:
            if isinstance(v.get(k), str) and v[k]:
                return v[k]
        # fall back to the first string value in the object
        for val in v.values():
            if isinstance(val, str) and val:
                return val
        return None
    return str(v)

def pick(obj, key):
    """Return obj[<first candidate present>] for a logical FIELDS key, else None."""
    if not isinstance(obj, dict):
        return None
    for cand in FIELDS[key]:
        if cand in obj and obj[cand] not in (None, ""):
            return obj[cand]
    return None

def pick_text(obj, key):
    return as_text(pick(obj, key))

def pu_type_of(p):
    """A polling unit has no election-type field of its own; the type lives in its
    nested `election` object (onModel / full_name). Normalise to the slot names."""
    el = p.get("election")
    if isinstance(el, dict):
        blob = f"{el.get('onModel') or ''} {el.get('full_name') or ''}"
        if "Senat" in blob:
            return "Senatorial"
        if "Federal" in blob or "Constituency" in blob:
            return "Federal Constituency"
        if "President" in blob:
            return "Presidential"
        if "Governor" in blob:
            return "Governorship"
        if el.get("onModel"):
            return str(el["onModel"])
    return pick_text(p, "pu_type")   # fallback to any top-level field

# ---------------------------------------------------------------------------
# HTTP with small retry
# ---------------------------------------------------------------------------
def get_json(url, tries=4):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:                      # noqa: BLE001 — want to retry on anything
            last = e
            time.sleep(2 * (i + 1))
    raise RuntimeError(f"GET failed after {tries} tries: {url}\n  {last}")

def as_list(payload):
    """The API may return a bare list, or wrap it under data/results/elections/pus."""
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for k in ("data", "results", "elections", "pus", "items", "polling_units"):
            v = payload.get(k)
            if isinstance(v, list):
                return v
    return []

def list_elections():
    return as_list(get_json(f"{API}/elections?batch={BATCH}"))

def list_pus(election_id):
    # Some APIs paginate; handle ?page=N defensively, stop when a page is empty
    # or when a page repeats the first page (the pagination bug we saw in Drive).
    first = get_json(f"{API}/elections/{election_id}/pus")
    pus = as_list(first)
    if not pus:
        return []
    # if it looks paginated, walk pages until empty / repeat
    seen_first = json.dumps(pus[0], sort_keys=True)[:200]
    page = 2
    while True:
        try:
            nxt = as_list(get_json(f"{API}/elections/{election_id}/pus?page={page}"))
        except Exception:
            break
        if not nxt or json.dumps(nxt[0], sort_keys=True)[:200] == seen_first:
            break
        pus.extend(nxt)
        page += 1
        if page > 50:                               # hard safety stop
            break
    return pus

# ---------------------------------------------------------------------------
# Probe — print the real shape so field names can be confirmed
# ---------------------------------------------------------------------------
def probe():
    els = list_elections()
    print(f"elections in batch {BATCH}: {len(els)}")
    if not els:
        print("  (none — check IREV_API / IREV_BATCH)"); return
    e0 = els[0]
    print("\nfirst election keys:", list(e0.keys()) if isinstance(e0, dict) else type(e0))
    print(json.dumps(e0, indent=2)[:1200])
    eid = pick(e0, "election_id")
    print("\nresolved election_id ->", eid)
    pus = list_pus(eid)
    print(f"\npolling units in that election: {len(pus)}")
    if pus:
        p0 = pus[0]
        print("first PU keys:", list(p0.keys()) if isinstance(p0, dict) else type(p0))
        print(json.dumps(p0, indent=2)[:1500])
        doc = pick(p0, "document")
        print("\nresolved document ->", json.dumps(doc)[:400] if doc else None)

# ---------------------------------------------------------------------------
# Full run
# ---------------------------------------------------------------------------
def want_state(name):
    return STATES == "ALL" or (name or "").upper() in {s.strip() for s in STATES.split(",")}

def run():
    os.makedirs(OUTDIR, exist_ok=True)
    els = list_elections()
    if els:                # one-time shape dump to the log, for confirming field names
        print("DEBUG election[0] keys:", list(els[0].keys()) if isinstance(els[0], dict) else type(els[0]), file=sys.stderr)
        print("DEBUG election[0]:", json.dumps(els[0])[:700], file=sys.stderr)
    coverage = {}          # "pucode|type" -> upload time or ""
    places = {}            # "pucode|type" -> "PU name | ward | lga | state" (for readable reports)
    dl = []                # (relpath, url) for uploaded sheets
    n_pu = n_up = 0
    dumped_pu = False
    for e in els:
        est = pick_text(e, "election_state")
        # If the election carries a state and it's out of scope, skip its PUs (saves work).
        if est is not None and not want_state(est):
            continue
        eid = pick(e, "election_id")
        if eid is None:
            continue
        for p in list_pus(eid):
            if not dumped_pu:  # one-time PU shape dump
                print("DEBUG pu[0] keys:", list(p.keys()) if isinstance(p, dict) else type(p), file=sys.stderr)
                print("DEBUG pu[0]:", json.dumps(p)[:900], file=sys.stderr)
                dumped_pu = True
            st = est or pick_text(p, "pu_state")   # the election's state is reliable; the PU's is an id
            if not want_state(st):
                continue
            code = pick_text(p, "pu_code"); typ = pu_type_of(p)
            if not code or not typ:
                continue
            n_pu += 1
            doc = pick(p, "document")
            if isinstance(doc, dict) and not globals().get("_dumped_doc"):
                print("DEBUG document:", json.dumps(doc)[:500], file=sys.stderr)
                globals()["_dumped_doc"] = True
            url = as_text(pick(doc, "doc_url")) if isinstance(doc, dict) else None
            tim = as_text(pick(doc, "doc_time")) if isinstance(doc, dict) else None
            key = f"{code}|{typ}"
            coverage[key] = tim or ""
            places[key] = " | ".join(str(x) for x in (
                pick_text(p, "pu_name") or "", pick_text(p, "pu_ward") or "",
                pick_text(p, "pu_lga") or "", (st or "")))
            if url:
                n_up += 1
                uuid = os.path.splitext(os.path.basename(url))[0]
                rel = f"irev_sheets/{(st or 'UNKNOWN').upper()}/{uuid}.jpg.jpg"   # matches the notebook
                dl.append((rel, url))

    now = datetime.now(timezone.utc).isoformat()
    snap = {"generated": now, "batch": BATCH, "states": STATES,
            "slots": len(coverage), "uploaded": n_up,
            "coverage": coverage, "places": places}
    latest = os.path.join(OUTDIR, "latest.json")
    dated  = os.path.join(OUTDIR, datetime.now(timezone.utc).strftime("%Y-%m-%d") + ".json")
    for path in (latest, dated):
        with open(path, "w") as f:
            json.dump(snap, f, indent=0, sort_keys=True)
    with open(LISTOUT, "w") as f:
        for rel, url in dl:
            f.write(f"{rel}\t{url}\n")

    print(f"{now}  states={STATES}  slots={len(coverage)}  uploaded={n_up}/{n_pu}")
    print(f"wrote {latest}")
    print(f"wrote {dated}")
    print(f"wrote {LISTOUT}  ({len(dl)} sheets)")

if __name__ == "__main__":
    if "--probe" in sys.argv:
        probe()
    else:
        run()
