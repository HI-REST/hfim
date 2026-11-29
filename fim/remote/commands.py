# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The client commands of a Server: `hfim run --on`, `hfim build --on`,
`hfim golden --on`, `hfim golden list --on`, `hfim doctor --on`,
`hfim remote ...` and `hfim runs ...`.

Each command reads its Server Entry, opens one Connection and closes it on
every exit path. Exit codes: 0 when every Server Campaign
succeeded, the code of the first failed one otherwise, 1 for a refusal
before or during the submission, 75 when the route stayed lost, 130 after
Ctrl-C.
"""
import argparse
import sys
from pathlib import Path
from typing import Callable, List, Optional

import httpx
import yaml

from . import access, location, servers
from .access import CredentialError, RouteError
from .api import API_VERSION, ApiError, Unauthorized
from .fetch import Fetcher, FetchReport
from .follow import EXIT_INTERRUPTED, Follower
from .journal import FileJournal, JournalError
from .preflight import PreflightError, core_identity, sdk_requirement
from .submit import Connection, HandshakeRefused, SubmissionService

Out = Callable[[str], None]


def _out(text: str) -> None:
    print(text, flush=True)


def repo_root(campaign: Optional[Path] = None) -> Path:
    from fim.core.artifacts.adapters.config import repository_root
    anchor = Path(campaign) if campaign else Path.cwd() / "hfim.yaml"
    return repository_root(anchor)


def load_entry(name: str):
    return servers.load(servers.servers_path()).get(name)


def _fail(out: Out, e: Exception) -> int:
    out(f"hfim: {e}")
    return 1


# -- hfim run --on ----------------------------------------------------------

def run_remote(name: str, campaign: str, rest: List[str], *, no_build: bool = False,
               no_golden: bool = False, allow_stale: bool = False, detach: bool = False,
               no_fetch: bool = False, explain: bool = False, out: Out = _out,
               service_kw: Optional[dict] = None, follower_kw: Optional[dict] = None,
               command: str = "run") -> int:
    for flag in ("--inject-index", "--campaign-id"):
        if flag in rest:
            out(f"hfim: {flag} does not apply on a Server: the Server names and runs every "
                f"injection of a Submission")
            return 2
    try:
        entry = load_entry(name)
    except servers.ServersError as e:
        return _fail(out, e)
    root = repo_root(Path(campaign))
    journal = FileJournal(root)
    svc = SubmissionService(entry, journal, root, out=out, **(service_kw or {}))
    try:
        prepared = svc.prepare(Path(campaign), rest=rest, command=command,
                               options={"no_build": no_build, "no_golden": no_golden,
                                        "allow_stale": allow_stale}, save=not explain)
    except PreflightError as e:
        out("hfim: refused before any file was sent:")
        for p in e.problems:
            out(f"  {p}")
        return 1
    sub, pf = prepared.submission, prepared.preflight
    if explain:
        out(f"snapshot: {len(pf.snapshot.manifest.entries)} files, {pf.snapshot.manifest.size} "
            f"bytes, {pf.snapshot.identity.manifest_hash}")
        for c in sub.campaigns:
            out(f"campaign {c.campaign_id}: {c.config_path} -> {c.output_dir}/{c.campaign_id}/")
        out(f"route: {access.describe(entry)}; nothing was sent")
        return 0
    conn = Connection(entry)
    try:
        api = conn.api()
        svc.handshake(api, prepared)
        svc.send_snapshot(api, prepared)
        svc.submit(conn, prepared)
        out(f"submitted {sub.submission_id} to {entry.name}: "
            + ", ".join(c.campaign_id for c in sub.campaigns))
        if detach:
            _print_follow_up(out, sub.submission_id)
            return 0
        return _attach_and_fetch(conn, journal, sub, root, out, no_fetch, follower_kw)
    except KeyboardInterrupt:
        out(f"\nstopped before {entry.name} confirmed {sub.submission_id}; "
            f"hfim runs attach {sub.submission_id} sends it again, or follows it if it arrived"
            if sub.state == "prepared" else f"\ndetached from {sub.submission_id}")
        return EXIT_INTERRUPTED
    except HandshakeRefused as e:
        out(f"hfim: {entry.name} refused before any file was sent ({e.check}): {e}")
        return 1
    except Unauthorized as e:
        out(f"hfim: {entry.name} did not accept the Credential, also after asking it again: "
            f"{e.message}\n  fix: hfim remote login {entry.name}")
        return 1
    except (RouteError, CredentialError, ApiError) as e:
        return _fail(out, e)
    except httpx.HTTPError as e:
        out(f"hfim: the route to {entry.name} dropped ({e.__class__.__name__}: {e}). "
            f"Run the command again: only the files the Server lacks are sent.")
        return 1
    finally:
        conn.close()


def _print_follow_up(out: Out, sid: str) -> None:
    out(f"  hfim runs attach {sid}    # follow it\n"
        f"  hfim runs cancel {sid}    # stop it\n"
        f"  hfim runs fetch {sid}     # copy its results here")


def _attach_and_fetch(conn: Connection, journal, sub, root: Path, out: Out, no_fetch: bool,
                      follower_kw: Optional[dict] = None) -> int:
    outcome = Follower(conn, journal, out=out, **(follower_kw or {})).attach(sub)
    if outcome.ending != "ended":
        return outcome.exit_code
    rc = outcome.exit_code
    if sub.command != "run":
        _print_kept(conn, sub, out)
        return rc
    if no_fetch:
        out(f"  hfim runs fetch {sub.submission_id}     # copy its results here")
        return rc
    report = Fetcher(root, journal, out=out).fetch(conn.api(), sub)
    return rc if rc != 0 or report.ok else 1


def _print_kept(conn: Connection, sub, out: Out) -> None:
    """A `build` or `golden` Submission has no campaign directory to fetch:
    its Build and Golden stay on the Server. Print
    their Record Keys instead."""
    try:
        data = conn.api().submission(sub.submission_id)
    except (ApiError, httpx.HTTPError) as e:
        out(f"{sub.submission_id}: ended; its keys could not be read ({e})")
        return
    for c in data.get("campaigns") or []:
        keys = c.get("keys") or {}
        what = [f"build {keys.get('build') or '-'}"]
        if sub.command == "golden":
            what.append(f"golden {c.get('golden_key') or keys.get('golden') or '-'}")
        out(f"  {c.get('campaign_id')}  {c.get('state')}  " + ", ".join(what))
    kept = "Build" if sub.command == "build" else "Build and the Golden"
    out(f"The {kept} stay on {sub.server}; nothing is copied here. "
        f"`hfim golden list --on {sub.server}` lists the Goldens there.")


# -- hfim build --on, hfim golden --on, hfim golden list --on --------------

def read_yaml(path: str):
    """A campaign file or hfim.yaml, through the configuration package."""
    from fim.core.configuration.sources import read_yaml as _read
    return _read(path)


def _campaigns_of(root: Path, bench: str) -> List[Path]:
    """The campaign files of this repository whose benchmark is `bench`: in
    any folder under campaigns/, the benchmark stated or included. A file that does not resolve on its own (a piece others include,
    a batch) is not one."""
    import warnings
    from fim.campaigns.campaign_view import campaign_spec
    from fim.utils.config import ConfigError, load_config
    found = []
    for f in sorted((root / "campaigns").rglob("*.y*ml")):
        if f.name.startswith("."):
            continue
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                spec = campaign_spec(load_config(str(f)))
        except (ConfigError, OSError, yaml.YAMLError):
            continue
        if spec.benchmark == bench:
            found.append(f)
    return found


def build_or_golden_remote(name: str, command: str, target: str, rest: List[str], *,
                           no_build: bool = False, detach: bool = False, out: Out = _out,
                           service_kw: Optional[dict] = None,
                           follower_kw: Optional[dict] = None) -> int:
    """`hfim build --on NAME <benchmark dir>` and `hfim golden --on NAME
    <benchmark>`: a Submission with the command `build` or `golden`. It
    sends the Snapshot of one campaign of that
    benchmark, which names the Program and the Execution Setup; the Server
    builds (and for `golden` measures the Golden and takes the Checkpoint)
    with the Staleness service, runs no injection, and keeps what it made."""
    config = None
    rest = list(rest)
    while "--no-build" in rest:
        rest.remove("--no-build")
        no_build = True
    if "--config" in rest:
        i = rest.index("--config")
        if i + 1 >= len(rest):
            out("hfim: --config needs a campaign file")
            return 2
        config = rest[i + 1]
        del rest[i:i + 2]
    if rest:
        out(f"hfim: {' '.join(rest)}: not taken by `hfim {command} --on`; it reads the "
            f"campaign file (--config campaigns/<name>.yaml) and nothing else")
        return 2
    bench = Path(target).name if command == "build" else target
    root = repo_root(Path(config) if config else None)
    if config is None:
        found = _campaigns_of(root, bench)
        if len(found) != 1:
            names = ", ".join(str(f.relative_to(root)) for f in found) or "none"
            out(f"hfim: `hfim {command} --on` needs the campaign file that names the "
                f"Program and its Execution Setup; campaigns of {bench} in "
                f"{root / 'campaigns'}: {names}")
            out(f"  hfim {command} --on {name} {target} --config campaigns/<name>.yaml")
            return 2
        config = str(found[0])
    return run_remote(name, config, [], no_build=no_build, detach=detach, out=out,
                      service_kw=service_kw, follower_kw=follower_kw, command=command)


def golden_list_remote(name: str, out: Out = _out, root: Optional[Path] = None) -> int:
    """`hfim golden list --on NAME`: the Goldens of this repository's
    Workspace on that Server, each with its size and the campaigns of this
    Member's Submissions that used it. Reads only."""
    from .submit import client_id, workspace_name
    try:
        entry = load_entry(name)
    except servers.ServersError as e:
        return _fail(out, e)
    root = root or repo_root()
    ws = workspace_name(root, client_id())
    conn = Connection(entry)
    try:
        data = conn.api().goldens(ws)
    except (RouteError, CredentialError, ApiError) as e:
        return _fail(out, e)
    except httpx.HTTPError as e:
        out(f"hfim: the route to {entry.name} dropped ({e.__class__.__name__}: {e})")
        return 1
    finally:
        conn.close()
    goldens = data.get("goldens") or []
    if not goldens:
        out(f"no Goldens of {root.name} on {name} (Workspace {ws})")
        return 0
    current, total = None, 0
    for g in sorted(goldens, key=lambda g: (g.get("benchmark") or "", g.get("key") or "")):
        if g.get("benchmark") != current:
            current = g.get("benchmark")
            out(f"{current}:")
        uses = g.get("campaigns") or []
        used = ", ".join(u.get("campaign_id", "?") for u in uses) or "none"
        last = max((u.get("at") or "" for u in uses), default="") or "never"
        size = int(g.get("bytes") or 0)
        total += size
        out(f"  {g.get('key'):<16}  {_human(size):>9}  campaigns: {used}  last use: {last}")
    out(f"total {_human(total)} in {len(goldens)} Golden(s) on {name} (Workspace {ws})")
    return 0


