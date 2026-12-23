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

## Additional scopes

- Project identities can read `_shared/common/`. Set `common_write: true` on a registry entry to permit writing there. Fully isolated projects cannot use this space. `_bots/_shared/` is for bots and the owner.
- `_shared/_vault/` is owner-managed. An active project's `vault_grants` list can name exact relative files, for example `["cards/example.md"]`. The grant allows direct `docs_read` only. The vault is excluded from normal indexing and mirroring. Keep the default access guards enabled. Use a case-sensitive document filesystem.
- Scope bots to projects. For isolated projects, explicitly review `lead_bot` and `allow_read_from`. An unscoped bot is a privileged identity. Keep it outside shared client profiles.
- Fully isolated documents are excluded from semantic indexing. Standard isolated documents may reach configured embedding services. Use trusted services. Rebuild indexes when permissions change.
- docs-wiki is opt-in. It rejects restricted sources, masks common email and user-path patterns and checks for sensitive markers before generation and display. These checks have limits. Select only material approved for the model and owner audience. Derived text can be wrong. Check the source before relying on it. Disabling the module hides the reader. Existing state and backups require separate retention management.
- All owners can see discussion text and retained revisions, including information removed from a newer version of a source. The reader stores no author identity with these records. Never put secrets in discussion text. Removing a configured page and running the compiler clears its associated records from the active database. A confirmed policy denial also clears them during compilation. Missing files, incomplete headers or temporary generation failures can hide a page while retaining records for retry. Protect the state directory and backups accordingly.
