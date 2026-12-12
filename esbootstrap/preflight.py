"""Preflight checks. Each check yields Results; errors block bootstrap."""
from __future__ import annotations

import logging
import urllib.error
import urllib.request
from collections import defaultdict
from dataclasses import dataclass

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from .aws.nodesg import TRANSPORT_PORT, transport_rule_status
from .config import VALID_ROLES, Config

log = logging.getLogger("esbootstrap")
OK, WARN, ERROR = "ok", "warn", "error"


@dataclass
class Result:
    level: str
    check: str
    message: str


def es_package_url(version: str, fmt: str, arch: str) -> str:
    if fmt == "debian":
        suffix = {"x86_64": "amd64", "arm64": "arm64"}[arch] + ".deb"
    else:
        suffix = {"x86_64": "x86_64", "arm64": "aarch64"}[arch] + ".rpm"
    return f"https://artifacts.elastic.co/downloads/elasticsearch/elasticsearch-{version}-{suffix}"


def url_exists(url: str) -> bool:
    req = urllib.request.Request(url, method="HEAD")
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status == 200
    except urllib.error.HTTPError:
        return False


def group_instance_ids(session, name: str) -> list[str]:
    rg = session.client("resource-groups")
    ids: list[str] = []
    for page in rg.get_paginator("list_group_resources").paginate(Group=name):
        for r in page["ResourceIdentifiers"]:
            if r["ResourceType"] == "AWS::EC2::Instance":
                ids.append(r["ResourceArn"].split("/")[-1])
    return ids


def _normalise(reservations: list[dict]) -> list[dict]:
    out = []
    for r in reservations:
        for i in r["Instances"]:
            tags = {t["Key"]: t["Value"] for t in i.get("Tags", [])}
            out.append({
                "id": i["InstanceId"], "az": i["Placement"]["AvailabilityZone"],
                "state": i["State"]["Name"], "vpc": i.get("VpcId"),
                "arch": i.get("Architecture", "x86_64"), "role": tags.get("Role"),
                "ip": i.get("PrivateIpAddress"),
                "sgs": [g["GroupId"] for g in i.get("SecurityGroups", [])],
            })
    return out


def discover_instances(session, ec2, cfg: Config) -> tuple[list[dict], list[Result]]:
    """Instances from the resource group. If the group cannot be read (e.g. an SCP denies
    resource-groups:ListGroupResources) fall back, with a warning, to every non-terminated
    instance in the VPC that has a Role tag. Fails only if neither works or nothing is found."""
    name = cfg.resource_group_name
    try:
        ids = group_instance_ids(session, name)
    except (ClientError, BotoCoreError) as e:
        group_error = e
    else:
        if not ids:
            return [], [Result(ERROR, "resource-group", f"group '{name}' has no EC2 instances")]
        try:
            instances = _normalise(ec2.describe_instances(InstanceIds=ids)["Reservations"])
        except ClientError as e:
            return [], [Result(ERROR, "resource-group", f"cannot describe the instances of '{name}': {e}")]
        return instances, [Result(OK, "resource-group", f"{len(ids)} EC2 instance(s) in '{name}'")]

    results = [Result(WARN, "resource-group",
                      f"cannot read group '{name}' ({_reason(group_error)}); "
                      f"falling back to instances with a Role tag in {cfg.vpc_id}")]
    try:
        reservations = []
        for page in ec2.get_paginator("describe_instances").paginate(Filters=[
                {"Name": "tag-key", "Values": ["Role"]},
                {"Name": "vpc-id", "Values": [cfg.vpc_id]},
                {"Name": "instance-state-name", "Values": ["pending", "running", "stopping", "stopped"]}]):
            reservations.extend(page["Reservations"])
    except (ClientError, BotoCoreError) as e:
        results.append(Result(ERROR, "role-discovery",
                              f"cannot read the resource group ({_reason(group_error)}) and cannot list instances "
                              f"by Role tag ({_reason(e)})"))
        return [], results
    instances = _normalise(reservations)
    if not instances:
        results.append(Result(ERROR, "role-discovery", f"no instances with a Role tag found in {cfg.vpc_id}"))
        return [], results
    results.append(Result(WARN, "role-discovery",
                          f"{len(instances)} instance(s) found by Role tag (not by resource group) - make sure these "
                          f"are exactly the cluster nodes: {', '.join(sorted(i['id'] for i in instances))}"))
    return instances, results


def _reason(e: Exception) -> str:
    if isinstance(e, ClientError):
        return e.response["Error"]["Code"]
    return type(e).__name__


