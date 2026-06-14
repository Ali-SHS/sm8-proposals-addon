# Security & privacy — read before deploying

This app holds customer personal data, produces legally-binding accepted quotes, and
(optionally) takes card payments. This document explains how it protects those, the
**one assumption you must respect**, and your responsibilities as the operator.

## The trust model (how access is controlled)

There are three kinds of access, each gated differently:

1. **Customers** reach a single proposal through a private link:
   `/p/<token>` where the token is a 160-bit cryptographically-random string
   (`secrets.token_urlsafe`). It is effectively unguessable. Anyone holding the link
   can view and accept that one proposal — so **treat the link as a secret**: only
   ever send it to the intended customer. There is no customer login.

2. **Your staff** reach the builder UI only from **inside ServiceM8**. ServiceM8 signs
   each add-on request as a JWT using your add-on **App Secret**; the app verifies that
   signature (HMAC-SHA256, constant-time compare) before showing anything. Requests
   without a valid signed token get `403`. So the builder is not an open web page.

3. **The app -> ServiceM8 / Stripe** uses your secret keys, which live only in your
   server's environment file — never in the code or the database.

## (!) The one assumption you must respect: one ServiceM8 account per instance

This build is designed for **a single business running its own copy**. Inside one
instance, builder pages are addressed by a numeric proposal id and are **not** further
scoped to a specific ServiceM8 account. That is completely safe when the instance
serves exactly one ServiceM8 account (the normal case — you run your own server for
your own company).

**Do not point multiple unrelated ServiceM8 accounts at one shared instance** (e.g.
don't try to run it as a multi-tenant SaaS for several companies) without first adding
per-account scoping to every builder route and database query. As shipped, staff from
one account that shares an instance could reach another account's proposals by id.

For the intended use — **fork it, run your own** — this is a non-issue. It's documented
here so nobody repurposes it as shared hosting unaware.

## What's already done for you

- **No secrets in the code or repo.** All keys/passwords come from the environment.
  The `.gitignore` blocks `*.env`, token files, and PDFs from ever being committed.
- **SQL is parameterised** throughout (no string-built queries); the few dynamic
  `UPDATE` column lists are restricted to a fixed allow-list of column names.
- **Uploaded files** are stored under random names, served only through a proposal's
  secret link, and capped in size (`PROPOSALS_MAX_UPLOAD_MB`, default 25).
- **Stripe webhooks** are verified by signature with a 5-minute replay window, and
  deposit recording is idempotent (a payment is written to ServiceM8 at most once).
- **Accepted versions are immutable** — once a customer accepts, that version is frozen
  as the legal record and can't be edited.
- **Deposits and the add-on button are off by default** — you opt in by setting keys.

## What you must do (operator responsibilities)

- **Run it behind HTTPS, and keep the app on `127.0.0.1`.** Only your reverse proxy
  (nginx/Caddy/Cloudflare Tunnel) should be public. The app trusts the
  `X-Forwarded-Host`/`-Proto` headers from that proxy to build callback URLs, so the
  proxy must set them and the app must not be reachable except through it.
- **Protect the environment file** (`chmod 600`, root/owner only). It contains every
  secret.
- **Turn off test mode in production.** `PROPOSALS_ADDON_DEV=1` bypasses the signed
  request check — it's for pre-launch testing only. Remove it before go-live.
- **Use a strong database password** and don't expose Postgres to the internet.
- **Back up the database and accepted PDFs off-server, daily** (see `INSTALL.md` step
  9). Accepted PDFs are contracts; losing them is a legal/financial problem, not just
  an inconvenience.
- **Rotate any secret that may have been exposed** — your ServiceM8 API key, add-on
  secret, and Stripe keys. Rotate immediately if a laptop/transcript/screenshot leaks
  one.
- **Mind data-protection law (UK GDPR / your local equivalent).** You become the data
  controller for the customer data this app stores. Have a lawful basis, a retention
  policy, and a way to delete a customer's data on request.

## Reporting a problem

If you find a security issue in the code, open a private report to the maintainer of
the repository you forked from rather than a public issue. If it's in **your** fork,
it's yours to fix — review changes before deploying them.

## A note on "a friend sent me this"

Forking and running someone else's server software is genuinely useful, but do it with
eyes open: **review the code (or have Claude review it) before you run it**, deploy it
step by step with a rollback plan, and don't paste real secrets into any chat or commit
them to git. The companion prompt in `docs/BUILD_WITH_CLAUDE.md` is built around
exactly that discipline.
