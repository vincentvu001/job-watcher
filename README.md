# Job watcher

Checks the job boards of the companies in `config.yaml` every 10 minutes. When a
**new** mechanical / product design posting in California shows up, your phone
buzzes. Tap the notification and it opens the job posting, so you can apply.

```
GitHub (every 10 min) ──► job boards ──► new + matches filters? ──► ntfy push ──► tap ──► posting
```

- 43 companies are watched automatically: 33 run on GitHub (Greenhouse, Lever,
  Ashby, Pinpoint, Eightfold, Jibe, Oracle, BrassRing, Phenom, plus Apple,
  Google, Meta, Amazon and Snap), 9 Workday companies run from your PC (see
  below), and USAJOBS turns on once you add its free key.
- 24 companies (Tesla, RTX, JPL, Edwards, Masimo and others) have no feed a script
  can read. They're listed at the bottom of `config.yaml`. Cover them with
  LinkedIn job alerts.
- The first run only **records** the jobs already open. Alerts start with
  postings that appear after that.

---

## One-time setup (about 15 minutes)

### 1. Phone: install ntfy (free)
1. Install **ntfy** from the App Store or Google Play.
2. Tap **+**, subscribe to this topic, and leave the server as `ntfy.sh`:

   **`vincent-jobs-eb7d529755`**

   The topic name works like a password: anyone who knows it can read your
   alerts, so don't post it anywhere.
3. iPhone: allow notifications when asked. Android: set the topic's priority
   so high-priority alerts make a sound.

### 2. GitHub repository: done
This repo (`vincentvu001/job-watcher`) is public, so GitHub Actions minutes
are free. The schedule lives in `.github/workflows/watch.yml`.

### 3. Add your topic as a secret
Repo → **Settings → Secrets and variables → Actions → New repository secret**
- Name: `NTFY_TOPIC`  Value: `vincent-jobs-eb7d529755`

### 4. Test it
1. Repo → **Actions** tab → if asked, click **Enable workflows**.
2. Click **job-watcher** → **Run workflow** → tick **Test mode** → Run.
3. Open the run and read the **Check job boards** step. It prints one line
   per company: how many jobs it saw and a few that match your filters. Any
   company showing `ERR` couldn't be reached from GitHub's servers. Tell
   Claude which ones and they can be fixed or swapped.
4. Run it once more **without** Test mode. This records the jobs that are
   already open (no alerts).

That's it. From then on it runs by itself: each GitHub run checks every 10
minutes for about 5 h 40 min, then starts the next run (`loop.sh`). An hourly
schedule restarts the chain if it ever stops. Expect alerts within about
10–15 minutes of a posting going live.

To pause it: **Actions** tab → **job-watcher** → **…** → **Disable workflow**.
Edits to `config.yaml` take effect within 10 minutes, with no restart needed.

### 5. (Optional) Federal jobs from USAJOBS
1. Request a free key at https://developer.usajobs.gov/apirequest/ (it's emailed to you).
2. Add two more secrets: `USAJOBS_API_KEY` (the key) and `USAJOBS_EMAIL` (the
   email you used). Until then USAJOBS shows as "skipped".

---

## Workday companies: run from your PC
Workday (NVIDIA, Intel, Boeing, Northrop Grumman, Applied Materials, Broadcom,
Sonos, The Aerospace Corporation, Stryker) blocks GitHub's servers, so GitHub
skips these 9. They work fine from a home connection, so your PC can check them.

One-time setup on your Windows PC:
1. Install Python from python.org (tick **Add python.exe to PATH**), then in a
   terminal run: `pip install requests pyyaml`
2. Run this once in Command Prompt to check them every 10 minutes:
   ```
   schtasks /create /tn "Job watcher (Workday)" /sc minute /mo 10 /tr "C:\Users\vinhk\career-ops\job-watcher\run_workday_on_pc.bat"
   ```
The first run records what's already open, the same as on GitHub. Results go
to `workday-log.txt` in the same folder. It only runs while the PC is on and
awake. `run_workday_on_pc.bat` contains your ntfy topic, so keep it off GitHub.

## What an alert looks like
> **SpaceX: Mechanical Design Engineer**
> Hawthorne, CA
> Tap to open the posting.

If more than 15 matches arrive in one run, the extra ones come as a single
"N more new jobs" summary.

If a company's board fails 3 checks in a row (about 30 minutes), you get one
**"Job watcher can't reach …"** alert, and one more when it recovers.

## Changing what you get alerted for
Everything lives in `config.yaml`. Edit it on GitHub (pencil icon) and commit.
The next run uses the change.
- `title_include`: a title must contain one of these
  (e.g. *mechanical*, *product design*, *mechanisms*).
- `title_exclude`: a title containing any of these is skipped
  (senior / staff / principal / manager, technician, chip-design roles like ASIC and RTL).
  If you want senior roles too, delete `senior` and `sr`.
- `fit`: before alerting, the watcher reads each new match's description and
  skips it if it asks for more than `max_years_required` years (the lowest
  option counts, so "BS + 3 yrs or MS + 1 yr" is 1), needs an *active*
  security clearance, or requires a PhD. Intern and new-grad roles, and
  postings that list no years, always pass. Each alert says why it passed,
  e.g. "Fit: asks 1+ yrs".
- `california_only`: set to `false` to get alerts nationwide.
- Add a company: copy a line of the same `type` and change the board name.

## Running it on your own computer (optional)
```bash
pip install -r requirements.txt
python watch.py --test               # check every board, no alerts
python watch.py --only SpaceX --test # one company
python -m pytest -q tests            # offline tests
```
To make a test alert reach your phone from your computer, set
`NTFY_TOPIC=vincent-jobs-eb7d529755` before running.

## Files
| File | What it is |
|---|---|
| `watch.py` | The watcher |
| `config.yaml` | Companies, filters, search terms |
| `.github/workflows/watch.yml` | Starts runs and hands off to the next one |
| `loop.sh` | Checks every 10 minutes within a run |
| `state/seen.json` | Jobs already seen (updated automatically; don't edit) |
| `tests/` | Offline tests |