def check_node_transport(ec2, node_sgs: list[str]) -> list[Result]:
    """Read-only: report whether nodes can already reach each other on 9300.
    Missing rules are a warning because bootstrap adds them."""
    try:
        present, missing = transport_rule_status(ec2, node_sgs)
    except ClientError as e:
        return [Result(ERROR, "node-sg-transport", f"cannot read node security groups: {e}")]
    out = []
    if present and not missing:
        out.append(Result(OK, "node-sg-transport", f"node security groups already allow {TRANSPORT_PORT} between nodes"))
    for target, source in missing:
        out.append(Result(WARN, "node-sg-transport",
                          f"{target} does not allow {TRANSPORT_PORT} from {source}; bootstrap will add it"))
    if present and missing:
        out.append(Result(OK, "node-sg-transport", f"{len(present)} of {len(present) + len(missing)} node SG rule(s) for {TRANSPORT_PORT} already exist"))
    return out


def run_preflight(cfg: Config) -> tuple[list[Result], list[dict]]:
    """Returns (results, instances). Instances are normalised dicts."""
    res: list[Result] = []
    add = lambda lvl, chk, msg: res.append(Result(lvl, chk, msg))
    instances: list[dict] = []

    session = boto3.Session(region_name=cfg.region)
    try:
        ident = session.client("sts").get_caller_identity()
        add(OK, "credentials", f"authenticated as {ident['Arn']}")
    except (BotoCoreError, ClientError) as e:
        add(ERROR, "credentials", f"AWS credentials unusable: {e}")
        return res, instances

    ec2 = session.client("ec2")

    # --- resource group (fallback: Role tag) & instances
    found, found_res = discover_instances(session, ec2, cfg)
    instances.extend(found)
    res.extend(found_res)

    # --- per-instance checks
    for i in instances:
        if i["state"] != "running":
            add(ERROR, "instance-state", f"{i['id']} is {i['state']}, expected running")
        if i["vpc"] != cfg.vpc_id:
            add(ERROR, "instance-vpc", f"{i['id']} is in {i['vpc']}, expected {cfg.vpc_id}")
        if not i["ip"]:
            add(ERROR, "instance-ip", f"{i['id']} has no private IP")
        if not i["sgs"]:
            add(ERROR, "instance-sg", f"{i['id']} has no security group")
        if i["role"] not in VALID_ROLES:
            add(ERROR, "role-tag", f"{i['id']} Role tag is {i['role']!r}; valid: {', '.join(VALID_ROLES)}")
    if instances and not any(i["role"] in ("master", "master-data") for i in instances):
        add(ERROR, "role-tag", "no master-eligible node (Role master or master-data)")
    if instances and not any(x.check in ("role-tag", "instance-state", "instance-vpc") and x.level == ERROR for x in res):
        add(OK, "instances", "all instances running, in VPC, with valid Role tag")

    # --- AZ spread
    by_az = defaultdict(list)
    for i in instances:
        by_az[i["az"]].append(i["id"])
    for az, members in by_az.items():
        if len(members) >= 2:
            add(WARN, "az-spread", f"{len(members)} instances share {az}: {', '.join(members)}")

    # --- SSM reachability
    if instances:
        ssm = session.client("ssm")
        online = set()
        ids = [i["id"] for i in instances]
        for page in ssm.get_paginator("describe_instance_information").paginate(
                Filters=[{"Key": "InstanceIds", "Values": ids}]):
            online |= {x["InstanceId"] for x in page["InstanceInformationList"] if x["PingStatus"] == "Online"}
        missing = [x for x in ids if x not in online]
        if missing:
            add(ERROR, "ssm", f"not SSM-online: {', '.join(missing)}")
        else:
            add(OK, "ssm", "all instances are SSM-online")

    # --- node-to-node transport port
    if instances:
        res.extend(check_node_transport(ec2, [g for i in instances for g in i["sgs"]]))

    # --- subnets
    try:
        subs = ec2.describe_subnets(SubnetIds=cfg.nlb_subnet_ids)["Subnets"]
        bad = [s["SubnetId"] for s in subs if s["VpcId"] != cfg.vpc_id]
        if bad:
            add(ERROR, "nlb-subnets", f"subnets not in {cfg.vpc_id}: {', '.join(bad)}")
        else:
            add(OK, "nlb-subnets", f"{len(subs)} subnet(s) valid")
        sub_az = defaultdict(list)
        for s in subs:
            sub_az[s["AvailabilityZone"]].append(s["SubnetId"])
        for az, members in sub_az.items():
            if len(members) >= 2:
                add(WARN, "nlb-subnet-az", f"{len(members)} NLB subnets share {az}: {', '.join(members)}")
    except ClientError as e:
        add(ERROR, "nlb-subnets", f"cannot describe subnets: {e}")

    # --- ACM
    try:
        session.client("acm").describe_certificate(CertificateArn=cfg.acm_arn)
        add(OK, "acm", "certificate found")
    except ClientError as e:
        add(ERROR, "acm", f"cannot read ACM certificate: {e}")

    # --- ES version
    archs = sorted({i["arch"] for i in instances}) or ["x86_64"]
    for arch in archs:
        url = es_package_url(cfg.es_version, cfg.es_package_format, arch)
        if url_exists(url):
            add(OK, "es-version", f"{cfg.es_version} available for {arch}: {url}")
        else:
            add(ERROR, "es-version", f"package not found on elastic.co: {url}")

    return res, instances
