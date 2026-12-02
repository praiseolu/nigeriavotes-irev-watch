#!/usr/bin/env python3
"""
read_sheets.py - read uploaded IReV EC8A sheets straight from their URLs with
Gemini (no download, no Drive), compute the read layer (vote figures, officer
names, anomalies), and write a per-state READ FEED the workspace overlays.

Runs anywhere Gemini's API is reachable - designed for the watcher's GitHub
Action. It never touches the image host: Gemini fetches each sheet URL itself.

Inputs:
  snapshots/latest.json  - the watcher snapshot (coverage / places / docs maps)
  hex.json               - party colour -> hex (results.hex, and per-party hex)
Env:
  GEMINI_API_KEY   (required)  - the key, from a repo secret
  IREV_READ_STATE  (required)  - state code ("06") or name ("Bayelsa")
  GEMINI_MODEL     (optional)  - else a probe picks the first that answers
  READ_WORKERS     (optional, default 8)
  READ_LIMIT       (optional)  - cap sheets this run (for a first smoke test)

Outputs (committed by the workflow):
  reads/<code>.jsonl       - one raw read record per sheet (resume store)
  reads/<code>.feed.json   - the read feed the page overlays

Resumable: a sheet already in reads/<code>.jsonl is skipped, so a re-run only
reads what's new. Safe to stop and restart.
"""
import os, sys, json, time, threading, urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

HERE   = os.path.dirname(os.path.abspath(__file__))
SNAP   = os.environ.get("IREV_SNAP",  os.path.join(HERE, "snapshots", "latest.json"))
HEXF   = os.environ.get("IREV_HEX",   os.path.join(HERE, "hex.json"))
OUTDIR = os.environ.get("IREV_READS", os.path.join(HERE, "reads"))
STATE  = os.environ.get("IREV_READ_STATE", "").strip()
MODEL  = os.environ.get("GEMINI_MODEL", "").strip()
WORKERS= int(os.environ.get("READ_WORKERS", "8"))
LIMIT  = int(os.environ.get("READ_LIMIT", "0"))   # 0 = no cap
COV_TYPES = ("Senatorial", "Federal Constituency")

# state code <-> name (INEC alphabetical)
CODE2NAME = {"01":"Abia","02":"Adamawa","03":"Akwa Ibom","04":"Anambra","05":"Bauchi",
  "06":"Bayelsa","07":"Benue","08":"Borno","09":"Cross River","10":"Delta","11":"Ebonyi",
  "12":"Edo","13":"Ekiti","14":"Enugu","15":"FCT","16":"Gombe","17":"Imo","18":"Jigawa",
  "19":"Kaduna","20":"Kano","21":"Katsina","22":"Kebbi","23":"Kogi","24":"Kwara","25":"Lagos",
  "26":"Nasarawa","27":"Niger","28":"Ogun","29":"Ondo","30":"Osun","31":"Oyo","32":"Plateau",
  "33":"Rivers","34":"Sokoto","35":"Taraba","36":"Yobe","37":"Zamfara"}
NAME2CODE = {v.lower(): k for k, v in CODE2NAME.items()}


def resolve_state(s):
    s = s.strip()
    if s in CODE2NAME: return s
    if s.lower() in NAME2CODE: return NAME2CODE[s.lower()]
    if s.isdigit() and f"{int(s):02d}" in CODE2NAME: return f"{int(s):02d}"
    raise SystemExit(f"IREV_READ_STATE '{s}' is not a state code or name")


# --- map a printed contest string to its form token -----------------------
def form_of(contest):
    """What election the SHEET is actually for (to catch wrong-form uploads)."""
    t = (contest or "").upper()
    if "PRESIDEN" in t: return "Presidential"
    if "GOVERN" in t: return "Governorship"
    if "AREA COUNCIL" in t or "AREA-COUNCIL" in t: return "Area Council"
    if "HOUSE OF ASSEMBLY" in t or "STATE ASSEMBLY" in t or "STATE CONSTITUENCY" in t:
        return "State Assembly"
    if "SENATOR" in t or "SENATORIAL" in t: return "Senatorial"
    if "FEDERAL CONSTITUENCY" in t or "HOUSE OF REPRESENT" in t or "REPRESENTATIVE" in t:
        return "Federal Constituency"
    return "Other"


