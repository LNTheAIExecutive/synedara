"""`synedara` command line. Synedara · Built on Hindsight."""
import argparse
import sys

from . import alerts, core, enroll, ingest, lifecycle, llm_engine, operations, schedule
from .settings import REPO, Install
from .util import Runner


def version():
    return (REPO / "VERSION").read_text().strip()


def add_setting_options(p):
    p.add_argument("--settings", metavar="FILE", help="settings file (KEY=VALUE, SYNEDARA_*)")
    p.add_argument("--set", action="append", metavar="KEY=VALUE", help="one setting (repeatable)")
    p.add_argument("--banks-file", metavar="FILE",
                   help='banks as JSON: [{"id": ..., "mission": ..., "template": ..., "webhooks": [...]}]')
    p.add_argument("--bank", action="append", metavar="ID=MISSION",
                   help="add a bank, or set a listed bank's mission (repeatable)")
    p.add_argument("--instructions", metavar="FILE",
                   help="agent instructions (text, UTF-8) delivered to coding agents with a bank table; an empty "
                        "file clears them")
    p.add_argument("--accept-bank-diff", action="store_true",
                   help="apply the banks file where it differs from the live banks, without asking")
    p.add_argument("--secrets-file", metavar="FILE", help="import existing secrets instead of generating them")
    p.add_argument("--engine-setting", action="append", metavar="KEY=VALUE",
                   help="further engine setting passed through unchanged (HINDSIGHT_API_*; no credentials)")
    p.add_argument("--engine-env", metavar="FILE",
                   help="further engine settings as a KEY=VALUE file, credentials included (mode 0600 or stricter)")
    p.add_argument("--llm-setting", action="append", metavar="KEY=VALUE",
                   help="ai=on: LLM model, failover, consolidation (HINDSIGHT_API_*LLM_*; no credentials)")
    p.add_argument("--llm-env", metavar="FILE", help="ai=on: LLM settings and credentials as a KEY=VALUE file")
    p.add_argument("--codex-login", action="append", metavar="[N=]DIR",
                   help="import a Codex login directory (its auth.json) for the primary LLM, or for failover "
                        "member N (OP_N for an operation chain, e.g. RETAIN_1) (repeatable)")


