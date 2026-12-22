# stack

The Synedara service stack (guide §3.2), run directly from the checkout:

| file | what |
|---|---|
| `compose.yaml` | base: gateway, engine, embeddings (`access=local`, `ai=off`) |
| `compose.ai-on.yaml` | `ai=on`: LLM provider from settings, the rest passed through from `engine-llm.env` |
| `compose.online.yaml` | `access=online`: public and auth-admin listeners; `auth` and `mcp` in the `online` profile |
| (rendered) `<runtime>/rendered/compose.codex.yaml` | `ai=on` with imported Codex logins (`--codex-login`): one writable mount per login |
| `images.env` | every image and model pin |
| `defaults.env` | product defaults; the runtime `settings.env` overrides them |
| `secrets.env.example` | shape of the runtime `secrets.env` (0600) |
| `extensions/` | Synedara's Hindsight extensions (bank allowlist), mounted read-only into the engine |

Runtime values come from the runtime directory (`SYNEDARA_RUNTIME_DIR`), never from here. The CLI
passes the env files in the order images → defaults → settings → secrets (later wins) and selects
the compose files from `ai` and `access`; `ops/tests/test_stack_render.py` shows the exact command.
