# Quick guide

From an empty server to connected AI tools. For every setting, see [settings.md](settings.md); for every option
of a command, run `ops/synedara <command> --help`.

## 1. What you need

- A Linux server with an AVX2 CPU, Docker (running) and Docker Compose v2.
- Python 3.10 or newer, `git` and cron (the `crontab` command). No Python packages are needed.
- At least 6 GB of usable RAM and 25 GB free disk; with online access 7 GB and 27 GB. A server sold as 8 GB is a safe
  choice.
- Free ports: `8750` (memory server), `8753` (connecting machines), `8754` (Synedara Console). Online access also
  uses `8751` and `8752`.

The installer checks the CPU, Docker, memory, disk and ports first and lists every problem it finds.

**Keep these ports on your own network.** By default the server and the Console use plain HTTP. Do not open them
to the internet; for web assistants use online access (section 6).

## 2. Install

```bash
git clone --recurse-submodules <this repository's URL> synedara
cd synedara
ops/synedara install
```

This starts only the Synedara Console and prints its address and a one-time setup code (valid 24 hours). Open the
address (if the server's name does not open, use its IP address), create the admin account with the code, and follow
the setup wizard:

| step | what to enter |
|---|---|
| Server address | how other machines reach this server, for example `http://192.168.1.20:8750` |
| AI and models | `off`: store and search only, no LLM needed. `on`: also fact extraction, summaries and knowledge pages; needs an LLM provider and its key, a login, or a model on your own machine |
| Banks | at least one. A bank is a separate memory, for example one per team or project: `id: mission \| purpose`, one per line |
| Agent rules | optional: what your agents should store and look up |
| Access | `local`: your network only. `online`: also web assistants (section 6). You also choose the key for the admin UI here |
| Schedules | the daily self-checks: recommended |

**Install** on the summary page does the rest. It downloads several container images and a model, so the first
run takes a while.

**Without a browser:** `ops/synedara install --interactive` asks the same questions in the terminal.

**From files**, for a repeatable install. Keep your own files outside this folder: the self-check reports any change
in it.

```bash
cat > ~/synedara-settings.env <<'END'
SYNEDARA_AI=off
SYNEDARA_ACCESS=local
SYNEDARA_LAN_URL=http://192.168.1.20:8750
END
ops/synedara install --settings ~/synedara-settings.env --bank "team=Shared knowledge of the team" --schedule
```

Check the result with `ops/synedara status`.

## 3. Connect a machine

On the server, once per machine:

```bash
ops/synedara client enroll
```

It prints a command with a one-time code, valid for 10 minutes (`--minutes` changes that), and waits. Run that command
on the machine whose AI tools should use the memory. First replace `<agent>[,<agent>...]` at its end with your tools,
for example `claude-code,codex`, or with `all` for every one found. The machine needs Python 3.10 or newer and Node.js
18 or newer. The Console's Machines page does the same.

Later, on that machine:

```bash
python3 synedara-client status
python3 synedara-client update                                # after a server upgrade
python3 synedara-client update --agents claude-code,codex     # change the connected tools: name all of them
python3 synedara-client set --map-path ~/work/project=team    # work in this folder goes to the bank "team"
```

## 4. Change the configuration

Use the Console, or the command line:

```bash
ops/synedara configure --bank "shop=Decisions about the web shop"             # add a bank
ops/synedara configure --preview --set SYNEDARA_SCHEDULE_CHECK="0 5 * * *"    # only show what would change
ops/synedara configure --set SYNEDARA_SCHEDULE_CHECK="0 5 * * *"              # change a setting
```

If you change the server's address or its port `8750`, also change `SYNEDARA_LAN_URL`, then run
`python3 synedara-client repoint --server <new address>` on every connected machine.

Only listed banks can be created or written. For full control of the banks, use a banks file (`--banks-file`). It
replaces the whole list, so name every bank in it; a bank left out keeps its data but can no longer be written.
[examples/banks.json](examples/banks.json) shows every key; it is a sample to edit, not to apply as it is.

**Turn AI on later.** The Console's AI page is the easy way. On the command line, the key goes in a file: with an
editor, create `~/synedara-llm.env` holding the line `HINDSIGHT_API_LLM_API_KEY=<your key>`, then:

```bash
chmod 600 ~/synedara-llm.env
ops/synedara configure --set SYNEDARA_AI=on --set SYNEDARA_LLM_PROVIDER=<provider> \
  --llm-setting HINDSIGHT_API_LLM_MODEL=<model> --llm-env ~/synedara-llm.env
rm ~/synedara-llm.env
```

`ops/synedara llm providers` lists the providers.

The install keeps its data in `~/synedara-runtime` (settings, secrets, backups, logs) and in Docker volumes, never in
this folder, and adds its scheduled lines to your crontab. For another place, set `SYNEDARA_RUNTIME_DIR` for every command.

## 5. Everyday use

| task | command |
|---|---|
| state of the server | `ops/synedara status` |
| full self-check | `ops/synedara check` |
| start, stop | `ops/synedara up`, `ops/synedara down` |
| backup | `ops/synedara backup` (written to `~/synedara-runtime/backups/`) |
| restore | `ops/synedara restore <backup folder>` |
| lost Console password | `ops/synedara console reset-password` |
| upgrade | see below |
| remove, keep the data | `ops/synedara uninstall --yes` |
| remove **with all data** | `ops/synedara uninstall --yes --purge --i-know` |

**Upgrade:** take a backup, update this folder, then:

```bash
git submodule update --init
ops/synedara upgrade                                      # the memory engine, with rollback if it fails
ops/synedara up                                           # the other services
ops/synedara console stop && ops/synedara console start   # the Console
```

Then run `python3 synedara-client update` on each connected machine.

Backups stay on the same server: copy them somewhere else. They hold your memories, so keep them private.

Hindsight's own admin UI, for browsing the memories, is at the server address (port `8750`). Sign in with the admin
UI key from the setup; after an install from files the generated key is `SYNEDARA_ADMIN_UI_KEY` in
`~/synedara-runtime/secrets.env`.

## 6. Online access for web assistants

This lets web AI assistants reach the memory over MCP, protected by a login. You need two public host names and a
reverse proxy or tunnel that handles HTTPS.

1. Choose `online` in the wizard or on the Console's Access page and fill in:
   - both names and their addresses, for example `mcp.example.com` with `https://mcp.example.com` and
     `auth.example.com` with `https://auth.example.com`;
   - the address of the sign-in service's admin page on your network, for example `http://192.168.1.20:8752`;
   - the bank assistants use by default;
   - the web assistant hosts allowed to register. An assistant whose host is not listed cannot register itself;
   - where your proxy runs. Port `8751` answers only on the server itself unless you choose "on another host".
2. Forward both names to port `8751`, keeping the `Host` header. The Access page shows the exact address.
3. In the assistant, add `https://mcp.example.com/mcp` as a connector and sign in as `synedara-mcp` with the password
   from the wizard. If you switched to online later, first set one on the Access page, under "Change OAuth user
   password".
4. Run `ops/synedara instructions --web` and paste the text into the assistant's own instructions.

## 7. When something is wrong

- **The install stops:** the message names the step and what to do next.
- **A machine does not connect:** check that it reaches ports `8750` and `8753` on the server. A code works once; run
  `client enroll` again for a new one.
- **A write is refused with 403:** the bank is not on the list. Add it with `configure --bank`.
- **Anything else:** `ops/synedara check`, the logs in `~/synedara-runtime/logs/`, and
  `docker logs synedara-engine`.