def _human(n: int) -> str:
    from fim.core.artifacts.retention import human
    return human(n)


# -- hfim doctor --on -------------------------------------------------------

def doctor_on(name: str, out: Out = _out) -> int:
    """Each check of the route to a Server, with its fix."""
    try:
        entry = load_entry(name)
    except servers.ServersError as e:
        out(f"  entry      FAIL  {e}")
        return 1
    out(f"  entry      ok    {name}: {access.describe(entry)}")
    conn = Connection(entry)
    try:
        try:
            conn.api()
        except RouteError as e:
            out(f"  route      FAIL  {e.message}" + (f"\n             hint: {e.hint}" if e.hint else ""))
            return 1
        except CredentialError as e:
            out("  route      ok")
            out(f"  credential FAIL  {e}")
            return 1
        out("  route      ok")
        out("  credential ok")
        try:
            info = conn.api().info()
        except ApiError as e:
            out(f"  /v1/info   FAIL  {e}")
            return 1
        except Exception as e:  # a route that opened but does not answer
            out(f"  /v1/info   FAIL  no answer: {e}")
            return 1
        bad = 0
        local = core_identity()
        server_core = info.get("core_identity")
        if str(info.get("api_version", "")).split(".")[0] != API_VERSION.split(".")[0]:
            out(f"  api        FAIL  the Server speaks {info.get('api_version')}, hfim {API_VERSION}")
            bad += 1
        else:
            out(f"  api        ok    {info.get('api_version')}")
        if server_core != local:
            out(f"  core       FAIL  Server {server_core}, here {local}; hfim update or "
                f"`hfim server update` by the Server administration")
            bad += 1
        else:
            out(f"  core       ok    {local}")
        live = int((info.get("fleet") or {}).get("live") or 0)
        out(f"  workers    {'ok  ' if live else 'FAIL'}  {live} live"
            + ("" if live else "; ask the Server administration to start them"))
        bad += 0 if live else 1
        if info.get("draining"):
            out("  draining   FAIL  the Server is being updated; retry after the update")
            bad += 1
        root = repo_root()
        tpl = root / "hfim.yaml"
        if tpl.is_file():
            data = read_yaml(str(tpl)) or {}
            requirements = {"core": data.get("core"), "simulator": data.get("simulator"),
                            "campaigns": []}
            if sdk_requirement(data):
                requirements["sdk"] = sdk_requirement(data)
            try:
                answer = conn.api().preflight({
                    "core_identity": local, "snapshot_bytes": 0, "snapshot_files": 0,
                    "requirements": requirements})
            except ApiError as e:
                out(f"  preflight  FAIL  {e}")
                return 1
            unmet = answer.get("unmet") or []
            for u in unmet:
                out(f"  preflight  FAIL  {u.get('requirement')}: {u.get('message')}"
                    + (f"; {u.get('fix')}" if u.get("fix") else ""))
            if not unmet:
                out(f"  preflight  ok    {root.name}")
            bad += len(unmet)
        return 1 if bad else 0
    finally:
        conn.close()


