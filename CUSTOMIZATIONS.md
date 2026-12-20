# Local customizations

This private repository is a snapshot of the WorkBuddy2API Hub source tree used for a private deployment. It contains source code only; runtime account credentials, API keys, usage logs, caches, and compiled bridge binaries are intentionally omitted.

## Additions in this snapshot

- `wb_sms_login.py` — in-process phone/SMS login coordinator for the management panel. It drives an isolated headless browser only for the official login page and never stores SMS codes.
- `wb_proxy.py` — adds `/accounts/sms/send`, `/accounts/sms/verify`, and `/accounts/sms/cancel`; default account ordering is oldest-added first; nickname fields are returned without phone masking on the local panel API.
- `dashboard.html` — refreshed responsive UI for the next-generation panel:
  - phone/SMS login and browser OAuth tabs in the account login dialog
  - compact mobile tables for the account list, currently-disabled overview, and check-in/activity history
  - fixed mobile sidebar open/close (backdrop, close button, Escape) and top-bar icon sizing
  - global visual polish and neutral tap highlight

## Not included

- `accounts/` (OAuth credentials, cookies, notes, cached balances)
- `usage/` and runtime logs/caches
- `.apikey`, admin tokens, personal phone numbers, deployment hostnames, and database/env secrets
- `bin/` prebuilt TLS bridge binaries and other generated release artifacts

Run instructions and upstream attribution remain in `README.md` and `LICENSE`.
