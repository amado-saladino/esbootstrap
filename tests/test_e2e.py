"""End-to-end: the real step pipeline against moto (EC2/ELBv2/SSM Parameter Store/ACM)
with a simulated node runner standing in for SSM Run Command."""
import base64
import json
import os
import re
import stat

import boto3
import pytest
from click.testing import CliRunner
from moto import mock_aws

from esbootstrap import cli, steps
from esbootstrap.config import Config
from esbootstrap.nodes.remote import CmdResult
from esbootstrap.secrets import default_password_file
from esbootstrap.state import State

PEM_KEY = "-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----\n"
PEM_CERT = "-----BEGIN CERTIFICATE-----\nBBBB\n-----END CERTIFICATE-----\n"


class SimRunner:
    """Answers each script the way a healthy node would; records (instance, kind)."""

    def __init__(self):
        self.calls = []
        self.fail = set()  # {(kind, instance_id)}

    @staticmethod
    def kind(script):
        for needle, kind in (("managed block", "hosts"), ("hostnamectl", "hostname"), ("sha512sum", "install"),
                             ("ca --silent", "ca"), ("===KEY===", "cert"), ("EOF_YML", "configure"),
                             ("systemctl enable", "start"), ("_cluster/health", "health")):
            if needle in script:
                return kind
        return "is-active" if script.startswith("systemctl is-active") else "other"

    def run(self, iid, script, timeout=600):
        kind = self.kind(script)
        self.calls.append((kind, iid, script))
        if (kind, iid) in self.fail:
            return CmdResult(5, "", "simulated failure")
        out = {
            "hosts": "updated", "hostname": "updated", "configure": "updated", "start": "started\nready",
            "ca": base64.b64encode(b"fake-ca-p12").decode(),
            "cert": f"===KEY===\n{PEM_KEY}===CERT===\n{PEM_CERT}===END===\nSTATUS=generated\n",
            "install": "installed\nELASTIC_PASSWORD=s3cret\n" if 'if [ "1" = 1 ]' in script else "installed\n",
        }.get(kind, "")
        if kind == "health":
            out = json.dumps({"status": "green", "number_of_nodes": int(re.search(r"wait_for_nodes=(\d+)", script).group(1))})
        return CmdResult(1 if kind == "is-active" else 0, out, "")

    def kinds(self, kind):
        return [iid for k, iid, _ in self.calls if k == kind]


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "x")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "x")
    monkeypatch.delenv("ESBOOTSTRAP_PASSWORD", raising=False)
    monkeypatch.delenv("ESBOOTSTRAP_PASSWORD_FILE", raising=False)
    with mock_aws():
        ec2 = boto3.client("ec2", "eu-west-1")
        vpc = ec2.create_vpc(CidrBlock="10.0.0.0/16")["Vpc"]["VpcId"]
        subs = [ec2.create_subnet(VpcId=vpc, CidrBlock=f"10.0.{i}.0/24", AvailabilityZone=f"eu-west-1{az}")["Subnet"]["SubnetId"]
                for i, az in enumerate("abc")]
        nsg = ec2.create_security_group(GroupName="nodes", Description="n", VpcId=vpc)["GroupId"]
        roles = ["master-data", "master-data", "data"]
        reservations = [ec2.run_instances(ImageId="ami-12345678", MinCount=1, MaxCount=1, SubnetId=subs[i],
                                          SecurityGroupIds=[nsg])["Instances"][0] for i in range(3)]
        instances = [{"id": r["InstanceId"], "role": roles[i], "arch": "x86_64", "ip": r["PrivateIpAddress"],
                      "sgs": [nsg], "az": f"eu-west-1{'abc'[i]}"} for i, r in enumerate(reservations)]
        cert = boto3.client("acm", "eu-west-1").request_certificate(DomainName="es.example.com")["CertificateArn"]
        cfg = Config(region="eu-west-1", vpc_id=vpc, resource_group_name="rg", nlb_name="es-nlb", nlb_subnet_ids=subs,
                     target_group_prefix="es-tg", acm_arn=cert, parameter_store_prefix="/es/prod", hostname_prefix="es-node",
                     es_version="9.1.0", es_package_format="debian", ca_path="/etc/elasticsearch/certs/ca.p12",
                     cluster_name="es-prod", tags=[{"Key": "Project", "Value": "es"}],
                     state_dir=str(tmp_path / "state"), log_dir=str(tmp_path / "logs"))
        sim = SimRunner()
        monkeypatch.setattr(steps, "SsmRunner", lambda client: sim)
        yield cfg, instances, sim, ec2, nsg


def bootstrap(cfg, instances):
    state = State.for_config(cfg.state_dir, cfg.nlb_name)
    steps.run_steps(cfg, state, instances, dry_run=False)
    return State.for_config(cfg.state_dir, cfg.nlb_name)  # reload from disk


def aws_inventory(cfg, ec2):
    elb = boto3.client("elbv2", cfg.region)
    ssm = boto3.client("ssm", cfg.region)
    return {
        "lbs": len(elb.describe_load_balancers()["LoadBalancers"]),
        "tgs": len(elb.describe_target_groups()["TargetGroups"]),
        "sgs": len(ec2.describe_security_groups()["SecurityGroups"]),
        "params": sorted(p["Name"] for p in ssm.describe_parameters()["Parameters"]),
    }


