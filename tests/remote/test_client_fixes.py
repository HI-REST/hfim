# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Client behaviour checked offline: the attach after the end, the route
closed on SIGTERM, and the fix line of a Core Identity refusal."""
import os
import signal
import subprocess
import sys
import textwrap
import time
from types import SimpleNamespace

from fim.remote.api import Event
from fim.remote.follow import Follower
from fim.remote.submit import core_identity_fix


class _Conn:
    def __init__(self, events):
        self._events = events

    def api(self):
        return SimpleNamespace(events=lambda sid, cursor, **_kw: iter(self._events))

    def close(self):
        pass


class _Journal:
    def save(self, sub):
        pass


def test_an_attach_after_the_end_ends(tmp_path):
    """The Server answers an attach whose cursor is at the end with that
    end again; the Follower ends instead of taking it for a seen event and
    waiting."""
    camp = SimpleNamespace(campaign_id="c1", state="running", exit_code=None)
    sub = SimpleNamespace(submission_id="s1", cursor=42, state="running", campaigns=[camp],
                          server="lab")
    end = Event(42, "end", {"state": "succeeded",
                            "campaigns": {"c1": {"state": "succeeded", "exit_code": 0}}})
    outcome = Follower(_Conn([end]), _Journal(), out=lambda line: None,
                       sleep=lambda s: None, budget=0.0).attach(sub)
    assert outcome.ending == "ended"
    assert sub.state == "succeeded" and camp.state == "succeeded"


def test_a_seen_event_other_than_the_end_is_still_skipped():
    printed = []
    camp = SimpleNamespace(campaign_id="c1", state="running", exit_code=None)
    sub = SimpleNamespace(submission_id="s1", cursor=10, state="running", campaigns=[camp],
                          server="lab")
    events = [Event(9, "log", {"line": "old"}), Event(11, "log", {"line": "new"}),
              Event(12, "end", {"state": "succeeded", "campaigns": {}})]
    Follower(_Conn(events), _Journal(), out=printed.append, sleep=lambda s: None).attach(sub)
    text = "\n".join(printed)
    assert "new" in text and "old" not in text


SCRIPT = textwrap.dedent(r'''
    import subprocess, sys, time
    from fim.remote import access
    from fim.remote.access.transport import Route
    from fim.remote.access.transports.direct import DirectTransport

    class Tunnel(DirectTransport):
        """A test Transport whose route owns a child process, as ssh -L does."""
        KIND = "sigterm-test"
        def open(self, name, api, hint):
            route = super().open(name, api, hint)
            route._child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])
            print(route._child.pid, flush=True)
            return route
        def close(self, route):
            route._child.terminate()
            route._child.wait()

    access.register_transport(Tunnel)
    from pathlib import Path
    from fim.remote import servers
    path = Path("servers.yaml")
    path.write_text("version: 1\nservers:\n  t:\n    api: http://127.0.0.1:9\n"
                    "    transport: {kind: sigterm-test}\n    credential: {kind: none}\n")
    entry = servers.load(path).get("t")
    access.open_route(entry)
    print("open", flush=True)
    time.sleep(300)
''')


def test_sigterm_closes_the_route(tmp_path):
    """SIGTERM leaves no route's ssh -N -L running: the access layer
    closes every open route, then the process ends by SIGTERM."""
    script = tmp_path / "client.py"
    script.write_text(SCRIPT)
    p = subprocess.Popen([sys.executable, str(script)], stdout=subprocess.PIPE, text=True,
                         cwd=str(tmp_path), env=dict(os.environ, PYTHONPATH=os.getcwd()))
    child = int(p.stdout.readline())
    assert p.stdout.readline().strip() == "open"
    p.send_signal(signal.SIGTERM)
    assert p.wait(timeout=20) == -signal.SIGTERM
    for _ in range(100):
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        raise AssertionError(f"the route's child {child} still runs after SIGTERM")


def test_core_identity_fix_names_the_right_way():
    """A 1.11.12 client facing a 1.11.12 source build is not told to `hfim
    update v1.11.12`."""
    src = core_identity_fix("1.11.12+src.49aebabdcb5fc5e2", "1.11.12")
    assert "hfim update v1.11.12" not in src and "same hfim source" in src
    rel = core_identity_fix("1.12.0", "1.11.12")
    assert "hfim update v1.12.0" in rel
    mine = core_identity_fix("1.11.12", "1.11.12+src.abc")
    assert "install release 1.11.12" in mine and "hfim update" not in mine
