# Quickstart

Run from the root of a fresh checkout. These examples use a POSIX shell, Python 3.11+ and Git. The local services listen on loopback. Use a trusted, single-user development host.

## Create a disposable local library

Use an empty directory. Keep the terminal open while trying the examples. The sample registry stores only the token digest.

```sh
umask 077
export DOCS_HUB_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
export DOCS_HUB_GATEWAY_URL=http://127.0.0.1:8780
python3 - <<'PY'
import hashlib, json, os
from pathlib import Path

root = Path("examples/data")
root.mkdir()
for name in ["docs", "state", "inbox", "client"]:
    (root / name).mkdir()
for name in ["projects", "tokens"]:
    data = json.loads(Path(f"examples/{name}.example.json").read_text())
    if name == "tokens":
        data["tokens"][0]["token_sha256"] = hashlib.sha256(os.environ["DOCS_HUB_TOKEN"].encode()).hexdigest()
    (root / "state" / f"{name}.json").write_text(json.dumps(data))
(root / "client/.docs-hub.json").write_bytes(Path("examples/.docs-hub.example.json").read_bytes())
PY
```

The setup stops if `examples/data` exists. To reuse a library, supply its existing token from your credential manager. For long-term use, keep the original token in a credential manager before closing the shell. Use separate credentials for each project.

## Start the gateway

Choose one method. Keep the same shell for the client checks.

### Local Python

```sh
DOCS_ROOT="$PWD/examples/data/docs" STATE_DIR="$PWD/examples/data/state" \
INBOX_ROOT="$PWD/examples/data/inbox" API_HOST=127.0.0.1 OWNER_UI_HOST=127.0.0.1 \
OWNER_TAILSCALE_LOGINS=owner@example.com PYTHONPATH=gateway/src \
env -u DOCS_HUB_TOKEN python3 -B -m docs_gateway.server.main &
gateway_pid=$!
```

Stop the local process with `kill "$gateway_pid"` after testing.

### Docker Compose

```sh
export GATEWAY_UID="$(id -u)" GATEWAY_GID="$(id -g)"
docker compose -f examples/docker-compose.starter.yaml up -d --build
```

Use a non-root account that owns the bind mounts. The container needs to write to the documents and state directories and read the token digest. Keep the UID and GID settings for subsequent Compose commands.

## Check document editing

Wait for the health endpoint to respond. The first request creates the project overview. The second appends a Markdown fragment to the same file.

```sh
curl -fsS "$DOCS_HUB_GATEWAY_URL/healthz"
python3 - <<'PY'
import json, os, urllib.request

for tool, fragment in [("docs_create", "# Welcome\n"), ("docs_append", "\nThis page is editable.\n"), ("docs_read", "")]:
    payload = {"target": "project-alpha", "path": "README.md"}
    if fragment:
        payload["markdown"] = fragment
    request = urllib.request.Request(
        os.environ["DOCS_HUB_GATEWAY_URL"] + "/api/v1/tools/" + tool,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + os.environ["DOCS_HUB_TOKEN"]},
    )
    with urllib.request.urlopen(request) as response:
        print(tool, json.load(response)["data"]["rel_path"])
PY
```

The file lives at `examples/data/docs/projects/project-alpha/README.md`. For a different overview, change the project's `overview` in the registry and restart the gateway. No specific document template is required.

## Connect an MCP client

```sh
PYTHONPATH=mcp-bridge/src python3 -B -m docs_hub_mcp --workspace examples/data/client --check
```

Look for `detected` and `token_configured`. This checks discovery. The document requests above check authorization. See [client setup](mcp-bridge/INSTALL_GUIDE.md) for stdio integration.

## Owner and optional services

The owner dashboard at `/dash` needs an authenticated reverse proxy. A direct browser request normally gets a 403. For local testing on this trusted development host only, verify the response with the configured test identity.

```sh
curl -fsS -H 'Tailscale-User-Login: owner@example.com' http://127.0.0.1:8781/dash/api/overview
```

For a private deployment, review [Security](SECURITY.md) and the [deployment templates](deploy/README.md).

- **SiYuan** — Supply your own `SIYUAN_AUTH_CODE` and gateway `SIYUAN_TOKEN` through your secret manager. Start Compose with `SIYUAN_ENABLED=true` and `--profile siyuan`. Only connect a trusted notebook server.
- **Semantic search** — Start Compose with `SEMANTIC_ENABLED=true` and `--profile semantic`. Model downloads may take time. The gateway queues new changes. To backfill existing Markdown after the services are ready, run the following in the same Compose environment. Use a dedicated collection. Backfill removes stale vectors for documents no longer present.

```sh
SEMANTIC_ENABLED=true docker compose -f examples/docker-compose.starter.yaml --profile semantic up -d
docker compose -f examples/docker-compose.starter.yaml exec -T docs-gateway python3 - <<'PY'
from docs_gateway.adapters.semantic_reindex import reindex_track_a
from docs_gateway.server.main import build_service_from_env

service = build_service_from_env()
assert service.semantic_client, "Enable semantic search first"
result = reindex_track_a(service.storage, service.registry, service.semantic_client)
print("Indexed", result["indexed_docs"], "failed", len(result["failed_docs"]))
PY
```

## Optional docs-wiki

After creating the sample README, restart the local Python gateway with `DOCS_WIKI_CONFIG` exported to the absolute path of [this example](examples/docs-wiki.example.json). For the Compose starter, copy the example into the mounted state directory as `wiki.json`, set `DOCS_WIKI_CONFIG=/data/state/wiki.json` and recreate the gateway. Open `/dash/wiki` through the authenticated owner interface. The example uses local excerpts and runs once on startup.

Each key in `pages` starts with `articles/`, `concepts/`, `projects/` or `ideas/` and a lowercase slug. Give it a title, one active shared project and 1–12 explicit Markdown paths relative to that project. A concept can have separate sources. Exact title mentions and `[[concepts/slug|label]]` links create connections. Search the library, follow backlinks or expand a source to check the excerpt against the current document.

```json
{
  "interval_seconds": 3600,
  "pages": {
    "articles/garden": {"project": "garden", "title": "Garden", "tags": ["spring"], "sources": ["seasons/spring.md"]},
    "concepts/pollen": {"project": "garden", "title": "Pollen", "sources": ["plants/pollen.md"]}
  }
}
```

The reader has a Korean interface and supports light and dark themes. On the home page, search titles, body text and tags or browse by category. The article view (`본문`) builds a collapsible outline from Markdown headings and renders pipe tables and footnotes. Expand a citation for the source text or open its formatted view. Existing `/dash/wiki?page=articles/garden` links still work.

- **토론** opens owner discussions. Reply to a thread or close it with a final reply. All authenticated owners share the same threads.
- **역사** compares a compiled revision with the preceding retained revision. Up to 20 revisions per page are stored locally, starting with the first compilation using this reader.
- **열람 이력** shows daily page views for the last 30 days in UTC when `DOCS_HUB_USAGE=true`. Counts are off by default. This setting also enables gateway usage counts.

Use a positive interval of at least 60 seconds for recurring compilation. To opt into generation, add top-level `endpoint` (full OpenAI-compatible chat completions URL), `model` and optional `instructions`. Supply `DOCS_WIKI_API_KEY` to the gateway process if required. The sample Compose files omit model credentials. Use a private override to supply them. Restart after editing the configuration.

The model receives the title and up to 8,000 characters per source. Review content and provider policies before enabling it. Model calls may incur charges. A source change invalidates its derived page until the next successful compilation. The compiler never edits the originals.