def parser():
    p = argparse.ArgumentParser(prog="synedara", description="Synedara · Built on Hindsight.")
    p.add_argument("--version", action="version", version=f"synedara {version()}")
    p.add_argument("--runtime-dir", help="runtime directory (default $SYNEDARA_RUNTIME_DIR or ~/synedara-runtime)")
    p.add_argument("--source", choices=("cli", "schedule"), default="cli", help=argparse.SUPPRESS)  # change log
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("install", help="install Synedara on this host")
    add_setting_options(s)
    s.add_argument("--schedule", dest="schedule", action="store_true", default=None,
                   help="install the daily guard and check, and the LLM watch, without asking")
    s.add_argument("--no-schedule", dest="schedule", action="store_false")
    s.add_argument("--reinstall", action="store_true", help="run the install steps on an existing install")
    s.add_argument("--interactive", action="store_true",
                   help="ask the setup in this terminal: the Synedara Console's setup wizard's steps, then install")
    s.set_defaults(func=lifecycle.cmd_install)

    s = sub.add_parser("configure", help="change settings after install")
    add_setting_options(s)
    s.add_argument("--remove-bank", action="append", metavar="ID",
                   help="remove a bank from the list (its data is kept)")
    s.add_argument("--remove-unlisted-items", action="append", metavar="BANK",
                   help="for this listed bank, reset live settings and remove live mental models, directives and "
                        "webhooks the banks file does not name (repeatable; without it nothing the file omits is "
                        "ever changed)")
    s.add_argument("--unset-engine-setting", action="append", metavar="KEY",
                   help="remove a further engine setting given before (repeatable)")
    s.add_argument("--unset-llm-setting", action="append", metavar="KEY",
                   help="remove an LLM setting given before (repeatable)")
    s.add_argument("--preview", action="store_true",
                   help="validate everything (the banks file with an engine dry-run) and show what would change; "
                        "nothing is written")
    s.add_argument("--leave-bank-diff", action="store_true",
                   help="leave existing banks' differences from the banks file as they are (check reports them); "
                        "missing banks are still created. For a change of settings only")
    s.add_argument("--if-banks-unchanged", metavar="SHA256",
                   help="apply only while the banks file is still the one with this SHA-256 (the one a preview "
                        "started from); otherwise nothing is written")
    s.set_defaults(func=lifecycle.cmd_configure)

    for name, func, text in (("up", lifecycle.cmd_up, "start the stack"),
                             ("down", lifecycle.cmd_down, "stop the stack (containers kept)"),
                             ("status", lifecycle.cmd_status, "show containers, engine and banks"),
                             ("guard", operations.cmd_guard, "daily guard: runaway refreshes, provider")):
        sub.add_parser(name, help=text).set_defaults(func=func)

    s = sub.add_parser("check", help="daily self-check: drift from pins, checkout and the banks file")
    s.add_argument("--accept-diff", metavar="FILE",
                   help="exact bank differences to accept from now on (one reported line per line)")
    s.set_defaults(func=operations.cmd_check)

    s = sub.add_parser("ingest", help="retain canonical documents from a manifest, replaced in place by id")
    s.add_argument("bank_id", metavar="BANK")
    s.add_argument("manifest", metavar="MANIFEST", help='JSON list of {"file", "document_id", "timestamp"?, '
                                                        '"tags"?, "context"?}; paths relative to it')
    s.add_argument("--verify", action="store_true", help="read each document back and compare it with the file")
    s.set_defaults(func=ingest.cmd_ingest)

    s = sub.add_parser("instructions", help="print the agent instructions (--web: for a web assistant), or set them")
    s.add_argument("--web", action="store_true", help="the text to paste into a web assistant's instructions")
    s.add_argument("--set", metavar="FILE", help="save these as the operator's instructions (UTF-8, at most 32 KiB; an "
                                                 "empty file clears them) and serve them at once; nothing else changes")
    s.set_defaults(func=lifecycle.cmd_instructions)

    s = sub.add_parser("bank", help="per-bank commands")
    bank = s.add_subparsers(dest="action", required=True)
    b = bank.add_parser("export", help="write live banks as a banks file (to capture an existing setup)")
    b.add_argument("bank_ids", nargs="+", metavar="ID")
    b.add_argument("--out", metavar="FILE", help="write here (0600) instead of stdout; keeps webhook URLs, header and "
                                                     "parameter values")
    b.add_argument("--masked", action="store_true", help="with --out: mask webhook URLs, header and parameter values "
                                                         "as on stdout (a file without credentials)")
    b.add_argument("--url", help="export from another instance (its API base URL; token from $SYNEDARA_API_TOKEN "
                                 "or this install's tenant key)")
    b = bank.add_parser("export-data", help="write one listed bank's data as a portable archive "
                                              "(hindsight-admin export-bank)")
    b.add_argument("bank_id", metavar="ID")
    b.add_argument("--out", metavar="FILE", help="archive path (default: <runtime>/backups/bank-<id>-<time>/<id>.zip)")
    b = bank.add_parser("import-data", help="restore one listed bank from an export-data archive")
    b.add_argument("bank_id", metavar="ID")
    b.add_argument("archive", metavar="ARCHIVE")
    b.add_argument("--yes", action="store_true")
    b = bank.add_parser("repair", help="repair a listed bank: missing search indexes, orphan observations (hindsight-admin repair-bank)")
    b.add_argument("bank_id", metavar="ID")
    b.add_argument("--dry-run", action="store_true", help="only report what would be repaired")
    b = bank.add_parser("adopt", help="write a live bank (as changed in the admin UI) into the banks file")
    b.add_argument("bank_id", metavar="ID")
    b = bank.add_parser("delete", help="delete a listed bank with ALL its data (a data export is taken first)")
    b.add_argument("bank_id", metavar="ID")
    b.add_argument("--yes", action="store_true")
    b.add_argument("--confirm-id", metavar="ID", help="the bank id typed again, to confirm without a terminal")
    b.add_argument("--preview", action="store_true", help="only show what would be done")
    b = bank.add_parser("remove", help="remove mental models, directives or webhooks from a listed bank: from the "
                                       "banks file and live")
    b.add_argument("bank_id", metavar="ID")
    b.add_argument("--mental-model", action="append", metavar="ID", help="mental model id (repeatable)")
    b.add_argument("--directive", action="append", metavar="NAME", help="directive name (repeatable)")
    b.add_argument("--webhook", action="append", metavar="URL", help="webhook URL (repeatable)")
    b.add_argument("--yes", action="store_true")
    b.add_argument("--preview", action="store_true", help="only show what would be removed")
    s.set_defaults(func=operations.cmd_bank)

    s = sub.add_parser("uninstall", help="remove containers and network (data kept unless --purge)")
    s.add_argument("--yes", action="store_true")
    s.add_argument("--purge", action="store_true", help="also delete the volumes and the runtime directory")
    s.add_argument("--i-know", dest="purge_confirmed", action="store_true",
                   help="with --yes --purge: confirm the purge non-interactively")
    s.set_defaults(func=lifecycle.cmd_uninstall)

    s = sub.add_parser("backup", help="back up engine and auth data")
    s.add_argument("--cold", action="store_true", help="copy the stopped data volumes (for moves between hosts)")
    s.set_defaults(func=operations.cmd_backup)

    s = sub.add_parser("restore", help="restore engine and auth data (also data produced elsewhere)")
    s.add_argument("source", help="a backup directory: engine.zip and/or engine-pg0/ and auth-data/")
    s.add_argument("--yes", action="store_true")
    s.set_defaults(func=operations.cmd_restore)

    s = sub.add_parser("release-workers", help="release tasks still claimed by other worker ids (after a restore of "
                                               "data from another host)")
    s.add_argument("--yes", action="store_true")
    s.set_defaults(func=operations.cmd_release_workers)

    s = sub.add_parser("snapshot", help="snapshot take OUT.json | compare BASELINE CANDIDATE")
    s.add_argument("action", choices=("take", "compare"))
    s.add_argument("paths", nargs="+")
    s.add_argument("--url", help="take from another instance (its API base URL; the tenant key of this install)")
    s.set_defaults(func=operations.cmd_snapshot)

    s = sub.add_parser("upgrade", help="move the engine to the pinned (or override) image safely")
    s.add_argument("--accept-diff", metavar="FILE", help="exact per-bank setting differences to accept")
    s.set_defaults(func=operations.cmd_upgrade)

    s = sub.add_parser("alerts", help="LLM failover alerts: watch the engine's log (from the schedule), show the open "
                                      "alerts, send a Slack test message, set or remove the Slack webhook")
    s.add_argument("action", choices=("watch", "show", "test", "slack"))
    s.add_argument("--webhook-file", metavar="FILE",
                   help="slack: a file (mode 0600) holding the Slack incoming-webhook URL")
    s.add_argument("--clear", action="store_true", help="slack: remove the Slack webhook")
    s.set_defaults(func=alerts.cmd_alerts)

    s = sub.add_parser("schedule", help="install or remove the daily guard and check, and the LLM watch")
    s.add_argument("action", choices=("install", "remove"))
    s.set_defaults(func=schedule.cmd_schedule)

    s = sub.add_parser("client", help="client rollout: enroll one machine, or show the plugin version")
    s.add_argument("action", choices=("enroll", "version"))
    s.add_argument("--bank", help="bank written into the client's plugin config")
    s.add_argument("--minutes", type=int, default=10, help="how long the enrollment stays open (1 to 1440)")
    s.add_argument("--code-file", metavar="FILE", help=argparse.SUPPRESS)  # the Synedara Console's own code
    s.add_argument("--routing-file", metavar="FILE",
                   help="routing for the machine, sent with the credentials: JSON {mapPathToBank, retainTags, "
                        "optInPaths, optInOnly}; the client applies it without routing options")
    s.set_defaults(func=enroll.cmd_client)

    s = sub.add_parser("console", help="the Synedara Console: run, start, stop, status, ensure (start when not "
                                       "running), enable or disable the start at boot, reset-password")
    s.add_argument("action", choices=("run", "start", "stop", "status", "ensure", "enable", "disable",
                                      "reset-password"))
    s.set_defaults(func=cmd_console)

    s = sub.add_parser("llm", help="the engine's own LLM provider list, or a connection test, in a throwaway "
                                   "container of the engine image (before the engine runs)")
    s.add_argument("action", choices=("providers", "test", "verify"))
    s.add_argument("--provider", help="test: the provider name")
    s.add_argument("--llm-env", metavar="FILE", help="test: LLM settings and credentials (mode 0600)")
    s.set_defaults(func=llm_engine.cmd_llm)

    s = sub.add_parser("run-json", help="run one operation from code: a JSON request on stdin, JSON-line events "
                                        "on stdout, the result last")
    s.set_defaults(func=core.cmd_run_json)
    return p


def cmd_console(install, runner, args):
    from synedara_console.service import cmd_console as console
    return console(install, runner, args)


def main(argv=None, runner=None):
    p = parser()
    args = p.parse_args(argv)
    install = Install(args.runtime_dir)
    outcome = core.execute(p, install, runner or Runner(), args, source=args.source)
    if outcome.error is not None:
        print(f"ERROR: {outcome.error}", file=sys.stderr)
    return outcome.code


if __name__ == "__main__":
    sys.exit(main())
