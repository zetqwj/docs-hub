# Security and privacy

## Trust boundaries

Run the gateway on a trusted host. Use a private network and encrypted transport between devices. Keep the API, owner interface, SiYuan and search backends off the public internet. The local example binds published ports to loopback.

The owner UI accepts a trusted proxy identity in `Tailscale-User-Login`. The proxy must strip incoming copies and supply its own verified value. Anyone who can reach the listener directly can supply that header. Restrict the listener to the proxy and keep local demo hosts single-user. Administrative actions also require a challenge. Configure a persistent challenge secret for deployments. The built-in HMAC verifier requires trusted signing infrastructure.

## Access

- Assign individual bearer tokens to projects. The server stores SHA256 digests. Protect the registry, token files, state directory, backups and local client credentials.
- Shared projects allow normal peer reads. Isolated projects restrict peer reads, with explicit read grants and privileged roles. Fully isolated projects reserve access for the owner and the owning identity. Use project-specific tokens, not group principals, where isolation matters.
- Bot and infrastructure identities have broader permissions. Review assignments, parent relationships and any reader exceptions before granting credentials.
- `ai_policy: never-ai` excludes a document from agent access. Keep sensitive data out of titles, references, generated summaries and messages. Identifier checks on knowledge cards cannot guarantee anonymization.
- File access outside the gateway is controlled by the host. Document write modes govern the API. Restrict direct access to storage, replicas, search services and backups separately.
- Enable optional mirroring and embedding only when every destination is trusted for the data it receives. Mirrors and backups have independent access controls. Keep the read-only inbox separate from documents.

## Publication checklist

Keep live configuration, databases, attachments and credentials outside the source tree. Review staged files and the Git author and committer identities before publishing. Never paste a live credential into an issue. If exposed, revoke it.

For security reports, use a private channel such as the repository's private vulnerability reporting feature if enabled. Avoid public disclosure of sensitive details.
