# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Server Entries and the `hfim remote` / `hfim runs` commands: the
three Site examples, a vendor tunnel with no code change, and the
validation rules of `~/.hfim/servers.yaml`."""
import io

import pytest
import yaml

from fim.remote import servers
from fim.remote.journal import FileJournal

from .conftest import TOKEN, fixed_service_kw

TUNNEL = """
servers:
  lab:
    site_hint: "Connect the site VPN first."
    transport:
      kind: ssh-tunnel
      ssh: fim-labowner@192.0.2.42
      socket: /run/fim-labowner/api.sock
      options: ["-i", "~/.ssh/fim-labowner"]
    credential: {kind: peer}
"""

OPEN_PORT = """
servers:
  lab:
    api: https://hfim.example.org
    transport: {kind: direct}
    credential: {kind: keychain}
"""

VENDOR = """
servers:
  lab:
    transport:
      kind: command
      open: "vendor-tunnel --to hfim.internal:443 --listen 127.0.0.1:{local_port}"
      ready: stdout
    credential:
      kind: command
      command: "op read op://hfim/token"
      ttl: 3600
"""


def _write(member, text, default="local"):
    data = yaml.safe_load(text)
    data = {"version": 1, "default": default, **data}
    member.servers_file.parent.mkdir(parents=True, exist_ok=True)
    member.servers_file.write_text(yaml.safe_dump(data))
    return servers.load(member.servers_file)


def test_site_examples_validate_and_command_examples_run(gateway, member, repo,
                                                         monkeypatch):
    """The three Site examples validate as written. The vendor
    tunnel and password manager example runs a whole Submission against
    local stand-ins of its commands. No Site is a code path: only the
    Server Entry differs."""
    from fim.remote import access
    from fim.remote.commands import run_remote
    for text, kinds in ((TUNNEL, "ssh-tunnel + peer"), (OPEN_PORT, "direct + keychain"),
                        (VENDOR, "command + command")):
        entry = _write(member, text).get("lab")
        assert entry.problems() == [] and access.describe(entry) == kinds
    tunnel = _write(member, TUNNEL).get("lab")
    assert tunnel.site_hint == "Connect the site VPN first."
    assert access.render_command(tunnel) == (
        "exec ssh -N -o ExitOnForwardFailure=yes -o BatchMode=yes -i "
        f"{member.home}/.ssh/fim-labowner "
        "-L '{local_socket}:/run/fim-labowner/api.sock' -- fim-labowner@192.0.2.42")

    gateway.tokens = {TOKEN}
    gateway.allow_anonymous = False
    monkeypatch.setenv("HFIM_TEST_GATEWAY_PORT", str(gateway.port))
    monkeypatch.setenv("HFIM_TEST_OP_TOKEN", TOKEN)
    _write(member, VENDOR)
    out = []
    rc = run_remote("lab", str(repo.path()), [], out=out.append,
                    service_kw=fixed_service_kw(repo.root))
    assert rc == 0, out
    assert {r["authorization"] for r in gateway.requests} == {f"Bearer {TOKEN}"}
    assert list((repo.root / "results").iterdir())


def test_vendor_tunnel_site_needs_no_code_change(gateway, member, repo, monkeypatch,
                                                 capsys):
    """A new Site with a vendor tunnel tool: one `hfim remote add`, then
    `hfim run --on`, both through the hfim command."""
    import fim.cli
    monkeypatch.setenv("HFIM_TEST_GATEWAY_PORT", str(gateway.port))
    rc = fim.cli.main(["remote", "add", "lab", "--transport", "command",
                       "--set", "open=vendor-tunnel --to hfim.lab:443 --listen {local_port}",
                       "--set", "ready=stdout", "--credential", "none"])
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "hfim doctor --on lab" in out and "route      ok" in out and "core       ok" in out
    saved = yaml.safe_load(member.servers_file.read_text())
    assert saved["servers"]["lab"]["transport"] == {
        "kind": "command", "open": "vendor-tunnel --to hfim.lab:443 --listen {local_port}",
        "ready": "stdout"}
    import fim.remote.commands as commands
    real = commands.run_remote

    def fixed(name, campaign, rest, **kw):
        return real(name, campaign, rest, service_kw=fixed_service_kw(repo.root), **kw)

    monkeypatch.setattr(commands, "run_remote", fixed)
    rc = fim.cli.main(["run", str(repo.path()), "--on", "lab"])
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "submitted repo-20261012T101500-3fa2c1 to lab" in out
    assert "fetched 4 files" in out


@pytest.mark.parametrize("raw,needle", [
    ({"version": 2, "servers": {}}, "version: 2 is not 1"),
    ({"version": 1, "servers": {"lab": {"transport": {"kind": "carrier-pigeon"}}}},
     "transport.kind: unknown kind 'carrier-pigeon'"),
    ({"version": 1, "servers": {"lab": {"api": "https://x", "transport": {"kind": "direct",
                                                                          "socket": "/x"}}}},
     "transport.socket: the direct Transport does not read this setting"),
    ({"version": 1, "servers": {"lab": {"api": "https://x", "credential": {"kind": "token"}}}},
     "takes exactly one of file or env"),
    ({"version": 1, "servers": {"lab": {"api": "https://x", "credential": {"kind": "magic"}}}},
     "credential.kind: unknown kind 'magic'"),
    ({"version": 1, "default": "nolab", "servers": {}}, "default: 'nolab' is not a declared"),
    ({"version": 1, "servers": {"lab": {"api": "https://x", "user": "me"}}},
     "servers.lab.user: not a Server Entry key"),
])
def test_server_entries_validation_names_the_key(raw, needle, member):
    member.servers_file.parent.mkdir(parents=True, exist_ok=True)
    member.servers_file.write_text(yaml.safe_dump(raw))
    with pytest.raises(servers.ServersError) as e:
        servers.load(member.servers_file)
    assert needle in str(e.value)


def test_remote_commands(gateway, member, repo, monkeypatch, capsys):
    """add (with --no-check), list, use, login, notify, remove."""
    import fim.cli
    assert fim.cli.main(["remote", "list"]) == 0
    assert "no Servers" in capsys.readouterr().out
    assert fim.cli.main(["remote", "add", "lab", "--api", gateway.url, "--no-check"]) == 0
    entry = servers.load().get("lab")
    assert entry.transport.to_dict() == {"kind": "direct"}
    assert entry.credential.to_dict() == {"kind": "keychain"}     # the default for direct
    assert fim.cli.main(["remote", "add", "bad", "--api", gateway.url,
                         "--set", "socket=/x", "--no-check"]) == 1
    assert "transport.socket" in capsys.readouterr().out
    assert "bad" not in servers.load().servers
    assert fim.cli.main(["remote", "add", "tun", "--transport", "ssh-tunnel",
                         "--set", "ssh=u@h", "--set", "socket=/run/fim-u/api.sock",
                         "--set", 'options=["-i", "~/.ssh/k"]', "--no-check"]) == 0
    tun = servers.load().get("tun")
    assert tun.credential.to_dict() == {"kind": "peer"}           # the route proves the login
    assert tun.transport.settings["options"] == ["-i", "~/.ssh/k"]
    capsys.readouterr()
    assert fim.cli.main(["remote", "list"]) == 0
    listing = capsys.readouterr().out
    assert "lab" in listing and "direct + keychain" in listing and "ssh-tunnel + peer" in listing

    # use: the repository's choice, never committed
    monkeypatch.chdir(repo.root)
    assert fim.cli.main(["remote", "use", "lab"]) == 0
    assert (repo.root / ".hfim/local/server").read_text() == "lab\n"
    assert (repo.root / ".hfim/local/.gitignore").read_text() == "*\n"
    assert fim.cli.main(["remote", "use", "nope"]) == 1
    assert fim.cli.main(["remote", "use", "local"]) == 0

    # login: the token from stdin into the keychain, nowhere else
    monkeypatch.setattr("sys.stdin", io.StringIO(TOKEN + "\n"))
    assert fim.cli.main(["remote", "login", "lab"]) == 0
    assert member.keyring.get_password("hfim:lab", "access-token") == TOKEN
    assert TOKEN not in member.servers_file.read_text()
    monkeypatch.setattr("sys.stdin", io.StringIO(TOKEN + "\n"))
    assert fim.cli.main(["remote", "login", "tun"]) == 1          # peer stores no token

    # notify: one PUT /v1/notify, the bot token only from stdin
    gateway.tokens = {TOKEN}
    monkeypatch.setattr("sys.stdin", io.StringIO("bot-secret\n"))
    assert fim.cli.main(["remote", "notify", "lab", "--telegram", "--chat-id", "42",
                         "--token-stdin"]) == 0
    assert gateway.notify == {"telegram": {"chat_id": "42", "bot_token": "bot-secret"}}
    assert [r["path"] for r in gateway.requests] == ["/v1/notify"]

    assert fim.cli.main(["remote", "add", "lab2", "--api", gateway.url, "--default",
                         "--credential", "none", "--no-check"]) == 0
    assert servers.load().default == "lab2"
    assert fim.cli.main(["remote", "remove", "lab2"]) == 0
    assert servers.load().default == "local" and "lab2" not in servers.load().servers


def test_runs_commands(gateway, member, repo, monkeypatch, capsys):
    """runs list, show, cancel, fetch, clean against one detached Submission."""
    import fim.cli
    from fim.remote.commands import run_remote
    member.write_servers({"lab": {"api": gateway.url, "transport": {"kind": "direct"},
                                  "credential": {"kind": "none"}}})
    out = []
    assert run_remote("lab", str(repo.path()), [], detach=True, out=out.append,
                      service_kw=fixed_service_kw(repo.root)) == 0
    assert any("hfim runs attach repo-" in l for l in out)
    monkeypatch.chdir(repo.root)
    sid = FileJournal(repo.root).list()[0].submission_id
    capsys.readouterr()
    assert fim.cli.main(["runs"]) == 0
    assert sid in capsys.readouterr().out
    assert fim.cli.main(["runs", "--all"]) == 0
    assert sid in capsys.readouterr().out
    assert fim.cli.main(["runs", "show", sid[:15]]) == 0
    assert "golden 0123456789abcdef" in capsys.readouterr().out
    assert fim.cli.main(["runs", "clean", sid]) == 1             # nothing fetched yet
    assert fim.cli.main(["runs", "attach", "--latest"]) == 0     # attach, then Fetch
    sub = FileJournal(repo.root).load(sid)
    assert sub.state == "succeeded" and set(sub.fetched) == {c.campaign_id for c in sub.campaigns}
    capsys.readouterr()
    assert fim.cli.main(["runs", "clean", sid]) == 0
    assert "removed the Server copy" in capsys.readouterr().out
    deletes = [r for r in gateway.requests if r["method"] == "DELETE"]
    from urllib.parse import parse_qs
    assert len(deletes) == 1
    assert parse_qs(deletes[0]["query"])["manifest_hash"] == [sub.fetched[sub.campaigns[0].campaign_id]]
    assert fim.cli.main(["runs", "cancel", sid]) == 0            # terminal: its state comes back
    assert FileJournal(repo.root).load(sid).state == "succeeded"


def test_ssh_tunnel_destination_is_never_an_option():
    from fim.remote.access.transports.ssh_tunnel import SshTunnelTransport

    class Spec:
        settings = {"ssh": "-oStrictHostKeyChecking=no", "socket": "/run/fim-a/api.sock"}
    errors = SshTunnelTransport.validate(Spec, None)
    assert any("starts with '-'" in e for e in errors), errors

    Spec.settings = {"ssh": "fim-a@host", "socket": "/run/fim-a/api.sock"}
    t = SshTunnelTransport.__new__(SshTunnelTransport)
    t.spec = Spec
    argv = t.argv()
    assert argv[-2:] == ["--", "fim-a@host"]
