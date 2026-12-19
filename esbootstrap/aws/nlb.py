"""Idempotent creation of the security group, NLB, target group, listener and targets.

Every ensure_* function is find-or-create by name, so re-running (or resuming)
never duplicates anything. With dry_run=True nothing is created: the function
only logs what it would do and returns None for missing resources.
"""
from __future__ import annotations

import logging

from botocore.exceptions import ClientError

from ..config import Config

log = logging.getLogger("esbootstrap")

ES_PORT = 9200  # NLB -> nodes
LISTENER_PORT = 443
SSL_POLICY = "ELBSecurityPolicy-TLS13-1-2-2021-06"


def sg_name(cfg: Config) -> str:
    return f"{cfg.nlb_name}-sg"


def tg_name(cfg: Config) -> str:
    return f"{cfg.target_group_prefix}-es"


def _tags(cfg: Config, name: str) -> list[dict]:
    return [{"Key": "Name", "Value": name}] + cfg.aws_tags


def _perm(port: int, **kw) -> list[dict]:
    return [{"IpProtocol": "tcp", "FromPort": port, "ToPort": port, **kw}]


def _authorize(fn, **kwargs) -> bool:
    """Call an authorize_* API; a duplicate rule means it is already there."""
    try:
        fn(**kwargs)
        return True
    except ClientError as e:
        if e.response["Error"]["Code"] == "InvalidPermission.Duplicate":
            return False
        raise


def ensure_security_group(ec2, cfg: Config, dry_run: bool = False) -> str | None:
    """NLB SG: ingress 443 from the VPC CIDR; no default egress (node-specific
    egress is added by ensure_node_sg_rules)."""
    name = sg_name(cfg)
    found = ec2.describe_security_groups(Filters=[
        {"Name": "group-name", "Values": [name]}, {"Name": "vpc-id", "Values": [cfg.vpc_id]}
    ])["SecurityGroups"]
    if dry_run and not found:
        log.info("[dry-run] would create security group %s (ingress %d)", name, LISTENER_PORT)
        return None
    if found:
        sg = found[0]["GroupId"]
        log.info("security group %s exists (%s)", name, sg)
    else:
        sg = ec2.create_security_group(
            GroupName=name, Description=f"{cfg.nlb_name} internal NLB", VpcId=cfg.vpc_id,
            TagSpecifications=[{"ResourceType": "security-group", "Tags": _tags(cfg, name)}],
        )["GroupId"]
        log.info("created security group %s (%s)", name, sg)
    if dry_run:
        return sg
    # rules are (re)applied every run so a crash mid-creation is repaired on resume
    cidr = ec2.describe_vpcs(VpcIds=[cfg.vpc_id])["Vpcs"][0]["CidrBlock"]
    _authorize(ec2.authorize_security_group_ingress, GroupId=sg, IpPermissions=_perm(
        LISTENER_PORT, IpRanges=[{"CidrIp": cidr, "Description": "clients inside VPC"}]))
    try:
        ec2.revoke_security_group_egress(GroupId=sg, IpPermissions=[
            {"IpProtocol": "-1", "IpRanges": [{"CidrIp": "0.0.0.0/0"}]}])
    except ClientError as e:
        if e.response["Error"]["Code"] != "InvalidPermission.NotFound":
            raise
    return sg


def ensure_node_sg_rules(ec2, nlb_sg: str | None, node_sgs: list[str], dry_run: bool = False) -> None:
    """Only once the NLB SG exists: NLB SG egress -> node SGs, node SGs ingress <- NLB SG (port 9200)."""
    node_sgs = sorted(set(node_sgs))
    if dry_run or not nlb_sg:
        log.info("[dry-run] would allow %d node SG(s) %s on :%d from NLB SG and add matching NLB egress",
                 len(node_sgs), ", ".join(node_sgs), ES_PORT)
        return
    for node_sg in node_sgs:
        added_out = _authorize(ec2.authorize_security_group_egress, GroupId=nlb_sg, IpPermissions=_perm(
            ES_PORT, UserIdGroupPairs=[{"GroupId": node_sg, "Description": "to Elasticsearch nodes"}]))
        added_in = _authorize(ec2.authorize_security_group_ingress, GroupId=node_sg, IpPermissions=_perm(
            ES_PORT, UserIdGroupPairs=[{"GroupId": nlb_sg, "Description": "from internal NLB"}]))
        log.info("node SG %s: NLB egress %s, node ingress %s", node_sg,
                 "added" if added_out else "present", "added" if added_in else "present")


