# `deploy/` — Production Tailscale Sidecar Deployment Bundle

Self-contained deployment templates and automated security validator for running **Docs Hub** behind a dedicated Tailscale sidecar node (`docs-hub`) with zero host ports published.

## Contents

- `compose/docs-hub.first-login.compose.yaml` — Initial Tailscale enrollment compose (`TS_BOOT_TIMEOUT: "10m"`)
- `compose/docs-hub.steady.compose.yaml` — Steady-state production compose (omits `TS_BOOT_TIMEOUT`)
- `tailscale/serve-config.json` — Tailscale Serve HTTPS `:443` proxy map (`/`, `/approve`, `/dash`, Funnel disabled)
- `tailscale/acl-docs-hub.hujson` — Least-privilege Tailscale ACL template + mandatory ACL tests
- `backup/sync_to_backup_nas.sh` — Dry-run-by-default Tier-2 `rsync` backup script
- `backup/3tier-backup-runbook.md` — 3-2-1 backup architecture guide
- `pre-flight/workstation-preguards.md` — Client workstation pre-flight guardrails
- `RUNBOOK_DEPLOY.md` — Step-by-step deployment & smoke verification runbook
- `validate_deploy_bundle.py` & `tests/test_deploy_bundle.py` — Automated bundle hygiene & security validator

## Run Validator & Tests

```sh
python3 deploy/validate_deploy_bundle.py
python3 -W error -m unittest discover -s deploy/tests -p 'test_*.py' -v
```
