# ServiceM8 Proposals Add-on

A self-hosted **quote/proposal builder** that plugs into [ServiceM8](https://www.servicem8.com)
as an add-on. Staff open it from a button on a job; they build a branded, itemised
proposal from reusable templates and material "packs"; the customer gets a private
web link to read, choose options, and **accept online with a typed signature**. On
acceptance the add-on writes the agreed billing lines, a PDF, and an audit note back
onto the ServiceM8 job — so it flows through to your invoice and accounting as normal.

Optional extras:
- **Online deposits** via Stripe Checkout (inert until you add Stripe keys).
- **Staged payments** with receipts.
- **Supplier order emails** built from the accepted quote's materials.

> This is the open, genericised version of an add-on originally built by a heating
> business for its own use. It ships with **no company data and no secrets** —
> everything specific to your business is supplied through environment variables at
> deploy time. Fork it and make it yours.

---

## ⚠️ Read this before you deploy

This app handles **customer personal data** (names, addresses, emails) and can
generate **legally binding accepted contracts** and (optionally) **take card
payments**. Treat it accordingly:

1. **Read [`SECURITY.md`](SECURITY.md) first.** It explains the trust model, the
   one important deployment assumption (one ServiceM8 account per instance), and the
   must-dos (run behind HTTPS, keep the app on localhost, back up accepted PDFs).
2. **Have your own Claude (or a developer) review the code before you run it.** Don't
   deploy software you haven't reviewed just because a friend sent it. The companion
   prompt in [`docs/BUILD_WITH_CLAUDE.md`](docs/BUILD_WITH_CLAUDE.md) walks Claude
   through exactly that: review → plan → install → verify.
3. **Nothing goes live by accident.** Deposits stay off until you set Stripe keys.
   The in-ServiceM8 button stays off until you register the add-on. You opt in to
   each capability.

---

## How it fits together

```
ServiceM8 (your account)
   |  staff clicks the "Proposal" button on a job
   v
This add-on  --------------->  PostgreSQL   (your proposals + history)
 (Flask app)                   WeasyPrint    (PDF generation)
   |  reads jobs/customers, writes billing lines + PDF + notes back
   v
ServiceM8 REST API  (private API key)         <- data
ServiceM8 Messaging API  (separate OAuth app) <- sending emails
Stripe  (optional)                            <- deposits
```

- **The app never stores your secrets in its code.** API keys, DB password, and
  Stripe keys live in an environment file on your server only.
- **Customers don't log in.** Each proposal has a private, unguessable link
  (`/p/<long-random-token>`). Anyone with the link can view and accept it — so treat
  the link like a key and only email it to the customer.
- **Staff access is gated by ServiceM8.** The builder UI only opens from inside
  ServiceM8 via a signed request, so random people on the internet can't reach it.

## What you'll need

| Thing | Why | Notes |
|---|---|---|
| A host | To run the app | A small VPS (a few pounds/mo) **or** an always-on Mac mini / mini-PC at your office. See [`INSTALL.md`](INSTALL.md). |
| A domain or subdomain | Customer-facing link + ServiceM8 callback | e.g. `proposals.yourcompany.co.uk` |
| PostgreSQL | Stores proposals | Runs on the same host |
| A ServiceM8 account | The whole point | You'll need a **private API key** and, to publish the button, an **add-on registration** |
| (Optional) A Stripe account | Online deposits | Use the **same** Stripe account as ServiceM8 Pay if you have it |

## Quick start

Full step-by-step (two hosting options, copy-paste commands) is in
**[`INSTALL.md`](INSTALL.md)**. The short version:

```bash
git clone https://github.com/<your-fork>/sm8-proposals-addon.git
cd sm8-proposals-addon
cp .env.example .env            # then edit .env with your details
python3 -m venv venv && . venv/bin/activate
pip install -r requirements.txt
# create the database, then:
python manage.py init-db        # creates tables + seeds default schedules
gunicorn -w 2 -b 127.0.0.1:8081 app:app
```

Then put it behind HTTPS and register it in ServiceM8 — see `INSTALL.md`.

## The easiest way to set this up: let Claude do it with you

If you use [Claude Code](https://claude.com/claude-code), open this repo and paste the
prompt in **[`docs/BUILD_WITH_CLAUDE.md`](docs/BUILD_WITH_CLAUDE.md)**. It tells Claude
to first **review the code for anything dodgy**, then **plan** your install (VPS or Mac
mini), then walk you through it **one step at a time**, checking in before anything
irreversible. It's written so a non-technical owner can follow along.

## Licence

MIT — see [`LICENSE`](LICENSE). Provided as-is, with no warranty. You are responsible
for your own deployment, your customers' data, and your legal/tax obligations.
