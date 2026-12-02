#!/usr/bin/env python3
"""
fetch_irev.py - pull current IReV coverage for the mock (or live) election and
write a dated snapshot. Runs on any machine with open internet (GitHub Actions,
Colab, a laptop); it does NOT need Claude's cloud environment (that one is
blocked from INEC's servers).

WHAT CHANGED (2 Dec 2026) - and why:
  The old version listed elections from the GLOBAL endpoint
  `/elections?batch=<BATCH>`, which the API silently CAPS AT 400 ROWS. The
  28112026 mock actually has ~470 Senatorial+FC elections across all 37 states,
  so the cap dropped whole states (Abia, Adamawa, Akwa Ibom, Anambra, Bauchi
  fell entirely outside the 400; Bayelsa was clipped). That made coverage look
  complete when it wasn't.

  Fix: iterate PER STATE (`/elections?state_id=1..37`), which is NOT capped, and
  filter each state's elections to the current batch. The batch is DISCOVERED
  (not hardcoded) so a new mock/live batch is picked up automatically. The
  nationwide Presidential election (indexed under state_id=1 and listing every
  PU in the country) is excluded - coverage is Senatorial + Federal Constituency
  only, matching how the workspace reads it.

Coverage map shape (unchanged, what diff_report keys on):
    "coverage": { "<PU code>|<type>": "<upload time or ''>", ... }
  '' means that designated slot has NOT uploaded a sheet yet. Every DESIGNATED
  slot is present (uploaded or not), so len(coverage) == designated total.
  Types are "Senatorial" and "Federal Constituency" (the tokens the workspace
  joins on).
    "docs": { "<PU code>|<type>": "<sheet image url>", ... }
  REQUIRED by the workspace: loadFeed() rejects a feed with no (non-empty)
  "docs", and parseFeed reads each uploaded sheet's image url from it. Only
  uploaded slots appear here.
    "places": { "<PU code>|<type>": "<pu> | <ward> | <lga> | <state>" }
"""

import os, sys, json, time, urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

API     = os.environ.get("IREV_API", "https://dolphin-app-sleqh.ondigitalocean.app/api/v1")
BATCH   = os.environ.get("IREV_BATCH", "").strip()   # blank => auto-discover
OUTDIR  = os.environ.get("IREV_OUTDIR", os.path.join(os.path.dirname(__file__), "snapshots"))
LISTOUT = os.environ.get("IREV_LIST",  os.path.join(os.path.dirname(__file__), "download_list.txt"))
UA      = {"User-Agent": "Mozilla/5.0 (NigeriaVotes coverage watch; civic transparency)"}
TIMEOUT = 60
WORKERS = 16

# onModel -> the type token the workspace joins coverage on. Presidential is
# dropped (nationwide contest, not part of the state coverage universe).
TYPE_MAP = {"FederalConstituency": "Federal Constituency", "SenatorialDistrict": "Senatorial"}


def get_json(url, tries=4):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:                       # noqa: BLE001
            last = e
            time.sleep(2 * (i + 1))
    raise RuntimeError(f"GET failed after {tries} tries: {url}\n  {last}")


def data_of(payload):
    if isinstance(payload, dict):
        d = payload.get("data")
        if isinstance(d, list):
            return d
    if isinstance(payload, list):
        return payload
    return []


def nm(x):
    """A name string from a value that may be a name, or an object carrying one."""
    if isinstance(x, dict):
        return x.get("name") or x.get("old_name") or ""
    return x or ""


def discover_batch():
    """Read the batch value off the global election list (capped is fine - we
    only need the batch id). Honour IREV_BATCH if set; else take the most common."""
    if BATCH:
        return BATCH
    els = data_of(get_json(f"{API}/elections"))
    batches = {}
    for e in els:
        b = e.get("batch")
        if b is not None:
            batches[str(b)] = batches.get(str(b), 0) + 1
    if not batches:
        raise RuntimeError("could not discover any batch from /elections")
    # most frequent (and, on a tie, the lexically largest - newest yyyy-style)
    return sorted(batches, key=lambda k: (batches[k], k))[-1]


