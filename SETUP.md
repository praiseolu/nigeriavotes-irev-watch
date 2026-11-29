# IReV coverage watch — setup

A small, free system that checks each day whether more polling units have uploaded
their result sheets to IReV, so we know when our figure data has gone stale.

It runs on GitHub's servers (open internet, so INEC isn't blocked the way Claude's
environment is). Nothing runs on your computer, and there's nothing to pay for.

## What's in here

| File | What it does |
|------|--------------|
| `fetch_irev.py` | Pulls current coverage from the IReV API → writes `snapshots/latest.json` + a dated copy, and `download_list.txt` (same format your Colab downloader reads). Standard library only — no installs. |
| `diff_report.py` | Compares the two most recent snapshots → `report_latest.md`: how many new polling units uploaded since last check, named, plus any replaced sheets. |
| `.github/workflows/irev-watch.yml` | Runs both daily at 06:33 UTC and commits the new snapshot + report back to the repo. |

## One-time setup (about 10 minutes)

1. **Make a repo.** On GitHub, create a new repository (private is fine), e.g.
   `nigeriavotes-irev-watch`.
2. **Add these files** to it, keeping the folder layout (the workflow must stay at
   `.github/workflows/irev-watch.yml`). Upload through the web UI or `git push`.
3. **Confirm the API shape (5 seconds).** In the repo, open the **Actions** tab, or
   locally run:
   ```
   python fetch_irev.py --probe
   ```
   This prints the real shape of one election and one polling unit. If every field
   resolves (an election id, a PU code, a `document` with a url and a time), you're
   good. If a name is off, fix the matching line in the `FIELDS` block at the top of
   `fetch_irev.py` — that's the only place names live — and probe again.
4. **Run it once by hand.** Actions tab → *IReV coverage watch* → **Run workflow**.
   It writes the first snapshot. The daily schedule takes over from then on; the
   diff report starts the day after (it needs two snapshots to compare).

That's the whole thing. No secrets to configure — it hits a public API and commits
back to its own repo with the token GitHub provides automatically.

## Scope

Defaults to **Oyo**. To widen, change `IREV_STATES` in the workflow file to `ALL`,
or a comma list like `OYO,LAGOS,KANO`. Pulling more states costs nothing extra and
keeps the snapshots small.

## How the figure-reading plugs in

This system tells you *that* new units uploaded and *which*. Reading the vote
figures off the new sheets stays as it is today: the new scans go into your Drive
(your Colab downloader reads `download_list.txt`, grabbing only files it doesn't
already have), and Claude reads them from Drive. The watch is light and runs daily;
the figure-read is heavier and only runs when the watch turns up new units.

## The Claude side (optional, set up separately)

Once the repo is live and the first run works, Claude can run a daily scheduled task
that reads `report_latest.md` from the repo and tells you in plain language what
changed — so the staleness alarm reaches you without opening GitHub. Ask for that
when you're ready; it isn't set up yet.

## One honest caveat

The image-download format is lifted straight from your working Colab notebook, so
that half is proven. The API-reading half was rebuilt from the documented endpoints
and the data we already parsed on 28 Nov — it has not run against the live API from
Claude's environment, which can't reach it. That's exactly what the `--probe` step
in setup is for: it confirms the field names against the live API before the first
real run.
