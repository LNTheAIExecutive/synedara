# Settings reference

Settings live in `<runtime>/settings.env` and override the product defaults in `stack/defaults.env`.
Pins live in `stack/images.env`. `settings.env` holds only the settings set for the install, and
`SYNEDARA_BANKS` (derived from the banks file): those given with `--settings` or `--set` (also a value equal to
its default), changed on a Console page, or answered in the setup wizard or `install --interactive` differently
from the value the install has (an answer left at its default is not recorded). Every other setting and every pin
is read from the checkout, so an update of the checkout moves them; a new engine pin is applied by `upgrade`. A
`settings.env` written by an earlier version holds a copy of every pin and default: the pins in it are never
read, and the next changing command removes the copies once (a value equal to its default cannot be told from a
copy and follows the default from then on).

Change settings with `ops/synedara configure --set KEY=VALUE`, or on the Synedara
Console's pages (the settings no other page covers are on its Advanced page). At install, the setup wizard in the
Console and `ops/synedara install --interactive` in a terminal ask the same steps with the same checks and write
the same settings (`docs/guide.md`); neither asks a setting by its name.

Every setting is checked before anything is written. `--set` (and `--settings FILE`) take only the settings
listed here: a key without the `SYNEDARA_` prefix, or a misspelt one, is refused, and so are the image pins of
`stack/images.env` (reviewed, never set per install; `SYNEDARA_ENGINE_IMAGE_OVERRIDE` runs another engine).
Further rules: bind addresses, also those in `SYNEDARA_EXTRA_LAN_PORTS`, are IP addresses (`0.0.0.0` for every
one); `*_CPUS` are a number of at least 0.01 and `*_MEMORY` an amount of at least 6m with a unit (`b`, `k`,
`m`, `g`, `t`, optionally `b`/`ib`: `512m`, `4g`), Docker's minimums; `SYNEDARA_PUBLIC_TRUSTED_PROXIES` is
`private_ranges` or IP addresses and ranges (`/prefix`, no netmask, no zone) separated by spaces; `SYNEDARA_RERANKER_PROVIDER` is one of the
engine's (`local`, `tei`, `cohere`, `openrouter`, `flashrank`, `onnx`, `litellm`, `litellm-sdk`, `zeroentropy`,
`siliconflow`, `nvidia`, `google`, `alibaba`, `typesafe` (deprecated upstream), `hindsight`, `rrf`, `jina-mlx`); `SYNEDARA_ENGINE_IMAGE_OVERRIDE` is empty or
an image with a tag or digest; the preflight minimums are whole numbers; `SYNEDARA_CLIENT_DEFAULT_BANK` is empty
or a listed bank; extra LAN ports are distinct from each other and from the other ports; with
`SYNEDARA_CONSOLE_TLS=on` the certificate and key must load. A change of the Console's own listener or HTTPS
settings restarts the Console when it runs (a restart a failed run did not do is owed to the next); when it does
not start on them, the settings it last listened with are restored and it starts on those; when it does not
start on those either, it is not running, its previous settings stay saved, and `synedara console start` starts it
(the new settings are then applied again with `configure`). A change of
`SYNEDARA_EMBEDDINGS_CPUS` also sets the embedding model's thread count again.

## The three settings