def state_elections(state_id, batch):
    """All mock (batch) Senatorial+FC elections for one state, uncapped."""
    els = data_of(get_json(f"{API}/elections?state_id={state_id}"))
    out = []
    for e in els:
        if str(e.get("batch")) != str(batch):
            continue
        if e.get("onModel") == "Presidential":
            continue
        st = e.get("state") or {}
        out.append({
            "_id": e.get("_id"),
            "onModel": e.get("onModel"),
            "state_code": st.get("code"),
            "state_name": st.get("name"),
        })
    return out


def election_pus(e):
    """(rows, uploaded_count) for one election. rows carry everything a bundle needs."""
    rows = []
    up = 0
    for p in data_of(get_json(f"{API}/elections/{e['_id']}/pus")):
        code = p.get("pu_code")
        typ = TYPE_MAP.get(e["onModel"])
        if not code or not typ:
            continue
        doc = p.get("document")
        pu_obj = p.get("polling_unit") or {}
        ward = nm(p.get("ward")) or nm(pu_obj.get("ward"))
        lga = nm(pu_obj.get("lga")) or nm(p.get("lga"))
        url = (doc or {}).get("url") or (doc or {}).get("file") or (doc or {}).get("path") or ""
        tim = (doc or {}).get("updated_at") or p.get("updated_at") or ""
        rows.append({
            "key": f"{code}|{typ}",
            "name": p.get("name") or "",
            "ward": ward, "lga": lga, "state": e["state_name"],
            "up": bool(doc), "url": url if doc else "", "time": tim if doc else "",
        })
        if doc:
            up += 1
    return rows, up


def run():
    os.makedirs(OUTDIR, exist_ok=True)
    batch = discover_batch()

    # 1) gather every mock election across all 37 states (uncapped, per-state)
    elections = []
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        for els in ex.map(lambda sid: state_elections(sid, batch), range(1, 38)):
            elections.extend(els)

    # 2) pull PUs for every election, concurrently
    coverage, places, docs, dl = {}, {}, {}, []
    n_pu = n_up = 0
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        futs = {ex.submit(election_pus, e): e for e in elections}
        for fut in as_completed(futs):
            rows, up = fut.result()
            n_pu += len(rows); n_up += up
            for r in rows:
                coverage[r["key"]] = r["time"] if r["up"] else ""
                places[r["key"]] = " | ".join((r["name"], r["ward"], r["lga"], r["state"]))
                if r["up"] and r["url"]:
                    docs[r["key"]] = r["url"]           # sheet image url the workspace reads
                    uuid = os.path.splitext(os.path.basename(r["url"]))[0]
                    dl.append((f"irev_sheets/{(r['state'] or 'UNKNOWN').upper()}/{uuid}.jpg.jpg", r["url"]))

    now = datetime.now(timezone.utc).isoformat()
    snap = {"generated": now, "batch": batch, "states": "ALL",
            "slots": len(coverage), "uploaded": n_up,
            "coverage": coverage, "places": places, "docs": docs}
    latest = os.path.join(OUTDIR, "latest.json")
    dated = os.path.join(OUTDIR, datetime.now(timezone.utc).strftime("%Y-%m-%d") + ".json")
    for path in (latest, dated):
        with open(path, "w") as f:
            json.dump(snap, f, indent=0, sort_keys=True)
    with open(LISTOUT, "w") as f:
        for rel, url in dl:
            f.write(f"{rel}\t{url}\n")

    n_states = len({k.split('/')[0] for k in coverage})
    print(f"{now}  batch={batch}  states_seen={n_states}  slots={len(coverage)}  uploaded={n_up}/{n_pu}  elections={len(elections)}")
    print(f"wrote {latest}\nwrote {dated}\nwrote {LISTOUT} ({len(dl)} sheets)")


if __name__ == "__main__":
    run()
