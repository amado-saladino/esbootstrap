"""Node-to-node transport rule: every node security group must accept TCP 9300 from
every node security group (itself included)."""
from __future__ import annotations

import logging

from .nlb import _authorize, _perm

log = logging.getLogger("esbootstrap")
TRANSPORT_PORT = 9300


def _allows(perm: dict, source_sg: str) -> bool:
    if perm.get("IpProtocol") not in ("tcp", "-1"):
        return False
    if perm["IpProtocol"] == "tcp" and not (perm["FromPort"] <= TRANSPORT_PORT <= perm["ToPort"]):
        return False
    return any(p["GroupId"] == source_sg for p in perm.get("UserIdGroupPairs", []))


def transport_rule_status(ec2, node_sgs: list[str]) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Returns (present, missing) lists of (target_sg, source_sg) pairs."""
    sgs = sorted(set(node_sgs))
    present, missing = [], []
    if not sgs:
        return present, missing
    for sg in ec2.describe_security_groups(GroupIds=sgs)["SecurityGroups"]:
        for source in sgs:
            ok = any(_allows(p, source) for p in sg["IpPermissions"])
            (present if ok else missing).append((sg["GroupId"], source))
    return present, missing


def ensure_transport_rules(ec2, node_sgs: list[str], dry_run: bool = False) -> None:
    present, missing = transport_rule_status(ec2, node_sgs)
    for target, source in present:
        log.info("node SG %s already allows %d from %s", target, TRANSPORT_PORT, source)
    for target, source in missing:
        if dry_run:
            log.info("[dry-run] would allow %d on %s from %s", TRANSPORT_PORT, target, source)
            continue
        _authorize(ec2.authorize_security_group_ingress, GroupId=target, IpPermissions=_perm(
            TRANSPORT_PORT, UserIdGroupPairs=[{"GroupId": source, "Description": "Elasticsearch transport between nodes"}]))
        log.info("node SG %s: added %d from %s", target, TRANSPORT_PORT, source)