def ensure_nlb(elb, cfg: Config, sg_id: str | None, dry_run: bool = False) -> dict | None:
    try:
        lb = elb.describe_load_balancers(Names=[cfg.nlb_name])["LoadBalancers"][0]
        if lb["Scheme"] != "internal" or lb["Type"] != "network":
            raise RuntimeError(f"load balancer {cfg.nlb_name} exists but is not an internal NLB")
        log.info("NLB %s exists (%s)", cfg.nlb_name, lb["DNSName"])
        return lb
    except ClientError as e:
        if e.response["Error"]["Code"] != "LoadBalancerNotFound":
            raise
    if dry_run or sg_id is None:
        log.info("[dry-run] would create internal NLB %s in %s", cfg.nlb_name, ", ".join(cfg.nlb_subnet_ids))
        return None
    lb = elb.create_load_balancer(
        Name=cfg.nlb_name, Type="network", Scheme="internal", Subnets=cfg.nlb_subnet_ids,
        SecurityGroups=[sg_id], Tags=_tags(cfg, cfg.nlb_name),
    )["LoadBalancers"][0]
    log.info("created NLB %s (%s)", cfg.nlb_name, lb["DNSName"])
    return lb


def ensure_target_group(elb, cfg: Config, dry_run: bool = False) -> str | None:
    """TLS target group: the NLB re-encrypts to the nodes, which serve HTTPS on 9200."""
    name = tg_name(cfg)
    try:
        arn = elb.describe_target_groups(Names=[name])["TargetGroups"][0]["TargetGroupArn"]
        log.info("target group %s exists", name)
        return arn
    except ClientError as e:
        if e.response["Error"]["Code"] != "TargetGroupNotFound":
            raise
    if dry_run:
        log.info("[dry-run] would create target group %s (TLS:%d)", name, ES_PORT)
        return None
    tg = elb.create_target_group(
        Name=name, Protocol="TLS", Port=ES_PORT, VpcId=cfg.vpc_id, TargetType="instance",
        HealthCheckProtocol="TCP", HealthCheckPort=str(ES_PORT), Tags=_tags(cfg, name),
    )["TargetGroups"][0]
    elb.modify_target_group_attributes(
            TargetGroupArn=tg["TargetGroupArn"],
            Attributes=[{"Key": "preserve_client_ip.enabled", "Value": "false"}],
        )
    log.info("created target group %s", name)
    return tg["TargetGroupArn"]


def ensure_listener(elb, cfg: Config, lb_arn: str | None, tg_arn: str | None, dry_run: bool = False) -> str | None:
    if lb_arn:
        for l in elb.describe_listeners(LoadBalancerArn=lb_arn)["Listeners"]:
            if l["Port"] == LISTENER_PORT:
                actions = [a.get("TargetGroupArn") for a in l["DefaultActions"]]
                if tg_arn and tg_arn not in actions:
                    raise RuntimeError(f"listener :{LISTENER_PORT} exists but forwards elsewhere (drift): {actions}")
                log.info("listener :%d exists", LISTENER_PORT)
                return l["ListenerArn"]
    if dry_run or not (lb_arn and tg_arn):
        log.info("[dry-run] would create TLS listener :%d -> target group (ACM cert)", LISTENER_PORT)
        return None
    arn = elb.create_listener(
        LoadBalancerArn=lb_arn, Protocol="TLS", Port=LISTENER_PORT, SslPolicy=SSL_POLICY,
        Certificates=[{"CertificateArn": cfg.acm_arn}],
        DefaultActions=[{"Type": "forward", "TargetGroupArn": tg_arn}], Tags=_tags(cfg, f"{cfg.nlb_name}-443"),
    )["Listeners"][0]["ListenerArn"]
    log.info("created listener :%d", LISTENER_PORT)
    return arn


def ensure_targets(elb, tg_arn: str | None, instance_ids: list[str], dry_run: bool = False) -> list[str]:
    """Register instances missing from the target group; returns the ids registered."""
    registered = set()
    if tg_arn:
        registered = {d["Target"]["Id"] for d in elb.describe_target_health(TargetGroupArn=tg_arn)["TargetHealthDescriptions"]}
    missing = [i for i in instance_ids if i not in registered]
    if not missing:
        log.info("all %d instance(s) already registered", len(instance_ids))
        return []
    if dry_run or not tg_arn:
        log.info("[dry-run] would register %s", ", ".join(missing))
        return []
    elb.register_targets(TargetGroupArn=tg_arn, Targets=[{"Id": i, "Port": ES_PORT} for i in missing])
    log.info("registered %s", ", ".join(missing))
    return missing
