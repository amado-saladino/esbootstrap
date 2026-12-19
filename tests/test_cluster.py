import json
import os
import stat
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from click.testing import CliRunner

from esbootstrap import secrets
from esbootstrap.cli import main
from esbootstrap.cluster import QueryError, es_get
from esbootstrap.config import Config
from esbootstrap.nodes import configure as C
from esbootstrap.nodes.remote import CmdResult, FakeRunner
from esbootstrap.state import State


def make_cfg(tmp_path, **kw):
    return Config(region="r", vpc_id="v", resource_group_name="g", nlb_name="n", nlb_subnet_ids=[],
                  target_group_prefix="t", acm_arn="a", parameter_store_prefix="/p", hostname_prefix="es-node",
                  es_version="9.1.0", es_package_format="debian", ca_path="/ca", cluster_name="es-prod",
                  state_dir=str(tmp_path / "st"), **kw)


# ---------- elasticsearch.yml
def test_yml_roles_seeds_and_bootstrap(tmp_path):
    cfg = make_cfg(tmp_path)
    seeds = ["es-node-1", "es-node-2"]
    leader = C.render_yml(cfg, "es-node-1", "master-data", seeds, "es-node-1", True)
    other = C.render_yml(cfg, "es-node-3", "data", seeds, "es-node-1", True)
    assert "node.roles: [master, data]" in leader and "cluster.initial_master_nodes: [es-node-1]" in leader
    assert "node.roles: [data]" in other and "initial_master_nodes" not in other
    assert "discovery.seed_hosts: [es-node-1, es-node-2]" in other
    assert "initial_master_nodes" not in C.render_yml(cfg, "es-node-1", "master", seeds, "es-node-1", False)
    assert "xpack.security.transport.ssl.verification_mode: certificate" in other
    assert "keystore.path: /etc/elasticsearch/certs/es-node-3.p12" in other
    import re
    assert not re.search(r"\d+\.\d+\.\d+\.\d+", other)  # no IPs anywhere


# ---------- configure script (stubbed keystore tool)
@pytest.fixture
def conf(tmp_path):
    d = tmp_path / "etc"
    d.mkdir()
    (d / "elasticsearch.yml").write_text("# package default\n")
    (d / "elasticsearch.keystore").write_text("ks")
    b = tmp_path / "bin"
    b.mkdir()
    ks = b / "ks"
    ks.write_text('#!/bin/bash\nset -e\nS="$(dirname "$0")/settings"\n'
                  'case $1 in\n'
                  '  list) cat "$S";;\n'
                  '  remove) grep -vxF "$2" "$S" > "$S.n"; mv "$S.n" "$S"\n'
                  '    printf ks > "$ES_PATH_CONF/elasticsearch.keystore.tmp"\n'
                  '    chmod 600 "$ES_PATH_CONF/elasticsearch.keystore.tmp"\n'
                  '    mv "$ES_PATH_CONF/elasticsearch.keystore.tmp" "$ES_PATH_CONF/elasticsearch.keystore"\n'
                  '    echo "removed $2" >> "$(dirname "$0")/log";;\n'
                  'esac\n')
    ks.chmod(ks.stat().st_mode | stat.S_IEXEC)
    (b / "settings").write_text("keystore.seed\nautoconfiguration.password_hash\n" + "\n".join(C.AUTOCONFIG_KEYSTORE_SETTINGS) + "\n")
    # Simulate /etc/elasticsearch (0750 root:elasticsearch) where elasticsearch user cannot write .tmp
    ru = b / "runuser"
    ru.write_text('#!/bin/bash\necho "write permissions required for [$ES_PATH_CONF]" >&2\nexit 78\n')
    ru.chmod(ru.stat().st_mode | stat.S_IEXEC)
    return dict(dir=d, bin=b, ks=str(ks))


def run_conf(conf, yml="a: 1\n"):
    env = {**os.environ, "PATH": f"{conf['bin']}:{os.environ['PATH']}"}
    s = C.configure_script(yml, str(conf["dir"]), conf["ks"])
    return subprocess.run(["bash", "-c", s], capture_output=True, text=True, env=env)