def _num(x):
    """A clean int from '1,073' / '3' / 3 / '' -> int or None."""
    if x is None: return None
    if isinstance(x, (int, float)): return int(x)
    s = str(x).strip().replace(",", "").replace(" ", "")
    if s == "" or s.lower() in ("null", "none", "-"): return None
    try: return int(float(s))
    except Exception: return None


def get_json(url, tries=4):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "nv-read"})
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:
            last = e; time.sleep(2 * (i + 1))
    raise RuntimeError(f"GET failed: {url}\n  {last}")


# --- Gemini --------------------------------------------------------------
# Models that support reading an image straight from a URL (file_data/file_uri).
# The 2.0 / 1.5 families and image/tts/embedding variants are excluded.
# Preference order, most-wanted first. A model may be LISTED yet dead for this
# key (e.g. "no longer available to new users"), and listing a name says nothing
# about whether it can read an image straight from a URL -- so we actually probe
# each candidate (a real URL read when we have a sample sheet) and take the first
# that works, instead of trusting the name.
PREF_MODELS = ("gemini-3.5-flash", "gemini-3.5-flash-lite", "gemini-3.6-flash",
               "gemini-3.7-flash", "gemini-3.8-flash", "gemini-2.5-pro",
               "gemini-2.5-flash", "gemini-flash-latest", "gemini-3-flash-preview")
BAD_MODEL = ("1.5", "2.0", "thinking", "tts", "embedding", "image", "live", "vision",
             "gemma", "antigravity", "nano", "deep-research", "argon", "carbon",
             "hydrogen", "neon", "omni")
_client = None


def _probe_ok(cli, model, probe_url):
    """True if `model` can actually be called -- with a real URL image read when a
    sample sheet URL is given (so we also confirm URL-read support), else a text ping."""
    from google.genai import types
    try:
        if probe_url:
            cli.models.generate_content(
                model=model,
                contents=[types.Part.from_uri(file_uri=probe_url, mime_type="image/jpeg"),
                          "Reply with the single word OK."])
        else:
            cli.models.generate_content(model=model, contents="hi")
        return True
    except Exception as e:
        print(f"probe {model}: {str(e)[:90]}", file=sys.stderr)
        return False


def _candidates(avail):
    """Ordered candidate models: preferred names first, then other flash models,
    then pro models, then anything else -- all filtered to what's listed."""
    cands = [p for p in PREF_MODELS if p in avail]
    def add(extra):
        for n in extra:
            if n not in cands and not any(b in n.lower() for b in BAD_MODEL):
                cands.append(n)
    add(sorted(n for n in avail if "flash" in n.lower()))
    add(sorted(n for n in avail if "pro" in n.lower()))
    add(avail)
    return cands


def _pick_model(cli, probe_url=None):
    """Settle on a model that THIS key can actually call for a URL image read."""
    if MODEL:
        return MODEL
    avail = []
    try:
        for m in cli.models.list():
            nm = (getattr(m, "name", "") or "").split("/")[-1]
            acts = getattr(m, "supported_actions", None) or getattr(m, "supported_generation_methods", None) or []
            if nm and (not acts or "generateContent" in acts):
                avail.append(nm)
    except Exception as e:
        print(f"models.list() failed: {str(e)[:120]}", file=sys.stderr)
    if avail:
        print("available models: " + ", ".join(avail[:30]), file=sys.stderr)
    cands = _candidates(avail) or list(PREF_MODELS)
    print("probing (in order): " + ", ".join(cands[:12]), file=sys.stderr)
    for c in cands:
        if _probe_ok(cli, c, probe_url):
            return c
    raise SystemExit("no usable Gemini model (none passed the probe)")


def init_client(probe_url=None):
    """Create the client and settle the model ONCE, single-threaded, before any
    worker runs. (Doing this inside worker threads races and closes the client.)"""
    global _client, MODEL
    from google import genai
    import google.genai as _gg
    key = os.environ.get("GEMINI_API_KEY")
    if not key: raise SystemExit("GEMINI_API_KEY not set")
    _client = genai.Client(api_key=key)
    print(f"google-genai {getattr(_gg, '__version__', '?')}", file=sys.stderr)
    MODEL = _pick_model(_client, probe_url)
    print(f"using model {MODEL}", file=sys.stderr)
    return _client