# -- hfim remote ... -------------------------------------------------------

def _parse_value(text: str):
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError:
        return text


def cmd_remote(argv: List[str], out: Out = _out) -> int:
    p = argparse.ArgumentParser(prog="hfim remote", description="the Servers this Member uses")
    sub = p.add_subparsers(dest="verb", required=True)
    q = sub.add_parser("add", help="declare a Server, then check the route to it")
    q.add_argument("name")
    q.add_argument("--api", help="Server API base URL (https://...)")
    q.add_argument("--transport", default=None, help="direct, ssh-tunnel or command")
    q.add_argument("--credential", default=None, help="none, token, keychain, command or peer")
    q.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                   help="a Transport setting, or credential.KEY=VALUE for a Credential one; "
                        "the value is read as YAML (options=[\"-i\",\"~/.ssh/key\"])")
    q.add_argument("--site-hint", default="", help="shown when the route cannot open")
    q.add_argument("--default", action="store_true", help="make it the default Campaign Machine")
    q.add_argument("--no-check", action="store_true", help="write the entry without hfim doctor --on")
    sub.add_parser("list", help="the declared Servers")
    q = sub.add_parser("remove", help="forget a Server")
    q.add_argument("name")
    q = sub.add_parser("use", help="the Campaign Machine for this repository (never committed)")
    q.add_argument("name", help="a Server name, or local")
    q = sub.add_parser("login", help="store an Access Token (read from stdin) in the keychain")
    q.add_argument("name")
    q = sub.add_parser("notify", help="where the Server tells you a Submission ended")
    q.add_argument("name")
    q.add_argument("--telegram", action="store_true", required=True)
    q.add_argument("--chat-id", required=True, help="the Telegram chat to write to")
    q.add_argument("--token-stdin", action="store_true",
                   help="also send a bot token read from stdin (else the Server's own bot)")
    a = p.parse_args(argv)
    path = servers.servers_path()
    try:
        entries = servers.load(path)
    except servers.ServersError as e:
        return _fail(out, e)

    if a.verb == "add":
        raw = {"transport": {}, "credential": {}}
        if a.transport:
            raw["transport"]["kind"] = a.transport
        if a.credential:
            raw["credential"]["kind"] = a.credential
        for item in a.set:
            key, sep, value = item.partition("=")
            if not sep:
                out(f"hfim: --set {item}: expected KEY=VALUE")
                return 2
            block = "transport"
            if key.startswith("credential."):
                block, key = "credential", key[len("credential."):]
            elif key.startswith("transport."):
                key = key[len("transport."):]
            raw[block][key] = _parse_value(value)
        entry_raw = {"transport": raw["transport"] or None,
                     "credential": raw["credential"] or None}
        if a.api:
            entry_raw["api"] = a.api
        if a.site_hint:
            entry_raw["site_hint"] = a.site_hint
        entry_raw = {k: v for k, v in entry_raw.items() if v is not None}
        try:
            entry = servers.entry_from(a.name, entry_raw)
        except servers.ServersError as e:
            return _fail(out, e)
        problems = entry.problems()
        if problems:
            out("hfim: the entry is not valid, nothing was written:")
            for prob in problems:
                out(f"  {prob}")
            return 1
        replaced = a.name in entries.servers
        entries.servers[a.name] = entry
        if a.default:
            entries.default = a.name
        entries.save()
        out(f"{'replaced' if replaced else 'added'} {a.name} ({access.describe(entry)}) in {path}")
        if a.no_check:
            return 0
        out(f"hfim doctor --on {a.name}")
        return doctor_on(a.name, out)

    if a.verb == "list":
        if not entries.servers:
            out(f"no Servers in {path}; hfim remote add NAME ... declares one")
            return 0
        for name, entry in sorted(entries.servers.items()):
            mark = "*" if entries.default == name else " "
            api = entry.api or "(from the route)"
            out(f"{mark} {name:<12} {access.describe(entry):<22} {api}")
        out(f"default: {entries.default}")
        return 0

    if a.verb == "remove":
        if a.name not in entries.servers:
            return _fail(out, servers.ServersError(f"no Server named {a.name!r} in {path}"))
        del entries.servers[a.name]
        if entries.default == a.name:
            entries.default = servers.LOCAL
        entries.save()
        out(f"removed {a.name}")
        return 0

    if a.verb == "use":
        if a.name != servers.LOCAL and a.name not in entries.servers:
            return _fail(out, servers.ServersError(f"no Server named {a.name!r} in {path}"))
        f = location.write_repo_choice(repo_root(), a.name)
        out(f"this repository runs on {a.name} ({f})")
        return 0

    try:
        entry = entries.get(a.name)
    except servers.ServersError as e:
        return _fail(out, e)

    if a.verb == "login":
        token = sys.stdin.readline().strip()
        if not token:
            out("hfim: no token on stdin")
            return 1
        try:
            access.store_token(entry, token)
        except CredentialError as e:
            return _fail(out, e)
        out(f"stored the Access Token of {a.name}")
        return 0

    if a.verb == "notify":
        body = {"telegram": {"chat_id": str(a.chat_id)}}
        if a.token_stdin:
            token = sys.stdin.readline().strip()
            if not token:
                out("hfim: --token-stdin given, but no token on stdin")
                return 1
            body["telegram"]["bot_token"] = token
        conn = Connection(entry)
        try:
            conn.api().put_notify(body)
        except (RouteError, CredentialError, ApiError) as e:
            return _fail(out, e)
        finally:
            conn.close()
        out(f"{a.name} will tell Telegram chat {a.chat_id} when a Submission ends")
        return 0
    return 2