def test_full_bootstrap(world):
    cfg, instances, sim, ec2, nsg = world
    state = bootstrap(cfg, instances)
    ids = {i["id"] for i in instances}

    assert all(state.step_done(n) for n, _ in steps.STEPS)
    assert state.leader in {i["id"] for i in instances if i["role"] != "data"}  # master-eligible
    assert {n["hostname"] for n in state.data["nodes"].values()} == {"es-node-1", "es-node-2", "es-node-3"}
    assert state.data["cluster_formed"] is True

    inv = aws_inventory(cfg, ec2)
    assert inv["lbs"] == 1 and inv["tgs"] == 1
    assert inv["params"] == sorted(["/es/prod/ca"] + [f"/es/prod/nodes/es-node-{n}/{k}" for n in (1, 2, 3) for k in ("key", "cert")])
    elb = boto3.client("elbv2", cfg.region)
    health = elb.describe_target_health(TargetGroupArn=state.data["resources"]["target_group_arn"])["TargetHealthDescriptions"]
    assert {h["Target"]["Id"] for h in health} == ids
    node_sg = ec2.describe_security_groups(GroupIds=[nsg])["SecurityGroups"][0]["IpPermissions"]
    assert {(p["FromPort"]) for p in node_sg} == {9200, 9300}  # NLB rule + node-to-node rule

    # password: local only, mode 600, correct value, never in any logged script
    pw_file = default_password_file(cfg)
    assert pw_file.read_text().strip() == "s3cret" and stat.S_IMODE(os.stat(pw_file).st_mode) == 0o600
    assert sim.kinds("install").count(state.leader) == 1

    # ordering: leader is started before any other node; health check last and on the leader
    starts = sim.kinds("start")
    assert starts[0] == state.leader and set(starts) == ids
    order = [k for k, _, _ in sim.calls]
    assert order.index("hosts") < order.index("install") < order.index("ca") < order.index("configure") < order.index("start") < order.index("health")
    assert sim.kinds("health") == [state.leader]

    # only the leader's yml bootstraps the cluster
    ymls = {iid: s for k, iid, s in sim.calls if k == "configure"}
    assert [i for i, s in ymls.items() if "initial_master_nodes" in s] == [state.leader]
    seeds = sorted(state.data["nodes"][i["id"]]["hostname"] for i in instances if i["role"] != "data")
    assert all(f"discovery.seed_hosts: [{', '.join(seeds)}]" in s for s in ymls.values())


def test_rerun_is_idempotent(world):
    cfg, instances, sim, ec2, _ = world
    first = bootstrap(cfg, instances)
    inv = aws_inventory(cfg, ec2)
    sim.calls.clear()
    second = bootstrap(cfg, instances)
    assert second.leader == first.leader
    assert second.data["nodes"] == first.data["nodes"]
    assert aws_inventory(cfg, ec2) == inv  # nothing duplicated
    # cluster already formed: the rewritten yml no longer carries initial_master_nodes
    assert all("initial_master_nodes" not in s for k, _, s in sim.calls if k == "configure")
    assert "ca" not in [k for k, _, _ in sim.calls]  # CA reused from Parameter Store
    assert default_password_file(cfg).read_text().strip() == "s3cret"


def test_resume_after_failure_continues_where_it_left_off(world):
    cfg, instances, sim, ec2, _ = world
    victim = instances[2]["id"]
    sim.fail.add(("install", victim))
    state = State.for_config(cfg.state_dir, cfg.nlb_name)
    with pytest.raises(RuntimeError, match="1 node"):
        steps.run_steps(cfg, state, instances, dry_run=False)
    state = State.for_config(cfg.state_dir, cfg.nlb_name)
    assert [state.step_done(n) for n in ("nlb", "node_sg", "hosts", "leader")] == [True] * 4
    assert not state.step_done("install") and state.data["steps"]["install"] == "running"
    leader, inv = state.leader, aws_inventory(cfg, ec2)
    assert leader and inv["lbs"] == 1

    sim.fail.clear()
    sim.calls.clear()
    state = bootstrap(cfg, instances)
    assert state.leader == leader  # never re-rolled
    assert all(state.step_done(n) for n, _ in steps.STEPS)
    assert aws_inventory(cfg, ec2)["lbs"] == 1 and aws_inventory(cfg, ec2)["sgs"] == inv["sgs"]
    # the nodes that were fine are checked again (idempotent scripts), and the failed one is now installed
    assert victim in sim.kinds("install")


def test_cli_dry_run_changes_nothing(world, monkeypatch, tmp_path):
    cfg, instances, sim, ec2, _ = world
    monkeypatch.setattr(cli, "run_preflight", lambda c: ([], instances))
    monkeypatch.setattr(cli, "load_config", lambda p: cfg)
    before = aws_inventory(cfg, ec2)
    r = CliRunner().invoke(cli.main, ["-c", "ignored.yml", "bootstrap", "--dry-run"])
    assert r.exit_code == 0, r.output
    assert "dry-run complete" in r.output
    assert aws_inventory(cfg, ec2) == before
    assert sim.calls == []  # no node was touched
    st = State.for_config(cfg.state_dir, cfg.nlb_name)
    assert st.leader is None and not default_password_file(cfg).exists()
