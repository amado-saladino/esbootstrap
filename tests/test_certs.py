import base64
import logging
import os
import stat
import threading
import subprocess

import boto3
import pytest
from moto import mock_aws

from esbootstrap.aws.params import ParameterTooLarge, put_secure
from esbootstrap.config import Config
from esbootstrap.nodes import certs
from esbootstrap.nodes.remote import CmdResult, FakeRunner, run_checked

STUB = r'''#!/bin/bash
# stand-in for elasticsearch-certutil built on openssl; counts invocations
echo "$1" >> "$(dirname "$0")/calls"
cmd=$1; shift
while [ $# -gt 0 ]; do case $1 in --out) out=$2; shift 2;; --ca) ca=$2; shift 2;; --name) name=$2; shift 2;; --dns) dns=$2; shift 2;; *) shift;; esac; done
T=$(mktemp -d)
if [ "$cmd" = ca ]; then
  openssl req -x509 -newkey rsa:2048 -nodes -keyout $T/k -out $T/c -subj /CN=Test-CA -days 30 2>/dev/null
  openssl pkcs12 -export -inkey $T/k -in $T/c -out "$out" -passout pass:
else
  openssl pkcs12 -in "$ca" -passin pass: -nodes -nokeys > $T/ca.crt 2>/dev/null
  openssl pkcs12 -in "$ca" -passin pass: -nodes -nocerts > $T/ca.key 2>/dev/null
  openssl req -newkey rsa:2048 -nodes -keyout $T/n.key -out $T/n.csr -subj "/CN=$name" 2>/dev/null
  echo "subjectAltName=DNS:$dns" > $T/ext
  openssl x509 -req -in $T/n.csr -CA $T/ca.crt -CAkey $T/ca.key -CAcreateserial -out $T/n.crt -days 30 -extfile $T/ext 2>/dev/null
  openssl pkcs12 -export -inkey $T/n.key -in $T/n.crt -certfile $T/ca.crt -out "$out" -passout pass:
fi
'''


@pytest.fixture
def env(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    cu = bindir / "certutil"
    cu.write_text(STUB)
    cu.chmod(cu.stat().st_mode | stat.S_IEXEC)
    return dict(certutil=str(cu), cert_dir=str(tmp_path / "certs"), ca_path=str(tmp_path / "ca" / "ca.p12"),
                calls=bindir / "calls", tmp=tmp_path)


def bash(script):
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True)


def gen_ca(env):
    r = bash(certs.ca_generate_script(env["certutil"]))
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def node(env, ca, host="es-node-1", emit=False):
    return bash(certs.node_cert_script(host, ca, env["ca_path"], emit, env["certutil"], env["cert_dir"]))


def test_ca_script_outputs_loadable_p12(env):
    ca = gen_ca(env)
    p = env["tmp"] / "x.p12"
    p.write_bytes(base64.b64decode(ca))
    assert subprocess.run(["openssl", "pkcs12", "-in", str(p), "-passin", "pass:", "-nokeys"], capture_output=True).returncode == 0


def test_node_cert_hostname_only_and_idempotent(env):
    ca = gen_ca(env)
    r = node(env, ca)
    assert r.returncode == 0, r.stderr
    assert "STATUS=generated" in r.stdout
    key, cert = certs.parse_pems(r.stdout)
    assert "PRIVATE KEY" in key and "BEGIN CERTIFICATE" in cert
    text = subprocess.run(["openssl", "x509", "-noout", "-text"], input=cert, capture_output=True, text=True).stdout
    assert "DNS:es-node-1" in text and "IP Address" not in text
    assert oct(os.stat(env["ca_path"]).st_mode & 0o777) == "0o640"
    n = len(env["calls"].read_text().split())
    r2 = node(env, ca)
    assert "STATUS=existing" in r2.stdout and certs.parse_pems(r2.stdout) is None
    assert len(env["calls"].read_text().split()) == n  # certutil not called again
    assert certs.parse_pems(node(env, ca, emit=True).stdout) is not None  # export on demand