# -- hfim runs ... ---------------------------------------------------------

def cmd_runs(argv: List[str], out: Out = _out, follower_kw: Optional[dict] = None) -> int:
    p = argparse.ArgumentParser(prog="hfim runs", description="Submissions on Servers")
    p.add_argument("verb", nargs="?", default="list",
                   choices=["list", "show", "attach", "cancel", "fetch", "clean"])
    p.add_argument("id", nargs="?", help="a Submission Id or campaign id, or a unique prefix")
    p.add_argument("--on", help="the Server (default: the one each Submission went to)")
    p.add_argument("--all", action="store_true", help="also Submissions of other repositories")
    p.add_argument("--latest", action="store_true", help="the newest Submission of this repository")
    p.add_argument("--campaign", action="append", default=[], help="fetch only this campaign")
    p.add_argument("--no-fetch", action="store_true")
    a = p.parse_args(argv)
    root = repo_root()
    journal = FileJournal(root)

    if a.verb == "list":
        return _runs_list(a, journal, out)
    try:
        sub = journal.find(a.id, latest=a.latest)
    except JournalError as e:
        return _fail(out, e)
    try:
        entry = load_entry(a.on or sub.server)
    except servers.ServersError as e:
        return _fail(out, e)
    conn = Connection(entry)
    try:
        api = conn.api()
        if a.verb == "show":
            data = api.submission(sub.submission_id)
            out(f"{sub.submission_id}  {data.get('state')}  on {sub.server}")
            for c in data.get("campaigns") or []:
                prog = c.get("progress") or {}
                out(f"  {c.get('campaign_id')}  {c.get('state')}  "
                    f"{prog.get('completed', 0)}/{prog.get('submitted', '?')}  "
                    f"golden {c.get('golden_key') or '-'}")
            return 0
        if a.verb == "cancel":
            data = api.cancel(sub.submission_id)
            sub.state = data.get("state") or sub.state
            journal.save(sub)
            out(f"{sub.submission_id}: {sub.state}")
            return 0
        if a.verb == "fetch" and sub.command != "run":
            out(f"{sub.submission_id} is a `{sub.command}` Submission: what it made stays "
                f"on {sub.server}, so there is nothing to fetch")
            return 0
        if a.verb == "attach":
            if sub.state == "prepared":
                out(f"{sub.submission_id}: sending the Submission again")
                answer = api.submit(sub.body)
                sub.state = answer.get("state") or "submitted"
                journal.save(sub)
            return _attach_and_fetch(conn, journal, sub, root, out, a.no_fetch, follower_kw)
        if a.verb == "fetch":
            report: FetchReport = Fetcher(root, journal, out=out).fetch(api, sub, a.campaign or None)
            return 0 if report.ok else 1
        if a.verb == "clean":
            bad = 0
            for c in sub.campaigns:
                mh = sub.fetched.get(c.campaign_id)
                if not mh:
                    out(f"{c.campaign_id}: not fetched here, so the Server copy stays "
                        f"(hfim runs fetch {sub.submission_id})")
                    bad += 1
                    continue
                try:
                    api.delete_results(sub.submission_id, c.campaign_id, mh)
                    out(f"{c.campaign_id}: removed the Server copy")
                except ApiError as e:
                    out(f"{c.campaign_id}: kept on the Server: {e}")
                    bad += 1
            return 1 if bad else 0
    except KeyboardInterrupt:
        return EXIT_INTERRUPTED
    except (RouteError, CredentialError, ApiError) as e:
        return _fail(out, e)
    finally:
        conn.close()
    return 2


def _runs_list(a, journal, out: Out) -> int:
    subs = journal.list(a.on)
    if not a.all:
        if not subs:
            out("no Submissions from this repository")
            return 0
        for s in subs:
            done = sum(1 for c in s.campaigns if c.campaign_id in s.fetched)
            out(f"{s.submission_id}  {s.state:<10} {s.server:<10} {len(s.campaigns)} campaign(s), "
                f"{done} fetched")
        return 0
    names = [a.on] if a.on else sorted(servers.load(servers.servers_path()).servers)
    rc = 0
    for name in names:
        try:
            entry = load_entry(name)
        except servers.ServersError as e:
            rc = _fail(out, e)
            continue
        conn = Connection(entry)
        try:
            for s in conn.api().submissions():
                out(f"{s.get('submission_id')}  {s.get('state'):<10} {name:<10} "
                    f"{len(s.get('campaigns') or [])} campaign(s)")
        except (RouteError, CredentialError, ApiError) as e:
            rc = _fail(out, e)
        finally:
            conn.close()
    return rc
