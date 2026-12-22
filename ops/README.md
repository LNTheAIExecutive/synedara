# ops

The `synedara` CLI (`ops/synedara`, package `ops/synedara_cli/`, Python 3.10+, standard library only)
and operations tooling. Synedara · Built on Hindsight.

| command | what |
|---|---|
| `install` | preflight → settings and banks → secrets (generated or imported, 0600) → pull → start → embeddings init → banks → verify (health, store and recall per bank, LLM call at ai=on) → optional daily schedule → remaining manual steps. Non-interactive with `--settings`, `--set`, `--bank`, `--banks-file`, `--secrets-file`, `--engine-setting`, `--llm-setting`, `--schedule/--no-schedule` |
| `configure` | change any setting or bank after install; recreates only what changed; `--remove-bank` keeps the data |
| `up`, `down`, `status` | start, stop (containers kept), show containers, engine version and banks |
| `check` | daily self-check: local edits, submodule, containers vs rendered compose, image pins, release match, embedding weights; reports (without failing) behind-upstream, newer releases, failed/pending operations |
| `guard` | daily guard: knowledge pages that refresh after consolidation or more often than daily go nightly; at ai=on a provider check and a test call |
| `backup [--cold]`, `restore DIR` | logical engine backup (`hindsight-admin`) and Keycloak data; `--cold` copies the stopped volumes; restore takes a backup first and accepts data produced elsewhere |
| `snapshot take\|compare` | wrapper over `ops/snapshot.py` |
| `upgrade [--accept-diff FILE]` | guide §10.2: pull, snapshot, cold backup, start the new engine, compare, roll back on failure |
| `schedule install\|remove` | the daily guard and check, and the LLM watch every 5 minutes, in the operator's crontab |
| `alerts watch\|show\|test\|slack` | LLM failover alerts (guide Phase 8): the watch reads the engine's log from the schedule and opens and clears alerts per LLM; `show` lists them; `test` sends a Slack test message; `slack --webhook-file FILE \| --clear` sets or removes the Slack webhook |
| `client enroll\|version` | hand credentials to one client machine with a one-time code; the plugin version clients must run |

Tests: `ops/tests/` (`python3 -m unittest discover -s ops/tests -t .`, run by the pre-push hook).
`test_live.py` is the live test install on the build host (`SYNEDARA_TEST_LIVE=1`).
