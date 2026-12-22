"""The Rules page (guide Phase 7.7): the operator's agent instructions in an editor, with what coding agents and
web assistants receive beside it. Save runs `instructions --set` (the CLI's checks; the gateway serves the new
text at once); nothing on client machines is edited, they fetch it at their next update or set.
"""
import secrets
from html import escape

from synedara_cli import instructions
from synedara_cli.util import SynedaraError, write_text_atomic
from . import auth, jobs, pages


def saved_text(install):
    return install.instructions_file.read_text().strip() if install.instructions_file.exists() else ""


def page(user, csrf, install, text=None, error=None):
    """The editor with both previews; `text` is an edit to preview (None: the saved rules)."""
    settings = install.settings()
    shown = saved_text(install) if text is None else text
    previews = ""
    for name, title, web in (("preview-coding", "What coding agents receive", False),
                             ("preview-web", "What a web assistant gets (with the default bank)", True)):
        tail = instructions.compose(install, settings, web=web, operator_text="")
        full = instructions.compose(install, settings, web=web, operator_text=shown)
        previews += (f'<section aria-labelledby="{name}-title"><h2 id="{name}-title">{escape(title)}</h2>'
                     f'<pre id="{name}" data-tail="{escape(tail)}">{escape(full)}</pre></section>')
    saved_web = instructions.compose(install, settings, web=True)
    copy = ("<section aria-labelledby=\"copy-title\"><h2 id=\"copy-title\">For a web assistant</h2>"
            + pages.textarea("copy-web", "The saved text, as a web assistant gets it (unsaved edits are not in it)",
                             saved_web, rows=8, readonly=True)
            + '<p><button type="button" class="secondary" data-copy="copy-web" aria-describedby="copy-where">Copy the web-assistant '
              'text</button> <span id="copy-status" role="status"></span></p>'
              "<p id=\"copy-where\">Paste it into the web assistant's own instructions (its custom instructions or "
              "the project's instructions field); Synedara cannot set them there. Without the button, select the "
              "text above and copy it.</p></section>")
    form = (f'<form method="post" action="/rules" novalidate>{pages.hidden(csrf)}'
            + pages.textarea("rules", "Your rules for agents (Markdown)", shown, error=error, rows=16,
                             hint=f"UTF-8 text, at most {instructions.MAX_BYTES // 1024} KiB; empty clears them. The "
                                  "bank table is added by Synedara.")
            + '<div class="actions"><button type="submit" name="action" value="save">Save</button> '
              '<button type="submit" name="action" value="preview" class="secondary">Preview</button></div></form>')
    notice = ("<p>Machines receive a change at their next <code>synedara-client update</code> or <code>set</code>; "
              "nothing on them is edited from here. The text served to them changes as soon as it is saved.</p>")
    body = notice + f'<div class="rules">{form}<div class="previews">{previews}{copy}</div></div>'
    errors = {"rules": error} if error else None
    return pages.layout("Rules", body, user=user, csrf=csrf, errors=errors, current="/rules")


def check(text):
    """The CLI's checks for the operator's text (instructions.check_text); returns an error or None."""
    try:
        instructions.check_text(text.encode("utf-8"), "rules")
    except SynedaraError as e:
        return str(e)
    return None


def save(install, user, text):
    """The text into a 0600 file under console/, then `instructions --set` with it as the job's cleanup."""
    source = auth.folder(install) / f"rules-{secrets.token_hex(16)}.md"
    write_text_atomic(source, text, 0o600)
    return jobs.start(install, {"command": ["instructions"], "options": {"set": str(source)}}, user=user,
                      cleanup=[source])
