"""Workers never share a QEMU port, and a controller only drives its own QEMU.

Two campaigns running at once on one host used to give worker k of each the
same gdb/qmp pair (1234+k, 4444+k). One campaign's `docker run -p` then exited
125, and its QMP and GDB clients reached the other campaign's QEMU: their
teardown quit it, so that injection recorded "Program exited (code=0) before
reaching target instruction". These tests cover the three parts of the fix:
ports taken from the kernel before every launch, a launch that dies for a port
reason retried rather than recorded, and the QMP identity check.
"""

import json
import socket
import threading
from unittest.mock import Mock, patch

import pytest

from fim.campaigns.parallel_runner import _WorkerWithSharedState
from fim.core.configuration.run_context import RunContext
from fim.core.qemu_controller import QEMUController, QMPError, alloc_free_port_pair
from fim.core.configuration.frozen import with_changes


@pytest.fixture
def temp_config_file(tmp_path):
    p = tmp_path / "test_config.yaml"
    p.write_text("""
benchmark: "test_benchmark"
injection_mode: "timer"
seed: 42
num_injections: 10
target_types: ["register"]
target_registers: ["x10", "x11"]
fault_model: "single_bit_flip"
timeout: 10
bit_width: 64
checkpoint_locations: ["main"]
qemu_path: "/usr/bin/qemu-system-riscv64"
gdb_path: "/usr/bin/riscv64-unknown-linux-gnu-gdb"
gdb_port: 1234
qmp_port: 4444
output_dir: "results"
continue_on_error: true
""")
    return str(p)


@pytest.fixture
def temp_elf_file(tmp_path):
    d = tmp_path / "build" / "test_benchmark" / "bin"
    d.mkdir(parents=True, exist_ok=True)
    elf = d / "test_benchmark.elf"
    elf.write_bytes(b"\x7fELF")
    return str(elf)


@pytest.fixture
def concrete_campaign_class():
    from fim.campaigns.base_campaign import BaseCampaign

    class PortCampaign(BaseCampaign):
        def inject_fault(self, target, fault_model, bit_position=None):
            return (0x1234, 0x1235, bit_position or 0)

        def _select_injection_target(self):
            return ("register", "x10")

    return PortCampaign


# ---------------------------------------------------------------------------
# Allocation
# ---------------------------------------------------------------------------

def test_port_pair_is_two_distinct_free_ports():
    gdb, qmp = alloc_free_port_pair()
    assert gdb != qmp
    for port in (gdb, qmp):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.bind(("127.0.0.1", port))  # free right now
        finally:
            s.close()


def test_a_worker_has_no_fixed_ports_it_takes_them_per_launch(tmp_path):
    class Probe:
        def __init__(self, config_path):
            self.run_context = RunContext()

    worker = _WorkerWithSharedState(
        worker_id=3, campaign_class=Probe, config_path="c.yaml", fault_specs=[],
        collector=Mock(), qcow2_path=None, shared_output_dir=str(tmp_path),
        total_instructions=10, fim_init_icount=1)
    campaign = worker._build_campaign()
    assert campaign.run_context.fresh_ports_per_launch is True
    # No base-plus-index pair (1237, 4447) handed down.
    assert campaign.run_context.gdb_port is None
    assert campaign.run_context.qmp_port is None


# ---------------------------------------------------------------------------
# Launch: fresh ports every time, port deaths retried
# ---------------------------------------------------------------------------

