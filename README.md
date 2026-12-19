# boka2: automatic Friskis & Svettis booking

Books your weekly Hyrox classes at Friskis & Svettis Jönköping City
automatically, the moment each class opens for booking. Single-user version, based on
Peter's `peter-sciencepark/boka`.

## How it works

1. You pick your weekly classes on the web page (or with the `friskis` command).
   The schedule repeats every week until you change it.
2. A **Cloudflare Worker** checks every minute and, when one of your classes opens
   (about 1 h 25 min after the same class started the week before), starts the
   **GitHub Actions** workflow `book.yml`. It retries 4 minutes later.
3. `book.yml` logs in to Friskis (BRP) and books next week's classes, or puts you
   on the waiting list if a class is full. As a fallback it also runs every hour.
4. `sync-data.yml` refreshes the opening times, the class list and your bookings
   in the Worker after every booking run and every 4 hours.

Each schedule entry books **at most one class per week**: the one with exactly the
same name, at the same gym, starting within 15 minutes of the saved time.

## One-time setup

You need a GitHub account (SHSalesConsulting) and a free Cloudflare account.

### 1. GitHub repository
Create the repository `SHSalesConsulting/boka2` and push this code to `main`:

```bash
git remote add origin https://github.com/SHSalesConsulting/boka2.git
git push -u origin main
```

### 2. Cloudflare Worker
```bash
cd worker
npm install
npx wrangler login
npx wrangler kv namespace create RATE_LIMIT
npx wrangler kv namespace create DATA
```
Paste the two `id` values into `worker/wrangler.toml`, then set the secrets and deploy:
```bash
npx wrangler secret put PIN          # a PIN for the web page; use 6+ digits
npx wrangler secret put GITHUB_PAT   # see below
npx wrangler deploy
```
`GITHUB_PAT` is a fine-grained GitHub token limited to the `boka2` repository with
the permission **Actions: Read and write**. The deploy prints your Worker address,
`https://friskis-schedule.shsalesconsulting.workers.dev`.

### 3. Web page
`docs/index.html` already points at the Worker,
`https://friskis-schedule.shsalesconsulting.workers.dev`. In GitHub: **Settings → Pages →
Deploy from a branch → `main` / `/docs`**. The page will be at
<https://shsalesconsulting.github.io/boka2/>.

### 4. GitHub secrets
In **Settings → Secrets and variables → Actions**, add:

| Secret | Value |
|---|---|
| `FRISKIS_USERNAME` | the email address you log in with at friskissvettis.brpsystems.com |
| `FRISKIS_PASSWORD` | your Friskis password |
| `WORKER_URL` | your Worker address |
| `WORKER_PIN` | the same PIN as the Worker's `PIN` |

### 5. Start it
In **Actions**, run **Friskis Sync Data** once by hand. It fills the class list on the
web page. Then open the web page, enter the PIN, add your classes and click
**Spara ändringar**. The next sync picks up their opening times.

## Changing gyms or class types

Edit `LOCATIONS` and `ALLOWED_ACTIVITIES` at the top of `friskis_booker/booker.py`.
A class is shown if its name contains any entry in `ALLOWED_ACTIVITIES` (case-insensitive).
Gym names must match Friskis's names, e.g. `Jönköping - City` or `Jönköping - Skeppsbron`.
The web page's class list updates at the next **Friskis Sync Data** run.

## Using the command line (optional)

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp config/.env.example .env   # fill in your details
python -m friskis_booker list            # show your schedule
python -m friskis_booker add             # add classes
python -m friskis_booker remove          # remove classes
python -m friskis_booker book --dry-run  # show what would be booked
```

## Tests
```bash
pip install pytest && python -m pytest tests   # Python 3.11+
cd worker && node --test test/                 # Node 20+
```

## Logs
- Booking runs: the **Actions** tab on GitHub.
- Worker: `cd worker && npx wrangler tail`.
- Upcoming opening times: `curl -H "X-Pin: <PIN>" <WORKER_URL>/windows`