def gemini():
    return _client if _client is not None else init_client()


PROMPT = (
  "This is a scanned Nigerian INEC EC8A 'Statement of Poll Result from Polling Unit'. "
  "Read the handwriting and return ONLY a JSON object, no prose, with these keys: "
  '"contest" (the printed election title at the top, verbatim), '
  '"serial" (the serial number), '
  '"officer_name" (the presiding officer name in the declaration block, or null if blank), '
  '"officer_sig" (true if a signature is present), '
  '"officer_date" (the date written, or ""), '
  '"register" (number of voters on the register), '
  '"accredited" (number of accredited voters), '
  '"valid" (total valid votes), '
  '"used" (total used ballot papers), '
  '"parties" (an object mapping each party/colour label printed on the sheet to its '
  "vote number, e.g. {\"BLUE\": 12, \"GOLD\": 3}). "
  "Use numbers (not strings) for counts; use null where a box is blank or unreadable."
)


def read_one(key, url):
    """Call Gemini on one sheet URL. Returns a raw read record dict."""
    from google.genai import types
    cli = gemini()
    code, typ = key.split("|", 1)
    last = None
    for i in range(4):
        try:
            resp = cli.models.generate_content(
                model=MODEL,
                contents=[types.Part.from_uri(file_uri=url, mime_type="image/jpeg"), PROMPT],
            )
            txt = (resp.text or "").strip()
            # strip ```json fences
            if txt.startswith("```"):
                txt = txt.split("```", 2)[1]
                if txt.lstrip().lower().startswith("json"): txt = txt.lstrip()[4:]
            data = json.loads(txt)
            parties = {str(k).upper(): _num(v) or 0 for k, v in (data.get("parties") or {}).items()}
            return {
                "key": key, "code": code, "slot": typ, "url": url, "ok": True,
                "contest": data.get("contest") or "", "form": form_of(data.get("contest")),
                "serial": str(data.get("serial") or "").strip(),
                "officer": {
                    "name": (data.get("officer_name") or None),
                    "sig": bool(data.get("officer_sig")),
                    "date": str(data.get("officer_date") or ""),
                    "conf": "blank" if not data.get("officer_name") else "clear",
                    "src": "gemini",
                },
                "register": _num(data.get("register")), "accredited": _num(data.get("accredited")),
                "valid": _num(data.get("valid")), "used": _num(data.get("used")),
                "parties": parties,
            }
        except Exception as e:
            last = e; time.sleep(2 * (i + 1))
    return {"key": key, "code": code, "slot": typ, "url": url, "ok": False, "error": str(last)[:300]}


