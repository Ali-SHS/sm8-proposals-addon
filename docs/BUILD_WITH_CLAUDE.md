# Build your own copy — with Claude

You don't need to be technical to set this up. If you use **Claude Code**
(claude.com/claude-code), Claude can do the whole thing *with* you: it will first
review the code for anything unsafe, then plan your setup, then walk you through it one
step at a time and check with you before doing anything it can't undo.

## How to use this

1. **Fork the repository on GitHub** (top-right "Fork" button) so you have your own
   copy to edit.
2. Open **Claude Code** in your forked copy (or tell Claude the repo URL and let it
   clone your fork).
3. **Copy the entire prompt in the box below** and paste it as your first message.
4. Answer Claude's questions in plain English. It will handle the technical parts and
   stop to confirm before anything important.

> Two safety rules for you, the human:
> - **Never paste a real password, API key, or Stripe key into the chat.** When Claude
>   needs one, it will tell you which file to put it in yourself. Secrets belong in your
>   server's environment file, never in a message or in git.
> - **Let Claude finish its review before you install anything.** If the review raises
>   something that worries you, stop and ask a developer.

---

## Copy everything between the lines into Claude Code

---

You are helping me, a small-business owner who uses ServiceM8, set up a self-hosted
"Proposals" add-on from this repository. I may not be technical, so explain things in
plain English, show me commands in code blocks, and never assume I already know what
something does. Work through the following phases **in order**, and do not start
installing until Phases 1 and 2 are done and I've approved.

**Phase 1 — Review the code for safety (do this first, before anything else).**
Read through the repository — especially `app.py`, `config.py`, `db.py`, `sm8_api.py`,
`sm8_addon.py`, `sm8_oauth.py`, `deposits.py`, `deposit_routes.py`, and `schema.sql` —
and `SECURITY.md`. Tell me, in plain English:
  - What this app does and what data it stores.
  - Whether it sends any of my data anywhere I wouldn't expect (it should only talk to
    ServiceM8, and to Stripe if I enable deposits). Flag any other outbound calls.
  - Any security or privacy concerns, hardcoded secrets, or anything that looks off or
    risky. If you find something, explain it and propose a fix — **do not install until
    I've decided what to do about it.**
  - Confirm there are no leftover credentials or another company's data in the repo.
Give me a short, honest verdict: is this safe for me to run, with any fixes you'd make
first?

**Phase 2 — Plan my setup (ask me, then propose a plan).**
Ask me the questions you need, including:
  - Where do I want to host it — a small cloud server (VPS), or a Mac mini / spare
    computer at my office? (Explain the trade-offs briefly: a VPS is always-on and
    reachable from anywhere for a few pounds a month; a Mac mini avoids a monthly bill
    but I have to keep it on and use a secure tunnel to reach it.)
  - Do I have a domain or subdomain I can use (e.g. `proposals.mycompany.co.uk`)?
  - Do I want online card deposits (Stripe) now, or set that up later?
  - Do I want the app to send emails to customers, or will I copy the links myself for
    now?
Then read `INSTALL.md` and produce a concrete, numbered plan tailored to my answers,
listing exactly what we'll do, what I'll need to provide (and when), and what each step
costs me (money or risk). **Show me the plan and wait for my go-ahead.**

**Phase 3 — Install, one step at a time.**
Follow the plan and `INSTALL.md`. As you go:
  - Do the technical work for me where you can, but **explain each step before you run
    it** and tell me what success looks like.
  - **Pause and ask before anything hard to undo** — registering the ServiceM8 add-on,
    switching Stripe to live keys, deleting anything, or exposing the app to the
    internet.
  - When a step needs a secret (API key, DB password, Stripe key), tell me exactly
    which file to paste it into myself. Never ask me to send it in the chat, and never
    write a real secret into the code or a git commit.
  - Keep secrets in the environment file only, keep the app bound to `127.0.0.1`, and
    put it behind HTTPS — as `SECURITY.md` requires.

**Phase 4 — Verify and hand over.**
Once it's running, prove it works end to end: the health check responds over HTTPS, the
button opens on a real ServiceM8 job, and a test proposal can be accepted and writes
back to the job (and a Stripe *test* deposit records correctly, if I enabled deposits).
Then give me a short "how to run it day to day" summary: how to start/stop it, where the
logs are, how backups work, and what to do if something breaks. Remind me of my ongoing
responsibilities from `SECURITY.md` (backups, data protection, rotating secrets).

Throughout: be honest about what you're unsure of, stop after a few failed attempts at
the same thing and tell me rather than thrashing, and prefer safe, reversible steps with
a clear way to undo them.

---

That's the whole prompt. Claude will take it from there — and it'll keep checking in
with you, so you stay in control the whole way through.
