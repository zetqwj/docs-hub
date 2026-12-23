# Docs Hub — Tailscale Sidecar Production Deployment Runbook

This runbook deploys the 3-container Tailscale sidecar stack (`tailscale-docs-hub`, `docs-gateway`, `siyuan-docs`) without touching host networking or exposing any host ports.

## 1. Seed Named Volumes & Secrets (No Secrets in Compose YAML)

1. Create Docker named volumes and seed `tailscale/serve-config.json` into `tailscale-docs-hub-config:/config/serve-config.json`.
2. Seed a strong SiYuan access auth code into `siyuan-docs-secrets:/siyuan/secrets/auth_code` (`chmod 0400`).
3. Seed `docs-gateway-state:/data/state/secrets/owner_challenge_secret` (`chmod 0400`), `projects.json`, and `tokens.json` (`chmod 0600`), ensuring ownership matches `${GATEWAY_UID:-1000}:${GATEWAY_GID:-1000}`:
   ```sh
   chown -R 1000:1000 /data/state
   ```
4. Verify `./data/docs` is writable by the gateway UID/GID (`1000:1000`) and `./data/inbox` is mounted read-only (`:ro`).

## 2. Defense-in-Depth (`TS_USERSPACE`)

Because `TS_USERSPACE: "true"` forwards Tailnet traffic to `127.0.0.1` inside the shared sidecar network namespace:
- Ports `8781` (owner approval & `/dash` UI) and `6806` (SiYuan) rely on BOTH Tailscale ACL `deny` rules for agent hosts AND `Tailscale-User-Login` (`OWNER_TAILSCALE_LOGINS`) + Passkey/challenge verification.
- Apply the additive Tailscale ACL in `tailscale/acl-docs-hub.hujson` (with all `tests` intact!) before enabling agent tokens.

## 3. First Login & Steady-State Switch

1. Replace `<TAILNET_DOMAIN>` and `<OWNER_TAILSCALE_LOGIN>` in a local transient copy (never commit real values).
2. Boot with `compose/docs-hub.first-login.compose.yaml` (`TS_BOOT_TIMEOUT: "10m"`):
   ```sh
   docker compose -p docs-hub -f compose/docs-hub.first-login.compose.yaml up -d
   ```
3. Approve the `docs-hub` node in Tailscale Admin Console and disable key expiry.
4. Immediately switch to steady state (`compose/docs-hub.steady.compose.yaml`):
   ```sh
   docker compose -p docs-hub -f compose/docs-hub.steady.compose.yaml up -d
   ```
   **NEVER** run `docker compose down -v` (it permanently destroys Tailscale state, Passkey DB, and SiYuan workspace).

## 4. Smoke Verification

- From an owner device:
  - `GET https://docs-hub.<TAILNET_DOMAIN>/approve` -> `200 OK`
  - `GET https://docs-hub.<TAILNET_DOMAIN>/dash` -> `200 OK` (mobile dashboard)
  - `GET https://docs-hub.<TAILNET_DOMAIN>/` -> SiYuan UI
- From an agent host:
  - `GET http://docs-hub.<TAILNET_DOMAIN>:8780/healthz` -> `200 OK` with `hub_version: "0.2.0"`
  - Port `:443`, `:6806`, `:8781` -> connection refused / blocked by Tailscale ACL.
