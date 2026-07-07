# ServiceM8 Proposals Add-on — Project Context

## How to work (read first)
The working method for sessions on this repo — reading requests, verifying
claims, where to spend checking effort, how to report — is in the operating
manual, imported here so it loads automatically:

@OPERATING_MANUAL.md

## What this is
A self-hosted Flask add-on for ServiceM8: proposals/quotes with optional
deposits, supplier emails, auto-quote intake, and PDF generation. This is
the **generic, public** version — all company branding, identity, and
secrets come from environment variables (see `INSTALL.md` and `config.py`),
never from code.

## Ground rules
- **No deployment-specific or company-specific details in this repo** — no
  real company names, credentials, hostnames, or customer data. Anything
  like that belongs in the operator's env file, not in source.
- Accepted proposals are legal contracts: treat the database and generated
  PDFs as high-stakes state (see §3 of the operating manual).
- `sm8_api.py` here is the slim standalone client; deployments may swap in
  their own.