| setting | values | meaning |
|---|---|---|
| `SYNEDARA_AI` | `off` / `on` | `off`: store and recall (Hindsight's no-LLM mode). `on`: also fact extraction, consolidation, reflect and knowledge pages |
| `SYNEDARA_ACCESS` | `local` / `online` | `local`: LAN only. `online`: also OAuth-protected public MCP for web AI assistants |
| banks | `--bank id=mission`, `--banks-file` | the only banks that may exist or be written, each with its full configuration (see [The banks file](#the-banks-file)). Kept in `<runtime>/banks.json` (0600); `SYNEDARA_BANKS` is derived from it |

## The banks file

A JSON list, one entry per bank. Only `id` is required. The example
[`docs/examples/banks.json`](examples/banks.json) has one bank with only a mission and one with every key (a
template with a mental model and a directive, a webhook with `secret_key`, `page_trigger`). The Console's setup
wizard (banks step) and its Add a bank page offer the same file as a download and explain each key. An unknown
key is refused with the key to use where one maps clearly (`bank_id` → `id`, `display_name` → `name`,
`manifest` → `template`).

| key | meaning |
|---|---|
| `id` | bank id: letters, digits, `.`, `_`, `-`, up to 64, starting with a letter or digit |
| `name` | the bank's display name, as the admin UI and the assistants' bank list show it. One line, not empty, no control characters. Set on the live bank after its template; without it the live name is left as it is (a new bank's name is its id), and `check` notes a live name other than the id |
| `mission` | shorthand for the template's `bank.reflect_mission`. Given in both places with different text: refused. Empty: sets nothing. Control characters (other than tab and line breaks) are refused |
| `template` | Hindsight's own **bank template manifest**, inline or as a file path relative to the banks file (stored inline in the runtime). `version` (`"1"`); `bank`: per-bank configuration (the reflect, retain and observations missions, extraction mode, chunk sizes, `enable_observations`, `enable_auto_consolidation`, dispositions, `memory_defense`, entity labels and `entities_allow_free_form`, retain strategies, recall and consolidation tuning; no credentials); `mental_models` (each needs an `id`, by which it is matched); `directives` (each needs a `name`, by which it is matched). The engine serves the full JSON Schema at `GET /v1/bank-template-schema`. Mental models need `ai=on` |
| `webhooks` | the bank's webhooks, matched by `url` (http or https): `event_types` (`retain.completed`, `consolidation.completed`, `memory_defense.triggered`), `enabled`, `http_config` (`method` `GET` or `POST`, `timeout_seconds`, `headers`, `params`), `secret_key` |
| `page_trigger` | `nightly` (default) or `manual`: how `guard` schedules the bank's knowledge pages |
| `purpose` | one line (more lines and control characters are refused) describing what belongs in the bank, for agent instructions |

Rules:
- Every entry and manifest is checked before anything is applied: unknown keys are refused at every level
  (the engine itself would silently ignore a misspelt setting), then each manifest is validated by the
  engine (an import with `dry_run=true`). The engine has no dry run for webhooks, so Synedara applies the
  engine's own creation check first: the URL (http or https, with a host), and a host given as a private,
  loopback or link-local address, which is refused unless the engine setting
  `HINDSIGHT_API_WEBHOOK_ALLOWED_HOSTS` lists it. Synedara also refuses what the engine would store but never
  deliver as written: an unknown event type, a method other than `GET` or `POST` (the engine sends it as
  `POST`), and a timeout that is not a positive whole number. A refused file is not saved, and nothing is
  applied.
- With the engine stopped, `configure` starts the stack with the current configuration first, to check
  the file; it stays running, also when the file is refused.
- `install` and `configure` apply the file through the engine's template import, then the webhooks.
  Only what differs from the live bank is written. Nothing the file does not mention is changed or
  deleted: omitted settings, mental models, directives and webhooks stay as they are, and are listed as
  "not in the banks file". The one exception is asked for per bank: `configure --remove-unlisted-items BANK`
  resets that bank's live settings the file does not name to the engine's defaults and removes its live
  mental models, directives and webhooks the file does not name (the Console's Banks page uses it for what is
  cleared or removed in its form, and for Revert); they are listed in `--preview` first.
- When a bank already exists and differs from the file, the differences are shown first and applied only
  after confirmation, or with `--accept-bank-diff`.
- A webhook's signing secret is never written in the banks file. `secret_key` names a
  `SYNEDARA_WEBHOOK_SECRET_<NAME>` value imported with `--secrets-file`. It is sent when Synedara creates
  the webhook. The engine never returns secrets, so they are not compared; to change one, delete the
  webhook in the admin UI and run `configure` again.
- Header and parameter values in `http_config` are compared, but never printed. Webhook URLs are printed as
  scheme and host with a fingerprint (`https://hooks.example.com/<redacted:1a2b3c4d>`), because services
  carry secrets in the path. A file with such masked values (a printed `bank export`) is refused.
- Banks are added only with `synedara configure` or on the Synedara Console's Banks page (the same validation
  and apply path). A bank created in Hindsight's admin UI is refused by the allowlist; settings of listed banks
  edited in the admin UI show up as differences in `check` until the banks file takes them (`synedara bank
  adopt`, or the Banks page's Keep) or is applied again (`configure`, or Revert).

## Network

| setting | default | meaning |
|---|---|---|
| `SYNEDARA_LAN_BIND`, `SYNEDARA_LAN_PORT` | `0.0.0.0`, `8750` | LAN listener |
| `SYNEDARA_LAN_URL` | — | how client machines reach the LAN listener (needed by `client enroll`) |
| `SYNEDARA_PUBLIC_BIND`, `SYNEDARA_PUBLIC_PORT` | `127.0.0.1`, `8751` | public listener (online); a proxy on another host needs a LAN bind address |
| `SYNEDARA_AUTH_ADMIN_BIND`, `SYNEDARA_AUTH_ADMIN_PORT` | `0.0.0.0`, `8752` | Keycloak admin console listener (online, LAN) |
| `SYNEDARA_PUBLIC_TRUSTED_PROXIES` | `private_ranges` | proxies whose `X-Forwarded-*` the public listener trusts (Caddy `trusted_proxies`) |
| `SYNEDARA_ENROLL_BIND`, `SYNEDARA_ENROLL_PORT` | `0.0.0.0`, `8753` | one-shot enrollment listener of `client enroll` |
| `SYNEDARA_CONSOLE_BIND`, `SYNEDARA_CONSOLE_PORT` | `0.0.0.0`, `8754` | the Synedara Console's own LAN listener (never on the public listener); the port must differ from every other port setting |
| `SYNEDARA_CONSOLE_TLS` | `off` | `on`: the Console serves HTTPS with the two files below (checked as a pair when it starts); `off`: plain HTTP, so its password and session cookie cross the LAN unencrypted |
| `SYNEDARA_CONSOLE_TLS_CERT`, `SYNEDARA_CONSOLE_TLS_KEY` | — | the operator's certificate and key files (PEM); required with `SYNEDARA_CONSOLE_TLS=on`. The Console never creates certificates |
| `SYNEDARA_EXTRA_LAN_PORTS` | — | further host ports for the LAN listener, `port` or `bind:port`, comma-separated (e.g. to keep a legacy port during a move); rendered as `<runtime>/rendered/compose.ports.yaml` |

## Online access

| setting | meaning |
|---|---|
| `SYNEDARA_MCP_HOSTNAME`, `SYNEDARA_MCP_URL` | public MCP hostname and URL (TLS at the customer's proxy) |
| `SYNEDARA_AUTH_HOSTNAME`, `SYNEDARA_AUTH_URL` | public auth hostname and URL |
| `SYNEDARA_AUTH_ADMIN_URL` | the Keycloak admin console's LAN URL (`KC_HOSTNAME_ADMIN`) |
| `SYNEDARA_REALM` | realm name (default `synedara`, never `master`); an existing realm is reused |
| `SYNEDARA_MCP_DEFAULT_BANK` | bank header agentgateway injects (each tool's `bank_id` still overrides it) |
| `SYNEDARA_DCR_TRUSTED_HOSTS` | redirect hosts allowed to register as OAuth clients, comma-separated host names (no scheme, no wildcard); empty = no self-registration; the realm is set to exactly this list |

The URL settings (`SYNEDARA_LAN_URL`, `SYNEDARA_MCP_URL`, `SYNEDARA_AUTH_URL`, `SYNEDARA_AUTH_ADMIN_URL`) are saved
without a trailing slash (`https://mcp.example.com/` is saved as `https://mcp.example.com`), so the realm's
audience, the MCP edge's issuer and audience, and `KC_HOSTNAME` all use the same value.

The realm's sign-in user `synedara-mcp` is created with the profile Keycloak's default user profile requires
(email `synedara-mcp@<SYNEDARA_AUTH_HOSTNAME>`, first name `Synedara`, last name `MCP`, email verified), so a
web assistant's sign-in shows no "update profile" form. A reused user (restored Keycloak data) gets only the
values it lacks. After a new realm (a fresh install, or a switch to online) the MCP edge is restarted, because it
loads the realm's keys when it starts; every install and configure with online access then checks that `/mcp`
on the public listener asks for a token with the sign-in metadata.

## Engine

| setting | default | meaning |
|---|---|---|
| `SYNEDARA_ENGINE_IMAGE_OVERRIDE` | — | run another Hindsight image instead of the pin (`check` reports it) |
| `SYNEDARA_RERANKER_PROVIDER` | `local` | reranker provider (`local` = the bundled cross-encoder) |
| `SYNEDARA_RERANKER_CANDIDATES_LOW` | `100` | candidates the local reranker scores for a `budget=low` recall (the coding plugin's and background lookups), 0 to 100000; 0 = the engine's 300. Each one costs reranker time |
| `SYNEDARA_RERANKER_BUCKET_BATCHING` | `true` | `true` or `false`: the local reranker batches candidates of similar length (same scores, less work) |
| `SYNEDARA_REFLECT_MAX_ITERATIONS` | `6` | ai=on: tool-call rounds reflect may take before it must answer, 1 to 100 (engine default 10) |
| `SYNEDARA_REFLECT_WALL_TIMEOUT` | `900` | ai=on: reflect's wall-clock limit in seconds, 0 to 86400, 0 = none (engine default 300); knowledge-page refreshes on a large bank run longer than 300 |
| `SYNEDARA_ENGINE_WORKER_ID` | `synedara-engine-worker-0` | the engine's worker id. It recovers claimed tasks on restart only for this id; `restore` releases tasks of other ids |
| `SYNEDARA_ENGINE_HEALTH_INTERVAL`, `SYNEDARA_ENGINE_HEALTH_RETRIES`, `SYNEDARA_ENGINE_HEALTH_START_PERIOD` | `30s`, `3`, `180s` | the engine's health check. Raise the start period when a large restored database migrates on first start |
| `SYNEDARA_GATEWAY_HEALTH_*`, `SYNEDARA_EMBEDDINGS_HEALTH_*`, `SYNEDARA_AUTH_HEALTH_*` (`_INTERVAL`, `_RETRIES`, `_START_PERIOD`) | gateway and embeddings `30s`, `3`, `20s`; auth `30s`, `5`, `120s` | the other services' health checks, same form |
| `SYNEDARA_LLM_PROVIDER` | — | `ai=on`: the provider (no default). In the Console and the setup wizard each LLM (primary, failover members, per-operation and vision models) is set in its own fields: the provider, grouped by what it needs, then its model (chosen from the list the provider gives for the credential, where it has one), credential, base URL (`HINDSIGHT_API_*LLM_*BASE_URL`; the model server's address as the engine reaches it, never a loopback address) and Codex login. The providers the Console cannot sign in (`chatgpt`, `cursor`, `github-copilot`, `nous`, `xai-oauth`, `antigravity`, `vertexai`, `bedrock`, `llamacpp`, `litellmrouter`) are not offered there; the command line still takes every built-in engine provider (not upstream's custom `package.module:Class` providers) |
| `--llm-setting HINDSIGHT_API_*LLM_*=…` | — | `ai=on`: model, failover, per-operation models and the vision model (`HINDSIGHT_API_VLM_*`) (`<runtime>/engine-llm.env`, 0600). No credentials on the command line. `SYNEDARA_LLM_PROVIDER` is stored in lower case |
| `--llm-env FILE` | — | the same as a KEY=VALUE file, credentials included (LLM API keys, the Claude long-lived token as `HINDSIGHT_API_LLM[_<n>]_API_KEY`) |
| `--codex-login [<n>=]DIR` | — | import a Codex login (its `auth.json`) for the primary LLM or member `<n>` (`OP_<n>` for an operation chain); sets `HINDSIGHT_API_LLM[_<n>]_CODEX_HOME` and mounts the copy writable (`<runtime>/llm/codex[-<n>]`, owned by uid 1000, 0600) |
| `--engine-setting HINDSIGHT_API_*=…` | — | further engine settings, passed through unchanged (`<runtime>/engine.env`), e.g. `HINDSIGHT_API_LLM_OUTPUT_LANGUAGE`. A key Synedara sets itself is refused, with the setting that changes it. No credentials on the command line |
| `--instructions FILE` | — | agent instructions for coding agents and web assistants (`<runtime>/instructions.md`) |
| `--engine-env FILE` | — | the same as a KEY=VALUE file, credentials included (e.g. telemetry headers); refused unless mode 0600 or stricter |

Product defaults that are not settings, with their reasons, are in `stack/compose.yaml`:

- authentication on REST and MCP;
- the admin UI keys;
- the bank allowlist;
- `shm_size`;
- the retain timeout;
- the knowledge-page refresh floor (`ai=on`);
- the stable worker id;
- the embeddings configuration.

## Resources and preflight

| setting | default | meaning |
|---|---|---|
| `SYNEDARA_ENGINE_CPUS` / `_MEMORY` | `3` / `4g` | the engine's CPU and memory limits (a number above 0; an amount with a unit such as `512m` or `4g`) |
| `SYNEDARA_ENGINE_THREADS` | `16` | threads of the engine's local reranker (`OMP_NUM_THREADS`, `MKL_NUM_THREADS`), 1 to 256; 16 is the engine's own cap. The best value depends on the host: on a 40-core host 300 candidates took 11.2 s on 8 threads, 7.7 s on 16 and 7.3 s on 32; on a 30-core host shared with the embedding service, 8 threads beat 12 and 30 |
| `SYNEDARA_EMBEDDINGS_CPUS` / `_MEMORY` | `2` / `1g` | the embeddings service's limits (the CPUs are also the embedding model's thread count) |
| `SYNEDARA_GATEWAY_CPUS` / `_MEMORY` | `0.5` / `256m` | the gateway's limits |
| `SYNEDARA_AUTH_CPUS` / `_MEMORY` | `1` / `1g` | the sign-in service's limits (online) |
| `SYNEDARA_MCP_CPUS` / `_MEMORY` | `0.5` / `256m` | the MCP edge's limits (online) |
| `SYNEDARA_MIN_RAM_MB_LOCAL` / `_ONLINE` | `6144` / `7168` | preflight's minimum RAM in MB, by access (a whole number) |
| `SYNEDARA_MIN_DISK_GB_LOCAL` / `_ONLINE` | `25` / `27` | preflight's minimum free disk in GB, by access (a whole number) |

## Operations

| setting | default | meaning |
|---|---|---|
| `SYNEDARA_GUARD_NIGHTLY_CRON` | `0 3 * * *` | daily time (UTC, fixed minute and hour) where the guard's reset window starts; also given to clients |
| `SYNEDARA_GUARD_RESET_WINDOW_MINUTES` | `120` | length of that window (1 to 1440); each reset page gets its own minute in it. A cron restricted to some days may not cross midnight |
| `SYNEDARA_SCHEDULE_GUARD`, `SYNEDARA_SCHEDULE_CHECK` | `30 3 * * *`, `0 4 * * *` | when the daily guard and check run: five cron fields as the system cron reads them (ASCII numbers, `*`, ranges, steps, lists, month and weekday names) or a macro (`@daily`, `@hourly`, `@weekly`, `@monthly`, `@yearly`, `@annually`, `@midnight`), in the server's local time. Checked: `@reboot`, other forms (such as `1/2`) and a schedule that never runs (31 February) are refused, also when stored before; correct them on the Console's home page or with `configure --set` |
| `SYNEDARA_SCHEDULE_WATCH` | `*/5 * * * *` | when the LLM watch runs (it alerts on a failing LLM), in the same cron form and local time as the two above; written into the crontab with them |
| `SYNEDARA_ALERT_FAILURES` | `3` | an LLM that fails this many calls within the window opens an alert (1 to 1000); a quota or usage-limit error opens one at once |
| `SYNEDARA_ALERT_WINDOW_MINUTES` | `15` | the window those failures are counted in (1 to 1440 minutes) |
| `SYNEDARA_ALERT_RECHECK_MINUTES` | `30` | while an alert is open, the configured LLMs are verified again in the engine at most this often (5 to 1440 minutes); one that passes clears its alert. Without an open alert the watch calls no LLM |
| `SYNEDARA_CLIENT_DEFAULT_BANK` | first bank | bank written into a client's plugin config |
| `SYNEDARA_CLIENT_SURVEY_REFRESH_COMMITS` | `0` | handed to clients at enrollment as the plugin's `surveyRefreshCommits` (upstream default 20 re-runs a headless survey, at LLM cost, every 20 commits) |
| `SYNEDARA_CLIENT_AUTO_INJECT` | `none` | handed to clients at enrollment at ai=on as the plugin's `autoInject` (`reflect`, `pages`, `recall` or `none`; it replaces the deprecated `autoReflect`). `reflect` runs an LLM synthesis on a session's first prompt that outlasts the hook's 30 s; at ai=off clients always get `none` |

## Secrets (`<runtime>/secrets.env`, 0600)

`SYNEDARA_TENANT_API_KEY` (REST, admin UI to API, clients), `SYNEDARA_MCP_TOKEN` (MCP),
`SYNEDARA_ADMIN_UI_KEY` (admin UI login), and with online access `SYNEDARA_KC_ADMIN_USER`,
`SYNEDARA_KC_ADMIN_PASSWORD`, `SYNEDARA_MCP_OAUTH_USER_PASSWORD`. Never printed, and never shown again once saved.

Where each is set:
- **You type them** (the setup wizard's Access step and the terminal setup ask them; the Console's Access page changes
  them): `SYNEDARA_ADMIN_UI_KEY`, the key you sign in to the admin UI with (at least 12 characters, no spaces), and
  at online access `SYNEDARA_MCP_OAUTH_USER_PASSWORD`, the password web assistants sign in with as user
  `synedara-mcp`.
- **Internal, generated** (no person types them): `SYNEDARA_TENANT_API_KEY` and `SYNEDARA_MCP_TOKEN`, handed to
  clients when they connect; the Keycloak admin login, used only by Synedara itself. When this install replaces
  another, give the old install's tenant API key and MCP token in the wizard's Access step or on the Access page
  ("Import client keys"), so its connected machines keep working.
- On the command line, `install` generates every value not given with `--secrets-file` (the same checks: a single
  line, no edge spaces, no spaces in a key).

`SYNEDARA_ALERT_SLACK_WEBHOOK`: the Slack incoming webhook LLM alerts are sent to (optional, never generated).
Imported with `--secrets-file`, set on the Console's home page or with `alerts slack --webhook-file FILE`
(mode 0600), removed with `alerts slack --clear`. Only `https://hooks.slack.com/...` and
`https://hooks.slack-gov.com/...` addresses are accepted.
