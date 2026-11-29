#!/usr/bin/env python3
"""
diff_report.py — compare the two most recent snapshots in ./snapshots/ and write a
plain report of what changed: polling units that uploaded a sheet since the previous
snapshot, and sheets that were replaced. Writes report_latest.md and prints a summary.

Run after fetch_irev.py. It needs no network — pure comparison of two JSON files.
"""
import os, json, glob
from datetime import datetime

HERE = os.path.dirname(__file__)
SNAPDIR = os.path.join(HERE, "snapshots")
REPORT  = os.path.join(HERE, "report_latest.md")

def load(path):
    with open(path) as f:
        return json.load(f)

def two_most_recent():
    dated = sorted(g for g in glob.glob(os.path.join(SNAPDIR, "20*.json")))
    if len(dated) < 2:
        return None, (dated[-1] if dated else None)
    return dated[-2], dated[-1]

def diff(prev_cov, cur_cov):
    new_uploads = [k for k in cur_cov if cur_cov[k] and not prev_cov.get(k)]
    reuploads   = [k for k in cur_cov if cur_cov[k] and prev_cov.get(k) and cur_cov[k] != prev_cov[k]]
    return sorted(new_uploads), sorted(reuploads)

def main():
    prev_path, cur_path = two_most_recent()
    if not cur_path:
        print("no snapshots yet"); return
    cur = load(cur_path)
    cur_cov = cur["coverage"]; places = cur.get("places", {})
    up_now = sum(1 for v in cur_cov.values() if v)
    total = cur.get("slots", len(cur_cov))

    lines = [f"# IReV coverage — {cur['states']} — {cur['generated'][:16]}Z", ""]
    if not prev_path:
        lines += [f"First snapshot. {up_now} of {total} slots have an uploaded sheet.",
                  "No previous snapshot to compare against yet — the diff starts tomorrow."]
        print("\n".join(lines[2:]))
    else:
        prev = load(prev_path); prev_cov = prev["coverage"]
        up_prev = sum(1 for v in prev_cov.values() if v)
        new, re = diff(prev_cov, cur_cov)
        lines += [f"- Compared against: {os.path.basename(prev_path)}",
                  f"- Uploaded then: {up_prev}   now: {up_now}   (+{up_now - up_prev})",
                  f"- **New uploads since last check: {len(new)}**",
                  f"- Replaced sheets: {len(re)}", ""]
        if new:
            lines += ["## New polling units uploaded", ""]
            for k in new:
                code, typ = k.split("|", 1)
                lines.append(f"- `{code}` ({typ}) — {places.get(k, '')}")
            lines += ["", "> Figure data is now behind by these units. Run the image "
                      "downloader for them, then they can be read."]
        if re:
            lines += ["", "## Sheets replaced (re-uploaded)", ""]
            for k in re:
                code, typ = k.split("|", 1)
                lines.append(f"- `{code}` ({typ}) — {places.get(k, '')}")
        if not new and not re:
            lines.append("No change since the last check — current figure data is not stale.")
        print(f"{cur['states']}: +{len(new)} new, {len(re)} replaced "
              f"(uploaded {up_prev} -> {up_now})")

    with open(REPORT, "w") as f:
        f.write("\n".join(lines) + "\n")
    print(f"wrote {REPORT}")

if __name__ == "__main__":
    main()