# --- read-layer computation (matches the baked bundle shape) --------------
def build_feed(code, records, places, hexmap):
    name = CODE2NAME[code]
    good = [r for r in records if r.get("ok")]
    # contests: group by SLOT, count only sheets whose FORM matches the slot
    contests = []
    for slot in COV_TYPES:
        rs = [r for r in good if r["slot"] == slot and r["form"] == slot]
        valid = sum(r["valid"] or 0 for r in rs)
        used  = sum(r["used"]  or 0 for r in rs)
        acc   = sum(r["accredited"] or 0 for r in rs)
        pv = {}
        for r in rs:
            for p, v in r["parties"].items(): pv[p] = pv.get(p, 0) + (v or 0)
        tot = sum(pv.values()) or 1
        parties = sorted(
            [{"name": p, "hex": hexmap.get(p, "#888"), "votes": v, "pct": round(v * 100.0 / tot, 1)}
             for p, v in pv.items()], key=lambda x: -x["votes"])
        recon_bad = 0
        for r in rs:
            ps = sum(r["parties"].values())
            if r["valid"] is not None and ps != r["valid"]: recon_bad += 1
        contests.append({"key": slot, "label": slot, "sheets": len(rs), "valid": valid,
                         "used": used, "acc": acc, "recon_bad": recon_bad, "parties": parties})

    # anomalies
    anomalies = []
    # serial collisions: same serial on >1 distinct PU code
    by_serial = {}
    for r in good:
        s = r.get("serial") or ""
        if s: by_serial.setdefault(s, set()).add(r["code"])
    collide = {s for s, codes in by_serial.items() if len(codes) > 1}
    def place(key):
        p = places.get(key, " |  |  | ").split(" | ")
        return (p[0] if len(p) > 0 else "", p[1] if len(p) > 1 else "", p[2] if len(p) > 2 else "")
    for r in good:
        pu, ward, lga = place(r["key"])
        types_ = []
        note = []
        if r["form"] != r["slot"] and r["form"] != "Other":
            types_.append("wrongform")
            note.append(f"a {r['form']} result sheet was uploaded into this {r['slot']} slot")
        if not r["officer"]["name"]:
            types_.append("nopo"); note.append("no presiding-officer name on the sheet")
        ps = sum(r["parties"].values())
        if r["valid"] is not None and ps != r["valid"] and r["form"] == r["slot"]:
            types_.append("recon")
            note.append(f"party votes sum to {ps} but the valid box says {r['valid']}")
        if (r.get("serial") or "") in collide:
            types_.append("serialcollision")
            note.append(f"serial {r['serial']} also used by another polling unit")
        if types_:
            anomalies.append({"types": types_, "code": r["code"], "pu": pu, "ward": ward, "lga": lga,
                              "slot": r["slot"], "form": r["form"], "recon": "", "note": "; ".join(note),
                              "url": r["url"], "newSince": False, "officer": r["officer"]})

    anom_by = {}
    for a in anomalies:
        for t in a["types"]: anom_by[t] = anom_by.get(t, 0) + 1
    officer_named = sum(1 for r in good if r["officer"]["name"])
    officer_by_key = {r["key"]: r["officer"] for r in good}

    return {
        "state": name, "code": code,
        "generated": datetime.now(timezone.utc).isoformat(),
        "readCount": len(good), "officerNamed": officer_named,
        "anomalies": anomalies, "anomByType": anom_by,
        "contests": contests, "hex": hexmap,
        "officerByKey": officer_by_key,
        "readFailed": sum(1 for r in records if not r.get("ok")),
    }


def run():
    code = resolve_state(STATE)
    os.makedirs(OUTDIR, exist_ok=True)
    snap = json.load(open(SNAP))
    docs = snap.get("docs", {})
    places = snap.get("places", {})
    hexmap = json.load(open(HEXF)) if os.path.exists(HEXF) else {}

    # sheets to read: uploaded (in docs) for this state
    todo = {k: u for k, u in docs.items() if k.split("/")[0] == code and k.split("|", 1)[1] in COV_TYPES}

    store = os.path.join(OUTDIR, f"{code}.jsonl")
    done = {}
    if os.path.exists(store):
        for line in open(store):
            line = line.strip()
            if not line: continue
            try:
                r = json.loads(line)
                if r.get("ok"): done[r["key"]] = r   # keep only successful reads; retry failures
            except Exception: pass
    pending = [(k, u) for k, u in todo.items() if k not in done]
    if LIMIT: pending = pending[:LIMIT]
    print(f"state {code} {CODE2NAME[code]}: uploaded={len(todo)} already_read={len(done)} to_read={len(pending)}",
          file=sys.stderr)

    lock = threading.Lock()
    fout = open(store, "a")
    n_ok = n_fail = 0
    if pending:
        init_client(pending[0][1])    # settle client + model ONCE (probing a real sheet URL)
        with ThreadPoolExecutor(max_workers=WORKERS) as ex:
            futs = {ex.submit(read_one, k, u): k for k, u in pending}
            for fut in as_completed(futs):
                r = fut.result()
                with lock:
                    fout.write(json.dumps(r, ensure_ascii=False) + "\n"); fout.flush()
                    if r.get("ok"): done[r["key"]] = r; n_ok += 1
                    else: n_fail += 1
    fout.close()

    feed = build_feed(code, list(done.values()), places, hexmap)
    fp = os.path.join(OUTDIR, f"{code}.feed.json")
    json.dump(feed, open(fp, "w"), ensure_ascii=False, separators=(",", ":"))
    print(f"read this run: ok={n_ok} fail={n_fail} | total read={feed['readCount']} "
          f"officers={feed['officerNamed']} anomalies={len(feed['anomalies'])} {feed['anomByType']}",
          file=sys.stderr)
    print(f"wrote {store}\nwrote {fp}", file=sys.stderr)


if __name__ == "__main__":
    run()