def test_configure_writes_backs_up_and_cleans_keystore(conf):
    r = run_conf(conf)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "updated"
    assert (conf["dir"] / "elasticsearch.yml").read_text() == "a: 1\n"
    assert (conf["dir"] / "elasticsearch.yml.esbootstrap.bak").read_text() == "# package default\n"
    assert stat.S_IMODE((conf["dir"] / "elasticsearch.keystore").stat().st_mode) == 0o660
    left = (conf["bin"] / "settings").read_text().split()
    assert left == ["keystore.seed", "autoconfiguration.password_hash"]  # the elastic password hash survives
    assert run_conf(conf).stdout.strip() == "unchanged"
    run_conf(conf, "a: 2\n")
    assert (conf["dir"] / "elasticsearch.yml.esbootstrap.bak").read_text() == "# package default\n"  # backup kept


def test_configure_script_sh_syntax():
    s = C.configure_script("cluster.name: es-prod\n")
    r = subprocess.run(["sh", "-n", "-c", s], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


# ---------- start / cluster formation
def test_start_script_syntax_and_validation():
    assert subprocess.run(["bash", "-n", "-c", C.start_script("es-node-1")]).returncode == 0
    with pytest.raises(AssertionError):
        C.start_script("x; reboot")


def test_curl_script_quotes_password():
    s = C.curl_script("es-node-1", "pa'ss $(x)", "/_cluster/health")
    assert subprocess.run(["bash", "-n", "-c", s]).returncode == 0
    assert "'elastic:pa'\"'\"'ss $(x)'" in s


INST = [{"id": "i-1", "role": "master-data"}, {"id": "i-2", "role": "data"}]
NAMES = {"i-1": "es-node-1", "i-2": "es-node-2"}


def test_form_cluster_green(tmp_path):
    h = {"status": "green", "number_of_nodes": 2}
    r = FakeRunner({"_cluster/health": CmdResult(0, json.dumps(h), ""), "systemctl": CmdResult(0, "started\nready\n", "")})
    assert C.form_cluster(r, make_cfg(tmp_path), INST, NAMES, "i-1", "pw")["status"] == "green"
    starts = [c for c in r.calls if "systemctl is-active" in c[1]]
    assert starts[0][0] == "i-1" and len(starts) == 2  # leader first


@pytest.mark.parametrize("body,msg", [('{"status":"yellow","number_of_nodes":2}', "not ready"),
                                      ('{"status":"green","number_of_nodes":1}', "not ready"),
                                      ("", "wrong elastic password")])
def test_form_cluster_failures(tmp_path, body, msg):
    r = FakeRunner({"_cluster/health": CmdResult(0, body, "")})
    with pytest.raises(RuntimeError, match=msg):
        C.form_cluster(r, make_cfg(tmp_path), INST, NAMES, "i-1", "pw")


def test_form_cluster_dry_run(tmp_path):
    r = FakeRunner()
    C.form_cluster(r, make_cfg(tmp_path), INST, NAMES, "i-1", None, dry_run=True)
    assert r.calls == []


# ---------- health / status
class H(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.seen.append((self.path, self.headers.get("Authorization")))
        if self.headers.get("Authorization") is None or "ZWxhc3RpYzpnb29k" not in self.headers["Authorization"]:
            self.send_response(401); self.end_headers(); return
        body = {"/_cluster/health": {"cluster_name": "es-prod", "status": self.server.health, "number_of_nodes": 2,
                                     "number_of_data_nodes": 2, "active_shards": 4, "unassigned_shards": 0}}.get(self.path.split("?")[0])
        if self.path.startswith("/_cat/nodes"):
            body = [{"name": "es-node-1", "ip": "10.0.0.1", "node.role": "dm", "master": "*", "heap.percent": "30", "version": "9.1.0"}]
        self.send_response(200); self.end_headers(); self.wfile.write(json.dumps(body).encode())

    def log_message(self, *a):
        pass


@pytest.fixture
def server():
    srv = HTTPServer(("127.0.0.1", 0), H)
    srv.seen, srv.health = [], "green"
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A config file + state dir in tmp, with the password available through the env."""
    cfgp = tmp_path / "c.yml"
    cfgp.write_text(f"""region: eu-west-1
vpc_id: vpc-1
resource_group_name: rg
nlb: {{name: n, subnet_ids: [s-1]}}
target_group_prefix: t
acm_arn: a
parameter_store_prefix: /p
hostname_prefix: es-node
elasticsearch: {{version: 9.1.0, package_format: debian, ca_path: /ca}}
state_dir: {tmp_path}/st
log_dir: {tmp_path}/logs
""")
    st = State.for_config(str(tmp_path / "st"), "n")
    st.data["nodes"] = {"i-1": {"hostname": "es-node-1"}, "i-2": {"hostname": "es-node-2"}}
    st.data["leader"] = "i-1"
    st.save()
    monkeypatch.setenv(secrets.ENV_PASSWORD, "good")
    return cfgp


def test_health_via_nlb(project, server):
    r = CliRunner().invoke(main, ["-c", str(project), "health", "--via", "nlb", "--url", f"http://127.0.0.1:{server.server_port}"])
    assert r.exit_code == 0 and "GREEN" in r.output and "via nlb" in r.output


def test_health_exit_codes(project, server):
    url = ["--via", "nlb", "--url", f"http://127.0.0.1:{server.server_port}"]
    server.health = "yellow"
    assert CliRunner().invoke(main, ["-c", str(project), "health", *url]).exit_code == 1
    server.health = "red"
    assert CliRunner().invoke(main, ["-c", str(project), "health", *url]).exit_code == 2


def test_health_wrong_password_and_unreachable(project, server, monkeypatch):
    monkeypatch.setenv(secrets.ENV_PASSWORD, "bad")
    r = CliRunner().invoke(main, ["-c", str(project), "health", "--via", "nlb", "--url", f"http://127.0.0.1:{server.server_port}"])
    assert r.exit_code == 3 and "wrong elastic password" in r.output
    r = CliRunner().invoke(main, ["-c", str(project), "health", "--via", "nlb", "--url", "http://127.0.0.1:9"])
    assert r.exit_code == 3


def test_auto_falls_back_to_ssm(project, server, tmp_path):
    from esbootstrap.config import load_config
    cfg = load_config(project)
    st = State.for_config(cfg.state_dir, cfg.nlb_name)
    body = json.dumps({"cluster_name": "es-prod", "status": "green"})
    runner = FakeRunner({"_cluster/health": CmdResult(0, body, "")})
    data, how = es_get(cfg, st, "/_cluster/health", "auto", url="http://127.0.0.1:9", runner=runner)
    assert how == "ssm" and data["status"] == "green"
    assert "es-node-1:9200" in runner.calls[0][1]


def test_status_reports_missing_nodes(project, server):
    r = CliRunner().invoke(main, ["-c", str(project), "status", "--via", "nlb", "--url", f"http://127.0.0.1:{server.server_port}"])
    assert "es-node-1" in r.output and "MISSING from cluster: es-node-2" in r.output and r.exit_code == 2


def test_no_password_is_reported(project, monkeypatch):
    monkeypatch.delenv(secrets.ENV_PASSWORD)
    r = CliRunner().invoke(main, ["-c", str(project), "health", "--via", "ssm"])
    assert r.exit_code == 3 and "no elastic password" in r.output


def test_configure_nodes_runs_per_node(tmp_path):
    r = FakeRunner({"systemctl is-active": CmdResult(1, "", ""), "cmp -s": CmdResult(0, "updated\n", "")})
    C.configure_nodes(r, make_cfg(tmp_path), INST, NAMES, "i-1", formed=False)
    scripts = {iid: s for iid, s in r.calls if "EOF_YML" in s}
    assert set(scripts) == {"i-1", "i-2"}
    assert "initial_master_nodes" in scripts["i-1"] and "initial_master_nodes" not in scripts["i-2"]
    assert "node.roles: [data]" in scripts["i-2"]


def test_configure_nodes_dry_run(tmp_path):
    r = FakeRunner()
    C.configure_nodes(r, make_cfg(tmp_path), INST, NAMES, "i-1", False, dry_run=True)
    assert r.calls == []
