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
| [LICENSE.md](LICENSE.md) | Synedara's license |
| [docs/THIRD_PARTY_NOTICES.md](docs/THIRD_PARTY_NOTICES.md) | licenses of the third-party components |

```bash
git submodule update --init
ops/synedara install
```

## License

Synedara is free to use under the [Sustainable Use License](LICENSE.md). In short:

- **You may** use and change it for free, for yourself or inside your own company.
- **You may** pass it on free of charge for non-commercial purposes, with the license included.
- **You may not** sell it, on its own or as part of a paid product or service.

This summary only explains; the license text is what counts. For any other use, ask first by opening an issue. Hindsight
and the other third-party components keep [their own licenses](docs/THIRD_PARTY_NOTICES.md).