def _launching_campaign(concrete_campaign_class, temp_config_file, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    campaign = concrete_campaign_class(temp_config_file)
    campaign.setup()
    campaign._prepare_serial_feeder = Mock()
    campaign.config = with_changes(campaign.config, injection_mode="timer")
    seen = []

    def start():
        seen.append((campaign.qemu.gdb_port, campaign.qemu.qmp_port,
                     campaign.gdb.port, campaign.run_context.gdb_port))
    campaign.qemu.start.side_effect = start
    campaign.qemu.get_exit_status.return_value = (False, None)
    return campaign, seen


@patch('fim.campaigns.base_campaign.QEMUController')
@patch('fim.campaigns.base_campaign.GDBController')
@patch('fim.campaigns.base_campaign.CheckpointManager')
def test_a_worker_takes_new_ports_before_every_launch(
        mock_ckpt, mock_gdb, mock_qemu, temp_config_file, temp_elf_file,
        concrete_campaign_class, tmp_path, monkeypatch):
    campaign, seen = _launching_campaign(
        concrete_campaign_class, temp_config_file, tmp_path, monkeypatch)
    campaign.run_context.fresh_ports_per_launch = True
    for i in range(3):
        campaign._start_qemu_for_injection(injection_id=i + 1)
    assert len(seen) == 3
    assert len({(g, q) for g, q, _, _ in seen}) == 3, seen
    for gdb, qmp, gdb_client, ctx in seen:
        assert gdb != qmp
        # The GDB client and the RunContext follow the QEMU's port.
        assert gdb_client == gdb == ctx


@patch('fim.campaigns.base_campaign.QEMUController')
@patch('fim.campaigns.base_campaign.GDBController')
@patch('fim.campaigns.base_campaign.CheckpointManager')
def test_stated_ports_are_kept_for_a_single_campaign(
        mock_ckpt, mock_gdb, mock_qemu, temp_config_file, temp_elf_file,
        concrete_campaign_class, tmp_path, monkeypatch):
    campaign, seen = _launching_campaign(
        concrete_campaign_class, temp_config_file, tmp_path, monkeypatch)
    assert campaign.run_context.fresh_ports_per_launch is False
    stated = (campaign.qemu.gdb_port, campaign.qemu.qmp_port)
    campaign._start_qemu_for_injection(injection_id=1)
    campaign._start_qemu_for_injection(injection_id=2)
    assert [(g, q) for g, q, _, _ in seen] == [stated, stated]


@patch('fim.campaigns.base_campaign.QEMUController')
@patch('fim.campaigns.base_campaign.GDBController')
@patch('fim.campaigns.base_campaign.CheckpointManager')
def test_a_server_worker_takes_new_ports_before_every_launch(
        mock_ckpt, mock_gdb, mock_qemu, temp_config_file, temp_elf_file,
        concrete_campaign_class, tmp_path, monkeypatch):
    """A Server worker process (FIM_WORKER_INDEX set, one injection per
    run_single_index call) is a worker too: it never keeps the stated ports."""
    monkeypatch.setenv("FIM_WORKER_INDEX", "3")
    campaign, seen = _launching_campaign(
        concrete_campaign_class, temp_config_file, tmp_path, monkeypatch)
    assert campaign.run_context.fresh_ports_per_launch is True
    campaign._start_qemu_for_injection(injection_id=1)
    campaign._start_qemu_for_injection(injection_id=2)
    assert len({(g, q) for g, q, _, _ in seen}) == 2, seen
    assert all((g, q) != (1234, 4444) for g, q, _, _ in seen)


@patch('fim.campaigns.base_campaign.QEMUController')
@patch('fim.campaigns.base_campaign.GDBController')
@patch('fim.campaigns.base_campaign.CheckpointManager')
def test_a_launch_that_dies_on_its_port_is_retried_not_recorded(
        mock_ckpt, mock_gdb, mock_qemu, temp_config_file, temp_elf_file,
        concrete_campaign_class, tmp_path, monkeypatch):
    """docker run returns, then exits 125 (port already allocated): before the
    fix start() had already returned, so the injection went on and recorded
    'Program exited (code=125) before reaching target instruction'."""
    campaign, seen = _launching_campaign(
        concrete_campaign_class, temp_config_file, tmp_path, monkeypatch)
    campaign.qemu.get_exit_status.side_effect = [(True, 125), (False, None)]
    campaign._start_qemu_for_injection(injection_id=1)
    assert len(seen) == 2
    assert seen[0][:2] != seen[1][:2], "the retry must take fresh ports"


# ---------------------------------------------------------------------------
# Identity: the QMP peer is the QEMU this controller launched
# ---------------------------------------------------------------------------

class _FakeQMP:
    """A QMP server on a real loopback socket that answers query-name with
    `name` (another QEMU's, or ours)."""

    def __init__(self, name):
        self.name = name
        self.commands = []
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(1)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        conn, _ = self.sock.accept()
        send = lambda obj: conn.sendall((json.dumps(obj) + "\r\n").encode())
        send({"QMP": {"version": {}, "capabilities": []}})
        buf = b""
        while True:
            data = conn.recv(4096)
            if not data:
                return
            buf += data
            while b"}" in buf:
                line, _, buf = buf.partition(b"}")
                cmd = json.loads(line + b"}")["execute"]
                self.commands.append(cmd)
                if cmd == "query-name":
                    send({"return": {"name": self.name}})
                else:
                    send({"return": {}})


def _controller(temp_elf_file, port, launched):
    # The docker form: no QEMU binary needed on this host, nothing launched.
    c = QEMUController(elf_path=str(temp_elf_file), qemu_binary="/opt/qemu/bin/qemu-system-riscv64",
                       gdb_port=port + 1 if port < 65535 else port - 1, qmp_port=port,
                       docker_image="hfim-sim-qemu:test")
    c.launch_name = launched
    return c


def test_a_qmp_peer_with_another_name_is_refused(temp_elf_file, monkeypatch):
    monkeypatch.setenv("HFIM_QMP_RETRIES", "3")
    server = _FakeQMP("hfim-someoneelse")
    c = _controller(temp_elf_file, server.port, "hfim-ours")
    with pytest.raises(QMPError, match="answers for another QEMU"):
        c._connect_qmp()
    # Nothing but the handshake and the question reached the other machine.
    assert server.commands == ["qmp_capabilities", "query-name"]


def test_our_own_qemu_passes_the_identity_check(temp_elf_file, monkeypatch):
    monkeypatch.setenv("HFIM_QMP_RETRIES", "3")
    server = _FakeQMP("hfim-ours")
    c = _controller(temp_elf_file, server.port, "hfim-ours")
    c._connect_qmp()
    assert server.commands == ["qmp_capabilities", "query-name"]


def test_every_launch_is_named_last_on_the_command_line(temp_elf_file):
    c = QEMUController(elf_path=str(temp_elf_file), qemu_binary="/opt/qemu/bin/qemu-system-riscv64",
                       gdb_port=40001, qmp_port=40002, extra_args=["-name", "user"],
                       docker_image="hfim-sim-qemu:test")
    names = []

    def fake_popen(cmd, **kw):
        names.append(cmd[cmd.index("-name", cmd.index("user")) + 1])
        raise OSError("not launching")
    with patch("fim.core.qemu_controller.subprocess.Popen", side_effect=fake_popen):
        for _ in range(2):
            with pytest.raises(RuntimeError):
                c.start()
            c._process = None
    assert names[0] != names[1]
    assert all(n.startswith("hfim-") for n in names)
    # The docker container is named per launch as well.
    assert names[1][5:] in c._container_name


# ---------------------------------------------------------------------------
# Teardown never resumes a target
# ---------------------------------------------------------------------------

@patch('fim.campaigns.base_campaign.QEMUController')
@patch('fim.campaigns.base_campaign.GDBController')
@patch('fim.campaigns.base_campaign.CheckpointManager')
def test_injection_cleanup_ends_gdb_without_detach(
        mock_ckpt, mock_gdb, mock_qemu, temp_config_file, temp_elf_file,
        concrete_campaign_class, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    campaign = concrete_campaign_class(temp_config_file)
    campaign.setup()
    campaign._cleanup_injection()
    campaign.gdb.disconnect_without_detach.assert_called()
    campaign.gdb.disconnect.assert_not_called()
    campaign.qemu.stop.assert_called()
