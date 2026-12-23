# Healtence AI Support Agent

Reads email sent to `admin@healtence.com`, writes a draft reply with AI, and sends it only after a person approves it.

One FastAPI app does everything: dashboard, API and mailbox checks. Data is in PostgreSQL. `CHANGES.md` lists what changed in this version.

## Run on your computer

1. Run `start_all.ps1` in PowerShell. The first run installs the packages and makes a `.env` file.
2. Fill in `.env`. Use a separate development database, not the live one. Keep `DRY_RUN=1` and `ENABLE_POLLER=0`.
3. Create your user: `venv\Scripts\python -m app.manage create yourname --role admin`
4. Run `start_all.ps1` again and open http://localhost:8000

On Mac or Linux:

```
python3.12 -m venv venv && . venv/bin/activate
pip install --require-hashes -r requirements.txt
cp .env.example .env
uvicorn app.main:app --reload
```

## Deploy to Fly

Secrets the app needs. Check with `fly secrets list`, set with `fly secrets set NAME=value`:

| Secret | Use |
|---|---|
| `DATABASE_URL` | PostgreSQL address |
| `GEMINI_API_KEY` | AI drafts |
| `TITAN_HEALTENCE_PASS` | Mailbox password |
| `WEBHOOK_SECRET` | Callers send it as `X-Webhook-Secret`. Without it the webhook is off. |
| `DRY_RUN` | `1` for test mode. Real email is sent only when it is exactly `0`. |

1. Make a Neon branch or backup of the database.
2. `fly secrets set DRY_RUN=1`, then `fly deploy`. The database is upgraded at startup and keeps its data. Everyone has to sign in again once.
3. Open `/health`. It should say `"status":"ok","mailbox":"ok"`. `checking` means the first mailbox check is still running. `off` means the app does not read mail, which is normal only on your own computer. Sign in and check that new email arrives.
4. `fly secrets set DRY_RUN=0`, then send one reply to an address of your own.

To go back: `fly releases --image` shows earlier images, and `fly deploy --image <image>` runs one. The older version works with the upgraded database.

## Users

Run on Fly with `fly ssh console --pty -C "python -m app.manage list"`, or locally with `python -m app.manage list`.

| Command | Use |
|---|---|
| `create NAME --role admin` | Add a user. Roles: `admin`, `reviewer`, `viewer`. |
| `set-password NAME` | Change a password |
| `set-role NAME --role reviewer` | Change a role |
| `enable-2fa NAME` | Ask for an authenticator app code at sign-in. Recommended for admins and reviewers. |
| `disable NAME` | Block a user |

Each change signs that user out everywhere. Viewers can only read. Reviewers can edit, send and reject. Only admins can delete.

## Check that no email is missing

The **Mailbox** button in the dashboard lists the Titan inbox for the last 7 days. Each email shows Read or Unread, as in Titan, and whether it is in the app.

- "Not in app" usually means that someone opened the email in Titan while the app was not running. The red button adds these as tickets.
- The app never marks an email as read. Read and Unread in Titan change only when a person opens the email there or uses the buttons here.
- New email is checked every 15 seconds. **Refresh** above the ticket list checks at once. `POLL_INTERVAL` changes the 15 seconds, up to 60.
- The live site always checks the mailbox. `ENABLE_POLLER` works only on your own computer.
- The spam folder is only counted. Move real customer emails to the inbox in Titan, and mark them unread.

## Groups

The AI puts each customer email in a group: Inquiry, Refund (with cancellations), Return, or Customer issues (damaged, wrong, late or lost items, warranty, complaints). The number on a group button counts tickets that still need a reply. Change a wrong group inside the ticket. The groups are set in `GROUPS` in `app/ai.py` and at the top of `static/inbox.js`.

## Watch it

Point a free uptime monitor at `/health`. It answers 503 when the database cannot be reached, when the first mailbox check after a start fails, or when checks have failed for 5 minutes. On a Neon plan that sleeps when idle, check every 15 minutes or more, because each check wakes the database.

| What you see | What to do |
|---|---|
| Banner: new email is not arriving | The banner shows the reason. After three refused logins the app waits 15 minutes between tries, because Titan blocks repeated attempts. Setting the password again with `fly secrets set` restarts the app and checks at once. |
| "Titan refused the mailbox login" | Read the number and text after it. In Titan, open Settings and turn on "Enable Titan on Other Apps". If two-factor sign-in is on in Titan, `TITAN_HEALTENCE_PASS` must be an application password, not the normal one. |
| Ticket: AI failed | The app tries again by itself after 2 minutes, 15 minutes and 1 hour, and after each restart. If it still fails, read the red note and check the Gemini key and quota. |
| A customer's email under "No reply needed" | Open it and press Write a reply with AI. The AI sorts out order alerts, adverts and other automatic email, and it can be wrong. |
| Ticket: Send failed, "was not sent" | Fix the cause in the red note, then approve again. |
| Ticket: Send failed, "may already have reached the customer" | Look in the Titan Sent folder first. Approve again only if the reply is not there. |
| Too many sign-in attempts | Wait 15 minutes, or use a browser that has signed in before. |

Sign-in limits, size limits and AI limits are at the top of `app/auth.py` and `app/settings.py`.

## Tests

The tests erase their database, so they accept only a local one with `test` in its name. AI and mail are faked.

```
pip install -r requirements-dev.txt
TEST_DATABASE_URL=postgresql://user:pass@localhost/agent_test python -m pytest tests
```

`tests/test_mailbox.py` uses a real mail server and is skipped unless Dovecot is installed and you run it as root.

Browser checks need Playwright: start `python tests/ui_server.py`, then run `node tests/ui_check.js`. `.github/workflows/ci.yml` runs the tests, a package audit and a Docker build on GitHub.

## Change styles or packages

- After changing classes in `templates/` or `static/`: `npx tailwindcss@3.4.19 -c frontend/tailwind.config.js -i frontend/app.css -o static/app.css --minify`
- After changing `requirements.in`: `uv pip compile --universal --python-version 3.12 --generate-hashes requirements.in -o requirements.txt`
