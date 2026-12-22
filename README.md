# Synedara

Shared, self-hosted memory for AI agents and teams. Install it once, and every connected AI tool shares
one long-term memory that runs on your own server.

Synedara · Built on [Hindsight](https://github.com/vectorize-io/hindsight) (MIT).

- **Three settings:** `ai` (off/on), `access` (local/online), `banks`. Installs are fully reproducible and
  non-interactive.
- **One gateway** for the LAN and, optionally, OAuth-protected MCP for web AI assistants.
- **Only the configured banks** can be created or written.
- **Daily `guard` and `check`**, `backup`/`restore`, `snapshot compare`, and a safe engine `upgrade`
  with rollback.
- **Client machines** connected, updated and repointed with one command each, using the official
  coding-agents plugin.
- **Synedara Console** (being built): set up and maintain everything in the browser on your LAN. The
  `synedara` CLI stays for automation; both run the same operations.

| read | for |
|---|---|
| [docs/guide.md](docs/guide.md) | **start here:** quick guide to install, configure, connect and maintain |
| [docs/settings.md](docs/settings.md) | every setting |
| [docs/THIRD_PARTY_NOTICES.md](docs/THIRD_PARTY_NOTICES.md) | licences |

```bash
git submodule update --init
ops/synedara install
```
