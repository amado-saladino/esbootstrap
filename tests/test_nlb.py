import boto3
import pytest
from moto import mock_aws

from esbootstrap.aws import nlb
from esbootstrap.config import Config


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "x")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "x")
    with mock_aws():
        ec2 = boto3.client("ec2", "eu-west-1")
        vpc = ec2.create_vpc(CidrBlock="10.0.0.0/16")["Vpc"]["VpcId"]
        subs = [ec2.create_subnet(VpcId=vpc, CidrBlock=f"10.0.{i}.0/24", AvailabilityZone=f"eu-west-1{az}")["Subnet"]["SubnetId"]
                for i, az in enumerate("ab")]
        acm = boto3.client("acm", "eu-west-1")
        cert = acm.request_certificate(DomainName="es.example.com")["CertificateArn"]
        cfg = Config(region="eu-west-1", vpc_id=vpc, resource_group_name="rg", nlb_name="es-nlb", nlb_subnet_ids=subs,
                     target_group_prefix="es-tg", acm_arn=cert,
                     parameter_store_prefix="/es", hostname_prefix="es-node", es_version="8.15.3",
                     es_package_format="debian", ca_path="/ca.p12", tags=[{"Key": "Project", "Value": "es"}])
        yield cfg, ec2, boto3.client("elbv2", "eu-west-1")


def build(cfg, ec2, elb, ids, dry=False):
    sg = nlb.ensure_security_group(ec2, cfg, dry)
    lb = nlb.ensure_nlb(elb, cfg, sg, dry)
    node_sgs = [g for r in (ec2.describe_instances(InstanceIds=ids)["Reservations"] if ids and not dry else []) for i in r["Instances"] for g in [x["GroupId"] for x in i["SecurityGroups"]]]
    nlb.ensure_node_sg_rules(ec2, sg, node_sgs, dry)
    tg = nlb.ensure_target_group(elb, cfg, dry)
    ls = nlb.ensure_listener(elb, cfg, lb and lb["LoadBalancerArn"], tg, dry)
    nlb.ensure_targets(elb, tg, ids, dry)
    return sg, lb, tg, ls


def test_dry_run_creates_nothing(env):
    cfg, ec2, elb = env
    assert build(cfg, ec2, elb, ["i-1"], dry=True) == (None, None, None, None)
    assert elb.describe_load_balancers()["LoadBalancers"] == []
    assert not ec2.describe_security_groups(Filters=[{"Name": "group-name", "Values": ["es-nlb-sg"]}])["SecurityGroups"]


def test_create_and_idempotent(env):
    cfg, ec2, elb = env
    nsg = ec2.create_security_group(GroupName="nodes", Description="n", VpcId=cfg.vpc_id)["GroupId"]
    inst = ec2.run_instances(ImageId="ami-12345678", MinCount=2, MaxCount=2, SubnetId=cfg.nlb_subnet_ids[0],
                             SecurityGroupIds=[nsg])["Instances"]
    ids = [i["InstanceId"] for i in inst]
    first = build(cfg, ec2, elb, ids)
    second = build(cfg, ec2, elb, ids)
    assert first[0] == second[0] and first[2] == second[2] and first[3] == second[3]
    assert len(elb.describe_load_balancers()["LoadBalancers"]) == 1
    lb = first[1]
    assert lb["Scheme"] == "internal" and lb["Type"] == "network"
    health = elb.describe_target_health(TargetGroupArn=first[2])["TargetHealthDescriptions"]
    assert {h["Target"]["Id"] for h in health} == set(ids)
    sg = ec2.describe_security_groups(GroupIds=[first[0]])["SecurityGroups"][0]
    assert sg["IpPermissions"][0]["FromPort"] == 443
    node_sg = ec2.describe_instances(InstanceIds=ids)["Reservations"][0]["Instances"][0]["SecurityGroups"][0]["GroupId"]
    egress = sg["IpPermissionsEgress"]
    assert [p["FromPort"] for p in egress] == [9200]
    assert egress[0]["UserIdGroupPairs"][0]["GroupId"] == node_sg and not egress[0]["IpRanges"]
    node = ec2.describe_security_groups(GroupIds=[node_sg])["SecurityGroups"][0]
    assert any(p.get("FromPort") == 9200 and p["UserIdGroupPairs"][0]["GroupId"] == first[0] for p in node["IpPermissions"])


def test_listener_drift_detected(env):
    cfg, ec2, elb = env
    sg, lb, tg, ls = build(cfg, ec2, elb, [])
    other = elb.create_target_group(Name="other", Protocol="TLS", Port=1, VpcId=cfg.vpc_id)["TargetGroups"][0]["TargetGroupArn"]
    with pytest.raises(RuntimeError, match="drift"):
        nlb.ensure_listener(elb, cfg, lb["LoadBalancerArn"], other)