def test_regenerates_when_ca_changes(env):
    node(env, gen_ca(env))
    r = node(env, gen_ca(env))  # a different CA
    assert "STATUS=generated" in r.stdout


def test_rejects_bad_hostname_or_ca():
    with pytest.raises(AssertionError):
        certs.node_cert_script("bad host;", "QQ==", "/ca", False)
    with pytest.raises(AssertionError):
        certs.node_cert_script("ok", "x; rm -rf /", "/ca", False)


class LocalRunner:
    """Runs scripts locally; serialised because all 'nodes' share one filesystem here."""
    def __init__(self):
        self.scripts = []
        self.lock = threading.Lock()

    def run(self, instance_id, script, timeout=600):
        self.scripts.append(script)
        with self.lock:
            r = bash(script)
        return CmdResult(r.returncode, r.stdout, r.stderr)


@pytest.fixture
def aws(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "x")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "x")
    with mock_aws():
        yield boto3.client("ssm", "eu-west-1")


def make_cfg(env):
    return Config(region="eu-west-1", vpc_id="v", resource_group_name="g", nlb_name="n", nlb_subnet_ids=[],
                  target_group_prefix="t", acm_arn="a", parameter_store_prefix="/es/prod", hostname_prefix="es-node",
                  es_version="9.1.0", es_package_format="debian", ca_path=env["ca_path"],
                  tags=[{"Key": "Project", "Value": "es"}])


def test_ensure_node_certs_end_to_end(env, aws):
    cfg = make_cfg(env)
    inst = [{"id": "i-1"}, {"id": "i-2"}]
    names = {"i-1": "es-node-1", "i-2": "es-node-2"}
    runner = LocalRunner()
    kw = dict(certutil=env["certutil"], cert_dir=env["cert_dir"])
    certs.ensure_node_certs(runner, aws, cfg, inst, names, "i-1", **kw)
    ca = aws.get_parameter(Name="/es/prod/ca", WithDecryption=True)["Parameter"]
    assert ca["Type"] == "SecureString" and len(ca["Value"]) < 4096
    for h in names.values():
        assert "PRIVATE KEY" in aws.get_parameter(Name=f"/es/prod/nodes/{h}/key", WithDecryption=True)["Parameter"]["Value"]
        assert "BEGIN CERTIFICATE" in aws.get_parameter(Name=f"/es/prod/nodes/{h}/cert", WithDecryption=True)["Parameter"]["Value"]
    assert aws.list_tags_for_resource(ResourceType="Parameter", ResourceId="/es/prod/ca")["TagList"]
    # rerun: nothing regenerated or re-stored
    v = aws.get_parameter(Name="/es/prod/nodes/es-node-1/key")["Parameter"]["Version"]
    n = len(env["calls"].read_text().split())
    certs.ensure_node_certs(runner, aws, cfg, inst, names, "i-1", **kw)
    assert len(env["calls"].read_text().split()) == n
    assert aws.get_parameter(Name="/es/prod/nodes/es-node-1/key")["Parameter"]["Version"] == v


def test_dry_run_changes_nothing(env, aws):
    runner = FakeRunner()
    certs.ensure_node_certs(runner, aws, make_cfg(env), [{"id": "i-1"}], {"i-1": "es-node-1"}, "i-1", dry_run=True)
    assert runner.calls == [] and aws.describe_parameters()["Parameters"] == []


def test_parameter_too_large(aws):
    with pytest.raises(ParameterTooLarge):
        put_secure(aws, "/big", "x" * 4097, [])


def test_sensitive_output_not_logged(caplog):
    caplog.set_level(logging.DEBUG, logger="esbootstrap")
    fake = FakeRunner({"secret-script": CmdResult(0, "ELASTIC_PASSWORD=hunter2\n", "")})
    run_checked(fake, "i-1", "secret-script CAKEY123", sensitive=True)
    assert "hunter2" not in caplog.text and "CAKEY123" not in caplog.text
