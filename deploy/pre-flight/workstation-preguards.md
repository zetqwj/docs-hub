# Client checklist

- Use a separate credential for each client identity. Keep configuration and secrets outside the source tree.
- Verify that the workspace points to the intended project. Check read access with a sample document.
- Limit network access to the required listeners. Verify that ordinary clients cannot reach owner or search services.
- Review the [deployment notes](../RUNBOOK_DEPLOY.md) and [security model](../../SECURITY.md) before connecting real data.
