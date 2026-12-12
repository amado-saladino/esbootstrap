import subprocess

import pytest

from esbootstrap.config import Config
from esbootstrap.nodes.hosts import BEGIN, END, assign_hostnames, hosts_script, render_block
from esbootstrap.state import State

DEFAULT = (
    "127.0.0.1 localhost\n"
    "127.0.1.1 ip-10-0-0-5\n"
    "\n# The following lines are desirable for IPv6 capable hosts\n"
    "::1 ip6-localhost ip6-loopback\nfe00::0 ip6-localnet\n"
)


def sh(script):
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True)


@pytest.fixture
def hosts(tmp_path):
    f = tmp_path / "hosts"
    f.write_text(DEFAULT)
    f.chmod(0o640)
    return f


def run(f, entries):
    r = sh(hosts_script(render_block(entries), str(f)))
    return r


def outside(text):
    out, skip = [], False
    for line in text.splitlines(keepends=True):
        if line.strip() == BEGIN: skip = True; continue
        if line.strip() == END: skip = False; continue
        if not skip: out.append(line)
    return "".join(out)


E1 = [("10.0.0.5", "es-node-1"), ("10.0.1.6", "es-node-2")]


def test_appends_block_and_preserves_defaults(hosts):
    r = run(hosts, E1)
    assert r.returncode == 0 and r.stdout.strip() == "updated"
    text = hosts.read_text()
    assert text.startswith(DEFAULT)
    assert "10.0.0.5 es-node-1\n10.0.1.6 es-node-2\n" in text
    assert oct(hosts.stat().st_mode & 0o777) == "0o640"
    assert (hosts.parent / "hosts.esbootstrap.bak").read_text() == DEFAULT


def test_idempotent_and_updates_in_place(hosts):
    run(hosts, E1)
    assert run(hosts, E1).stdout.strip() == "unchanged"
    r = run(hosts, [("10.0.0.9", "es-node-1"), ("10.0.1.6", "es-node-2")])
    assert r.stdout.strip() == "updated"
    text = hosts.read_text()
    assert text.count(BEGIN) == 1 and "10.0.0.9 es-node-1" in text and "10.0.0.5" not in text.split(BEGIN)[1]
    assert outside(text) == DEFAULT
    assert (hosts.parent / "hosts.esbootstrap.bak").read_text() == DEFAULT  # backup kept from first run


def test_user_lines_after_block_untouched(hosts):
    run(hosts, E1)
    hosts.write_text(hosts.read_text() + "192.168.1.1 custom.example\n")
    run(hosts, [("10.0.0.7", "es-node-1")])
    assert outside(hosts.read_text()) == DEFAULT + "192.168.1.1 custom.example\n"


def test_no_trailing_newline_not_merged(hosts):
    hosts.write_text("127.0.0.1 localhost")
    run(hosts, E1)
    assert hosts.read_text().startswith("127.0.0.1 localhost\n" + BEGIN)


def test_refuses_unbalanced_markers(hosts):
    broken = DEFAULT + BEGIN + "\n10.0.0.5 es-node-1\n"
    hosts.write_text(broken)
    r = run(hosts, E1)
    assert r.returncode == 2 and hosts.read_text() == broken


def test_hostname_assignment_is_stable(tmp_path):
    cfg = Config(region="r", vpc_id="v", resource_group_name="g", nlb_name="n", nlb_subnet_ids=[],
                 target_group_prefix="t", acm_arn="a", parameter_store_prefix="/p", hostname_prefix="es-node",
                 es_version="8.15.3", es_package_format="rpm", ca_path="/ca")
    st = State.for_config(str(tmp_path), "n")
    a = assign_hostnames(cfg, st, ["i-b", "i-a"])
    assert a == {"i-a": "es-node-1", "i-b": "es-node-2"}
    b = assign_hostnames(cfg, State.for_config(str(tmp_path), "n"), ["i-c", "i-a", "i-b"])  # reloaded from disk
    assert b == {"i-a": "es-node-1", "i-b": "es-node-2", "i-c": "es-node-3"}
