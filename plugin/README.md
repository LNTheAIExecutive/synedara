# plugin

Client rollout for coding agents (guide §3.5): the official, unmodified Hindsight coding-agents plugin at
the version of the pinned engine release, connected without hand-editing.

- `public/` is served by the gateway's LAN listener at `/synedara/`:
  - `synedara-client` — the client command (Python 3.10+, standard library): `connect`, `update`,
    `repoint`, `status`. It writes the plugin config (0600: server, token, `autoUpdate: false`, nightly
    page trigger, a configured bank) and runs the official installer non-interactively with
    `--server self-hosted`;
  - `plugin-version` — the plugin version clients must run; moves with the submodule (guide §10.2).
- Credentials reach a client only through `synedara client enroll` on the server: a short-lived,
  single-use code, served once on the enrollment port and then closed.
