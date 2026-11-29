# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Job signing between a student's gateway and that student's workers.

Every student's gateway and workers share one Redis, and the Redis password
is readable by every student (it has to be: all of them run a fleet). So a
job on campaign_jobs:<u> proves nothing about who put it there, and the
worker runs whatever config_path and env a job names, as fim-<u>. A student
who can XADD to another student's stream could therefore run code in that
student's account.

The gateway and the workers of one student run as the same Unix user, so a
key file readable only by that user separates them from everyone else: the
gateway signs each job with it and the worker refuses a job whose signature
does not verify. Another student can still reach the stream but can no
longer make it run anything.
"""
import hashlib
import hmac
import json
import os
import secrets
from typing import Optional

KEY_ENV = "FIM_JOB_KEY_FILE"


def key_path() -> str:
    """The per-user signing key. Lives beside the gateway's per-campaign
    state unless FIM_JOB_KEY_FILE names another place."""
    explicit = os.environ.get(KEY_ENV, "").strip()
    if explicit:
        return explicit
    # Imported here: agent imports this module, and the default work root
    # is defined there.
    from hfim_server.worker.agent import default_work_root  # noqa: PLC0415
    return os.path.join(default_work_root(), "job.key")


def load_or_create_key(path: Optional[str] = None) -> bytes:
    """Read the key, creating it (0600, this user only) on first use."""
    path = path or key_path()
    try:
        with open(path, "rb") as fh:
            key = fh.read().strip()
        if key:
            return key
    except FileNotFoundError:
        pass
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    key = secrets.token_hex(32).encode()
    # O_EXCL: if a worker and the gateway race on first use, one wins and
    # the other reads what it wrote.
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        with open(path, "rb") as fh:
            return fh.read().strip()
    with os.fdopen(fd, "wb") as fh:
        fh.write(key)
    return key


def _payload(job: dict) -> bytes:
    body = {k: v for k, v in job.items() if k != "sig"}
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode()


def sign(job: dict, key: Optional[bytes] = None) -> dict:
    """Return the job with a "sig" field over every other field."""
    key = key or load_or_create_key()
    out = dict(job)
    out["sig"] = hmac.new(key, _payload(job), hashlib.sha256).hexdigest()
    return out


def verify(job: dict, key: Optional[bytes] = None) -> bool:
    sig = job.get("sig")
    if not isinstance(sig, str):
        return False
    key = key or load_or_create_key()
    want = hmac.new(key, _payload(job), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, want)
