import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from esbootstrap.config import Config
from esbootstrap.preflight import ERROR, OK, WARN, discover_instances


def denied():
    return ClientError({"Error": {"Code": "AccessDeniedException", "Message": "SCP"}}, "ListGroupResources")


class RG:
    """resource-groups client double"""
    def __init__(self, ids=None, error=None):
        self.ids, self.error = ids, error

    def get_paginator(self, _):
        outer = self

        class P:
            def paginate(self, Group):
                if outer.error:
                    raise outer.error
                yield {"ResourceIdentifiers": [{"ResourceType": "AWS::EC2::Instance",
                                                "ResourceArn": f"arn:aws:ec2:r:1:instance/{i}"} for i in outer.ids]}
        return P()


class Session:
    def __init__(self, rg, ec2):
        self.rg, self.ec2 = rg, ec2

    def client(self, name):
        return self.rg if name == "resource-groups" else self.ec2


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "x")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "x")
    with mock_aws():
        ec2 = boto3.client("ec2", "eu-west-1")
        vpc = ec2.create_vpc(CidrBlock="10.0.0.0/16")["Vpc"]["VpcId"]
        other = ec2.create_vpc(CidrBlock="10.1.0.0/16")["Vpc"]["VpcId"]
        sub = ec2.create_subnet(VpcId=vpc, CidrBlock="10.0.0.0/24")["Subnet"]["SubnetId"]
        osub = ec2.create_subnet(VpcId=other, CidrBlock="10.1.0.0/24")["Subnet"]["SubnetId"]

        def launch(subnet, role=None, n=1):
            tags = [{"ResourceType": "instance", "Tags": [{"Key": "Role", "Value": role}]}] if role else []
            return [i["InstanceId"] for i in ec2.run_instances(ImageId="ami-12345678", MinCount=n, MaxCount=n,
                                                               SubnetId=subnet, TagSpecifications=tags)["Instances"]]
        mine = launch(sub, "master-data", 2)
        launch(sub)                    # no Role tag: must be ignored by the fallback
        launch(osub, "data")           # other VPC: must be ignored
        gone = launch(sub, "data")
        ec2.terminate_instances(InstanceIds=gone)
        cfg = Config(region="eu-west-1", vpc_id=vpc, resource_group_name="rg", nlb_name="n", nlb_subnet_ids=[],
                     target_group_prefix="t", acm_arn="a", parameter_store_prefix="/p", hostname_prefix="es-node",
                     es_version="9.1.0", es_package_format="debian", ca_path="/ca")
        yield cfg, ec2, mine


def test_group_readable_no_fallback(env):
    cfg, ec2, mine = env
    inst, res = discover_instances(Session(RG(ids=mine), ec2), ec2, cfg)
    assert {i["id"] for i in inst} == set(mine)
    assert [r.level for r in res] == [OK]


def test_group_denied_falls_back_with_warning(env):
    cfg, ec2, mine = env
    inst, res = discover_instances(Session(RG(error=denied()), ec2), ec2, cfg)
    assert {i["id"] for i in inst} == set(mine)  # only Role-tagged, in this VPC, not terminated
    assert [r.level for r in res] == [WARN, WARN]
    assert "AccessDeniedException" in res[0].message and all(i in res[1].message for i in mine)
    assert not any(r.level == ERROR for r in res)


def test_both_fail_is_error(env):
    cfg, ec2, _ = env

    class BrokenEC2:
        def get_paginator(self, _):
            raise ClientError({"Error": {"Code": "UnauthorizedOperation", "Message": "no"}}, "DescribeInstances")

    inst, res = discover_instances(Session(RG(error=denied()), ec2), BrokenEC2(), cfg)
    assert inst == [] and res[-1].level == ERROR
    assert "AccessDeniedException" in res[-1].message and "UnauthorizedOperation" in res[-1].message


def test_fallback_finds_nothing_is_error(env):
    cfg, ec2, _ = env
    cfg.vpc_id = ec2.create_vpc(CidrBlock="10.9.0.0/16")["Vpc"]["VpcId"]  # empty VPC
    inst, res = discover_instances(Session(RG(error=denied()), ec2), ec2, cfg)
    assert inst == [] and res[-1].level == ERROR and "no instances with a Role tag" in res[-1].message


def test_empty_group_is_still_an_error(env):
    cfg, ec2, _ = env
    inst, res = discover_instances(Session(RG(ids=[]), ec2), ec2, cfg)
    assert inst == [] and res[0].level == ERROR  # readable but empty: no silent fallback
