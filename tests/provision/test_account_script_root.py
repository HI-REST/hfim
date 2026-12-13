# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The account script (server/add-user.sh) runs as root on every `hfim server
install` and `hfim server update`, and again on an account that already
exists. Everything in the account's home is the account's to change between
two runs, so root must never execute, read, write or chown anything there.

The script runs for real, as root, in a throwaway Debian container (no
network, no systemd: systemctl is a stub). The account first replaces its
Feeder Venv interpreter with a program that records the uid it runs as, and
turns its workspace directories, its .ssh and its .fim_user.json into
symlinks to root's files; it also raises its own recorded worker count. Then
the script runs again as an update. Nothing it does may run as uid 0 inside
the home, follow those links, or take the worker count from the account.

The whole server/ tree is installed, so fim-fleet-enable.sh writes the
fleet env file the worker count is kept in (a sudo stub backed by runuser,
dummy Redis secrets). Two more accounts check what an update must not lose
or misreport: an authorized_keys the account cannot read (an admin left it
root's) stops the update with the migration to do, and a .fim_user.json
that is a link to a directory of the account is replaced by the file, not
written into the directory.

Needs docker; without it the test is skipped with the reason.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
# python3 is in it, as on a Server: the old script read .fim_user.json with it.
IMAGE = "python:3.12-slim-bookworm"


def _docker_missing():
    if shutil.which("docker") is None:
        return "docker is not on PATH"
    if subprocess.run(["docker", "info"], capture_output=True).returncode != 0:
        return "the docker daemon is not running"
    if subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True).returncode != 0:
        pull = subprocess.run(["docker", "pull", "-q", IMAGE], capture_output=True)
        if pull.returncode != 0:
            return f"cannot pull {IMAGE}"
    return None


SCENARIO = r"""
set -u
H=/srv/hfim/users
mkdir -p /stub /opt/pkg /etc/hfim
printf '#!/bin/sh\nexit 0\n' > /stub/systemctl; chmod +x /stub/systemctl
# fim-fleet-enable.sh runs `sudo -u <account> ...`; no sudo in the image.
printf '#!/bin/sh\n[ "$1" = -u ] || exit 46\na="$2"; shift 2\nexec runuser -u "$a" -- "$@"\n' > /stub/sudo
chmod +x /stub/sudo
export PATH=/stub:$PATH
cp -r /repo/. /opt/pkg/
# No redis here: the ACL script would only warn. The fleet needs the
# account's Redis secret to write its env file.
rm -f /opt/pkg/deploy/systemd/fim-redis-acl.sh
echo fixture > /etc/hfim/redis.pass; chmod 600 /etc/hfim/redis.pass
for a in alice bob carol dave; do echo fixture > /etc/hfim/$a.redis; done
echo "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIK0test member@test" > /tmp/k.pub

# root's things the accounts will point at
mkdir -p /etc/victim-dir /etc/victim-ssh
echo precious > /etc/victim-file
chmod 755 /etc/victim-dir /etc/victim-ssh; chmod 644 /etc/victim-file
: > /tmp/probe-uids; chmod 666 /tmp/probe-uids

/opt/pkg/add-user.sh alice --ssh-key /tmp/k.pub --form docker >/tmp/create-alice.log 2>&1 || echo "create alice failed" >&2
/opt/pkg/add-user.sh bob --ssh-key /tmp/k.pub --form docker --workers 4 >/tmp/create-bob.log 2>&1 || echo "create bob failed" >&2
/opt/pkg/add-user.sh carol --ssh-key /tmp/k.pub --form docker >/tmp/create-carol.log 2>&1 || echo "create carol failed" >&2
/opt/pkg/add-user.sh dave --ssh-key /tmp/k.pub --form docker >/tmp/create-dave.log 2>&1 || echo "create dave failed" >&2
sed -n "s/^FIM_WORKER_COUNT=//p" /etc/hfim/bob.env > /tmp/bob-created-workers 2>/dev/null

# the account alice, with its own rights
runuser -u fim-alice -- sh -c "
  set -e
  mkdir -p $H/alice/.venv/bin
  printf 'home = /usr/bin\nversion = 3.12.3\n' > $H/alice/.venv/pyvenv.cfg
  printf '#!/bin/sh\nid -u >> /tmp/probe-uids\necho 3.12\n' > $H/alice/.venv/bin/python3
  chmod +x $H/alice/.venv/bin/python3
  rm -rf $H/alice/benchmarks; ln -s /etc/victim-dir $H/alice/benchmarks
  rm -f $H/alice/.fim_user.json; ln -s /etc/victim-file $H/alice/.fim_user.json
  rm -rf $H/alice/.ssh; ln -s /etc/victim-ssh $H/alice/.ssh
"
# the account bob raises its own worker count
runuser -u fim-bob -- sh -c "
  printf '{\"username\": \"bob\", \"max_workers\": 64, \"created\": \"2026-01-01T00:00:00Z\"}' > $H/bob/.fim_user.json
  mkdir -p $H/bob/.venv/bin
  printf 'version = 3.12.3\n' > $H/bob/.venv/pyvenv.cfg
  printf '#!/bin/sh\nid -u >> /tmp/probe-uids\necho 3.12\n' > $H/bob/.venv/bin/python3
  chmod +x $H/bob/.venv/bin/python3
"

# an admin left a line in carol's authorized_keys, and made the file root's
CK=$H/carol/.ssh/authorized_keys
echo "ssh-ed25519 AAAAEXTRA admin@host" >> $CK
chown root:root $CK; chmod 600 $CK
ck_before="$(sha256sum < $CK)"
# dave's .fim_user.json is a link to a directory of his own
runuser -u fim-dave -- sh -c "cd $H/dave && mkdir old-config && mv .fim_user.json old-config/original && ln -s old-config .fim_user.json"

/opt/pkg/add-user.sh alice --ssh-key /tmp/k.pub >/tmp/update-alice.log 2>&1; ra=$?
/opt/pkg/add-user.sh bob --ssh-key /tmp/k.pub >/tmp/update-bob.log 2>&1; rb=$?
/opt/pkg/add-user.sh carol --ssh-key /tmp/k.pub --form docker >/tmp/update-carol.log 2>&1; rc=$?
/opt/pkg/add-user.sh dave --ssh-key /tmp/k.pub --form docker >/tmp/update-dave.log 2>&1; rd=$?

own() { stat -c '%u' "$1"; }
cat <<EOF
{"update_alice_rc": $ra, "update_bob_rc": $rb,
 "probe_uids": "$(tr '\n' ' ' < /tmp/probe-uids)",
 "alice_uid": "$(id -u fim-alice)",
 "victim_dir_owner": "$(own /etc/victim-dir)",
 "victim_file_owner": "$(own /etc/victim-file)",
 "victim_file": "$(tr -d '\n"' < /etc/victim-file)",
 "victim_ssh_owner": "$(own /etc/victim-ssh)",
 "victim_ssh_mode": "$(stat -c '%a' /etc/victim-ssh)",
 "victim_ssh_entries": "$(ls -A /etc/victim-ssh | tr '\n' ' ')",
 "ssh_is_dir": "$([ -d $H/alice/.ssh ] && [ ! -L $H/alice/.ssh ] && echo yes)",
 "auth_keys_owner": "$(own $H/alice/.ssh/authorized_keys 2>/dev/null)",
 "auth_keys_mode": "$(stat -c '%a' $H/alice/.ssh/authorized_keys 2>/dev/null)",
 "auth_keys": "$(tr -d '\n"' < $H/alice/.ssh/authorized_keys 2>/dev/null)",
 "user_json_is_file": "$([ -f $H/alice/.fim_user.json ] && [ ! -L $H/alice/.fim_user.json ] && echo yes)",
 "benchmarks_is_dir": "$([ -d $H/alice/benchmarks ] && [ ! -L $H/alice/benchmarks ] && echo yes)",
 "bob_slice": "$(grep -h CPUQuota /etc/systemd/system/fim-bob.slice 2>/dev/null | tr -d '\n')",
 "bob_env_workers": "$(sed -n 's/^FIM_WORKER_COUNT=//p' /etc/hfim/bob.env 2>/dev/null)",
 "bob_created_workers": "$(cat /tmp/bob-created-workers 2>/dev/null)",
 "update_carol_rc": $rc,
 "carol_log": "$(tr -d '"' < /tmp/update-carol.log | tr -c '[:print:]' ' ')",
 "carol_keys_unchanged": "$([ "$(sha256sum < $CK)" = "$ck_before" ] && echo yes)",
 "carol_keys_owner": "$(own $CK)",
 "update_dave_rc": $rd,
 "dave_json_is_file": "$([ -f $H/dave/.fim_user.json ] && [ ! -L $H/dave/.fim_user.json ] && echo yes)",
 "dave_json_workers": "$(grep -o '"max_workers": [0-9]*' $H/dave/.fim_user.json 2>/dev/null | tr -d '"')",
 "dave_old_config": "$(ls -A $H/dave/old-config | tr '\n' ' ')"}
EOF
echo "=== update alice log" >&2; cat /tmp/update-alice.log >&2
echo "=== update bob log" >&2; cat /tmp/update-bob.log >&2
echo "=== update carol log" >&2; cat /tmp/update-carol.log >&2
echo "=== update dave log" >&2; cat /tmp/update-dave.log >&2
"""


@pytest.fixture(scope="module")
def outcome():
    reason = _docker_missing()
    if reason:
        pytest.skip(reason)
    r = subprocess.run(
        ["docker", "run", "--rm", "--cpus", "3", "--memory", "3g", "--network", "none",
         "-v", f"{REPO / 'server'}:/repo:ro", IMAGE, "bash", "-c", SCENARIO],
        capture_output=True, text=True, timeout=600)
    assert r.returncode == 0, r.stderr
    try:
        data = json.loads(r.stdout)
    except ValueError:
        raise AssertionError(f"no report:\n{r.stdout}\n{r.stderr}")
    data["log"] = r.stderr
    return data


def test_update_succeeds(outcome):
    assert outcome["update_alice_rc"] == 0, outcome["log"]
    assert outcome["update_bob_rc"] == 0, outcome["log"]


def test_feeder_venv_interpreter_never_runs_as_root(outcome):
    uids = outcome["probe_uids"].split()
    assert uids, "the Feeder Venv probe did not run at all"
    assert "0" not in uids, f"the account's python3 ran as root: {uids}"


def test_root_follows_no_link_in_the_home(outcome):
    assert outcome["victim_dir_owner"] == "0", "chown followed the benchmarks link"
    assert outcome["victim_file_owner"] == "0", "chown followed the .fim_user.json link"
    assert outcome["victim_file"] == "precious", "root wrote through the .fim_user.json link"
    assert outcome["victim_ssh_owner"] == "0", "chown followed the .ssh link"
    assert outcome["victim_ssh_mode"] == "755", "chmod followed the .ssh link"
    assert outcome["victim_ssh_entries"].strip() == "", "root wrote into the .ssh link target"


def test_the_account_files_are_made_again_as_its_own(outcome):
    assert outcome["ssh_is_dir"] == "yes"
    assert outcome["benchmarks_is_dir"] == "yes"
    assert outcome["user_json_is_file"] == "yes"
    assert outcome["auth_keys_owner"] == outcome["alice_uid"]
    assert outcome["auth_keys_mode"] == "600"
    assert outcome["auth_keys"].startswith("no-agent-forwarding,no-X11-forwarding,no-user-rc ssh-ed25519 ")


def test_worker_count_is_not_taken_from_the_account(outcome):
    """bob was made with 4 workers and wrote 64 into his .fim_user.json; an
    update without --workers keeps 4, from the fleet env file root wrote."""
    assert outcome["bob_created_workers"] == "4", outcome["log"]
    assert outcome["bob_env_workers"] == "4", outcome["log"]
    assert outcome["bob_slice"] == "CPUQuota=400%", outcome["bob_slice"]


def test_an_authorized_keys_the_account_cannot_read_is_never_replaced(outcome):
    """Its lines would be lost: the update stops, names the file and the
    migration, and leaves it as it was."""
    assert outcome["update_carol_rc"] != 0, outcome["log"]
    assert outcome["carol_keys_unchanged"] == "yes", outcome["log"]
    assert outcome["carol_keys_owner"] == "0"
    log = outcome["carol_log"]
    assert "authorized_keys" in log and "chown fim-carol" in log, log


def test_a_config_link_to_a_directory_is_replaced_by_the_file(outcome):
    assert outcome["update_dave_rc"] == 0, outcome["log"]
    assert outcome["dave_json_is_file"] == "yes", outcome["log"]
    assert outcome["dave_json_workers"] == "max_workers: 1"
    assert outcome["dave_old_config"].split() == ["original"], outcome["dave_old_config"]
