"""The Console's one admin account, its one-time setup code, and login throttling (guide Phase 7.0).

State in <runtime>/console/ (0600 files, 0700 folder):
  admin.json       user name and a PBKDF2-HMAC-SHA256 hash of the password (never the password)
  setup.json       the setup code's hash, its expiry and its wrong attempts (never the code)
  sessions-epoch   a number `reset-password` raises; sessions of an older epoch are ended
"""
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from pathlib import Path

from synedara_cli.enroll import new_code
from synedara_cli.util import SynedaraError, write_text_atomic

ITERATIONS = 600_000
MIN_PASSWORD = 12
SETUP_CODE_HOURS = 24
# A code has about 98 bits, so guessing is not the risk; the limits keep one address from closing it for
# everyone: 5 wrong codes per address (then it waits, as for passwords), 50 in all.
MAX_BAD_CODES = 50
MAX_BAD_LOGINS = 5
LOCKOUT_SECONDS = 15 * 60


def now():
    return time.time()


def folder(install):
    if not install.runtime.exists():  # a Console command before the install made it: private, as install makes it
        install.runtime.mkdir(parents=True, mode=0o700, exist_ok=True)
        os.chmod(install.runtime, 0o700)
    path = install.runtime / "console"
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def _hash(password, salt, iterations=ITERATIONS):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations).hex()


def _read(path):
    try:
        return json.loads(Path(path).read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        raise SynedaraError(f"cannot read {path}: {e}")


class Accounts:
    """The admin account and the setup code of one install."""

    _lock = threading.Lock()

    def __init__(self, install):
        self.install = install

    @property
    def admin_file(self):
        return self.install.runtime / "console" / "admin.json"

    @property
    def setup_file(self):
        return self.install.runtime / "console" / "setup.json"

    @property
    def epoch_file(self):
        return self.install.runtime / "console" / "sessions-epoch"

    def exists(self):
        return self.admin_file.exists()

    def user(self):
        account = _read(self.admin_file)
        return account["user"] if account else None

    def set_password(self, user, password):
        problems = password_problems(user, password, password)
        if problems:
            raise SynedaraError("; ".join(problems.values()))
        salt = secrets.token_bytes(16)
        write_text_atomic(folder(self.install) / "admin.json", json.dumps(
            {"user": user, "salt": salt.hex(), "iterations": ITERATIONS, "hash": _hash(password, salt)}) + "\n", 0o600)

    def reset_pending(self):
        """`reset-password` disabled the password; only the setup code sets a new one."""
        account = _read(self.admin_file)
        return bool(account) and not account.get("hash")

    def disable_password(self):
        account = _read(self.admin_file)
        if account:
            write_text_atomic(self.admin_file, json.dumps({"user": account["user"]}) + "\n", 0o600)

    def check(self, user, password):
        account = _read(self.admin_file)
        if not account or not account.get("hash"):
            return False
        wanted = _hash(password, bytes.fromhex(account["salt"]), account.get("iterations", ITERATIONS))
        return hmac.compare_digest(user.encode(), account["user"].encode()) & hmac.compare_digest(
            wanted.encode(), account["hash"].encode())

    # --- the setup code: creates the account, or sets a new password after a reset ---------
    def new_setup_code(self):
        code = new_code()
        salt = secrets.token_bytes(16)
        write_text_atomic(folder(self.install) / "setup.json", json.dumps(
            {"salt": salt.hex(), "hash": _hash(code, salt, 1), "expires": now() + SETUP_CODE_HOURS * 3600,
             "bad": 0}) + "\n", 0o600)
        return code

    def setup_open(self):
        record = _read(self.setup_file)
        return bool(record) and record["expires"] > now() and record["bad"] < MAX_BAD_CODES

    def use_setup_code(self, code):
        """True once for the right code; every wrong one counts, and the code ends after MAX_BAD_CODES."""
        with self._lock:
            record = _read(self.setup_file)
            if not record or record["expires"] <= now() or record["bad"] >= MAX_BAD_CODES:
                return False
            if hmac.compare_digest(_hash(code.strip().upper(), bytes.fromhex(record["salt"]), 1).encode(),
                                   record["hash"].encode()):
                self.setup_file.unlink()
                return True
            record["bad"] += 1
            write_text_atomic(self.setup_file, json.dumps(record) + "\n", 0o600)
            return False

    # --- sessions of every running Console end on a reset ------------------------------
    def epoch(self):
        try:
            return int(self.epoch_file.read_text().strip() or 0)
        except FileNotFoundError:
            return 0
        except (OSError, ValueError) as e:
            raise SynedaraError(f"cannot read {self.epoch_file}: {e}")

    def end_sessions(self):
        write_text_atomic(folder(self.install) / "sessions-epoch", f"{self.epoch() + 1}\n", 0o600)


def password_problems(user, password, password2):
    """Field errors of the account form, by field name."""
    problems = {}
    if not user or len(user) > 64 or not user.replace("-", "").replace("_", "").replace(".", "").isalnum():
        problems["user"] = "User name: letters, digits, '.', '_' or '-', up to 64."
    if len(password) < MIN_PASSWORD:
        problems["password"] = f"The password needs at least {MIN_PASSWORD} characters."
    elif password != password2:
        problems["password2"] = "The two passwords differ."
    return problems


class Throttle:
    """Wrong attempts per address: after `limit` within LOCKOUT_SECONDS, the address waits that long. An
    attempt counts as wrong from the moment it starts (begin), so parallel requests cannot pass the limit;
    a right one clears the address (succeeded)."""

    def __init__(self, limit=MAX_BAD_LOGINS):
        self.limit = limit
        self.lock = threading.Lock()
        self.failures = {}

    def begin(self, address):
        """False when the address must wait; otherwise the attempt is counted until it succeeds."""
        with self.lock:
            cutoff = now() - LOCKOUT_SECONDS
            for key in [k for k, times in self.failures.items() if times[-1] <= cutoff]:
                del self.failures[key]  # forget addresses that are quiet again
            recent = [t for t in self.failures.get(address, []) if t > cutoff]
            if len(recent) >= self.limit:
                self.failures[address] = recent
                return False
            self.failures[address] = recent + [now()]
            return True

    def succeeded(self, address):
        with self.lock:
            self.failures.pop(address, None)
