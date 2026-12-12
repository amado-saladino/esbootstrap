import boto3
import pytest
from moto import mock_aws

from esbootstrap.aws.nodesg import ensure_transport_rules, transport_rule_status
from esbootstrap.preflight import ERROR, OK, WARN, check_node_transport


@pytest.fixture
def ec2(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "x")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "x")
    with mock_aws():
        c = boto3.client("ec2", "eu-west-1")
        c.vpc = c.create_vpc(CidrBlock="10.0.0.0/16")["Vpc"]["VpcId"]
        yield c


def sg(ec2, name):
    return ec2.create_security_group(GroupName=name, Description=name, VpcId=ec2.vpc)["GroupId"]


def test_adds_missing_then_reports_existing(ec2, caplog):
    import logging
    caplog.set_level(logging.INFO, logger="esbootstrap")
    a, b = sg(ec2, "a"), sg(ec2, "b")
    pres, miss = transport_rule_status(ec2, [a, b, a])
    assert pres == [] and len(miss) == 4  # a<-a a<-b b<-a b<-b
    ensure_transport_rules(ec2, [a, b])
    assert transport_rule_status(ec2, [a, b])[1] == []
    caplog.clear()
    ensure_transport_rules(ec2, [a, b])
    assert caplog.text.count("already allows") == 4 and "added" not in caplog.text


def test_single_shared_sg_gets_self_rule(ec2):
    a = sg(ec2, "a")
    ensure_transport_rules(ec2, [a, a])
    perm = ec2.describe_security_groups(GroupIds=[a])["SecurityGroups"][0]["IpPermissions"]
    assert perm[0]["FromPort"] == 9300 and perm[0]["UserIdGroupPairs"][0]["GroupId"] == a


def test_existing_wider_rule_counts(ec2):
    a = sg(ec2, "a")
    ec2.authorize_security_group_ingress(GroupId=a, IpPermissions=[
        {"IpProtocol": "tcp", "FromPort": 9000, "ToPort": 9400, "UserIdGroupPairs": [{"GroupId": a}]}])
    assert transport_rule_status(ec2, [a])[1] == []


def test_dry_run_adds_nothing(ec2):
    a = sg(ec2, "a")
    ensure_transport_rules(ec2, [a], dry_run=True)
    assert transport_rule_status(ec2, [a])[1] == [(a, a)]


def test_preflight_reports(ec2):
    a = sg(ec2, "a")
    r = check_node_transport(ec2, [a])
    assert [x.level for x in r] == [WARN] and "will add" in r[0].message
    ensure_transport_rules(ec2, [a])
    r = check_node_transport(ec2, [a])
    assert [x.level for x in r] == [OK] and "already allow" in r[0].message
    assert check_node_transport(ec2, ["sg-doesnotexist"])[0].level == ERROR
