"""Ordered, resumable bootstrap steps. State file records progress and resource ids."""
from __future__ import annotations

import logging
import random

import boto3

from .aws import nlb
from .aws.nodesg import ensure_transport_rules
from .config import Config, MASTER_ELIGIBLE
from .nodes.hosts import apply_hosts, assign_hostnames
from .nodes.certs import ensure_node_certs
from .nodes.configure import configure_nodes, form_cluster
from .nodes.install import install_elasticsearch
from .nodes.remote import SsmRunner
from .secrets import load_password
from .state import State

log = logging.getLogger("esbootstrap")


def _check_drift(state: State, key: str, current: str | None) -> None:
    recorded = state.data["resources"].get(key)
    if recorded and current != recorded:
        log.warning("DRIFT: %s recorded as %s but AWS has %s", key, recorded, current)


def step_nlb(cfg: Config, state: State, instances: list[dict], dry_run: bool) -> None:
    instance_ids = [i["id"] for i in instances]
    session = boto3.Session(region_name=cfg.region)
    ec2, elb = session.client("ec2"), session.client("elbv2")

    sg = nlb.ensure_security_group(ec2, cfg, dry_run)
    lb = nlb.ensure_nlb(elb, cfg, sg, dry_run)
    nlb.ensure_node_sg_rules(ec2, sg, [g for i in instances for g in i["sgs"]], dry_run)
    lb_arn = lb["LoadBalancerArn"] if lb else None
    tg = nlb.ensure_target_group(elb, cfg, dry_run)
    lst = nlb.ensure_listener(elb, cfg, lb_arn, tg, dry_run)
    nlb.ensure_targets(elb, tg, instance_ids, dry_run)

    if dry_run:
        return
    for key, val in (("security_group", sg), ("nlb_arn", lb_arn), ("target_group_arn", tg), ("listener_arn", lst)):
        _check_drift(state, key, val)
        state.set_resource(key, val)
    if lb:
        state.set_resource("nlb_dns", lb["DNSName"])


def step_node_sg(cfg: Config, state: State, instances: list[dict], dry_run: bool) -> None:
    ec2 = boto3.Session(region_name=cfg.region).client("ec2")
    ensure_transport_rules(ec2, [g for i in instances for g in i["sgs"]], dry_run)


def step_hosts(cfg: Config, state: State, instances: list[dict], dry_run: bool) -> None:
    names = assign_hostnames(cfg, state, [i["id"] for i in instances], persist=not dry_run)
    for iid, host in names.items():
        log.info("hostname %s -> %s", iid, host)
    runner = SsmRunner(boto3.Session(region_name=cfg.region).client("ssm"))
    apply_hosts(runner, instances, names, dry_run)


def step_leader(cfg: Config, state: State, instances: list[dict], dry_run: bool) -> None:
    """Pick the leader once, among master-eligible nodes; the choice is final."""
    if state.leader:
        log.info("leader (from state): %s", state.leader)
        return
    candidates = sorted(i["id"] for i in instances if i["role"] in MASTER_ELIGIBLE)
    if dry_run:
        log.info("[dry-run] would pick the leader randomly from %s", ", ".join(candidates))
        return
    state.set_leader(random.choice(candidates))
    log.info("leader chosen: %s", state.leader)


def step_install(cfg: Config, state: State, instances: list[dict], dry_run: bool) -> None:
    runner = SsmRunner(boto3.Session(region_name=cfg.region).client("ssm"))
    install_elasticsearch(runner, cfg, instances, state.leader, dry_run)
    if not dry_run:
        for i in instances:
            state.data["nodes"].setdefault(i["id"], {})["es_version"] = cfg.es_version
        state.save()


def step_certs(cfg: Config, state: State, instances: list[dict], dry_run: bool) -> None:
    session = boto3.Session(region_name=cfg.region)
    names = assign_hostnames(cfg, state, [i["id"] for i in instances], persist=not dry_run)
    ensure_node_certs(SsmRunner(session.client("ssm")), session.client("ssm"), cfg, instances, names,
                      state.leader, dry_run)
    if not dry_run:
        for i in instances:
            state.data["nodes"][i["id"]]["cert"] = "done"
        state.save()


def _names(cfg, state, instances, dry_run):
    return assign_hostnames(cfg, state, [i["id"] for i in instances], persist=not dry_run)


def _leader(state, instances):
    """The chosen leader; in a dry-run before one exists, a placeholder candidate for display."""
    return state.leader or sorted(i["id"] for i in instances if i["role"] in MASTER_ELIGIBLE)[0]


def step_configure(cfg: Config, state: State, instances: list[dict], dry_run: bool) -> None:
    runner = SsmRunner(boto3.Session(region_name=cfg.region).client("ssm"))
    configure_nodes(runner, cfg, instances, _names(cfg, state, instances, dry_run), _leader(state, instances),
                    bool(state.data.get("cluster_formed")), dry_run)


def step_cluster(cfg: Config, state: State, instances: list[dict], dry_run: bool) -> None:
    runner = SsmRunner(boto3.Session(region_name=cfg.region).client("ssm"))
    password = None
    if not dry_run:
        try:
            password, src = load_password(cfg)
        except FileNotFoundError as e:
            raise RuntimeError(f"{e}. It is needed to check the cluster; if the leader was installed earlier, "
                               "reset it with elasticsearch-reset-password and save it there")
        log.info("using elastic password from %s", src)
    form_cluster(runner, cfg, instances, _names(cfg, state, instances, dry_run), _leader(state, instances), password, dry_run)
    if not dry_run:
        state.data["cluster_formed"] = True
        state.save()


STEPS = [("nlb", step_nlb), ("node_sg", step_node_sg), ("hosts", step_hosts), ("leader", step_leader), ("install", step_install),
         ("certs", step_certs), ("configure", step_configure), ("cluster", step_cluster)]


def run_steps(cfg: Config, state: State, instances: list[dict], dry_run: bool) -> None:
    for name, fn in STEPS:
        log.info("=== step: %s%s ===", name, " (dry-run)" if dry_run else "")
        if not dry_run:
            state.mark_step(name, "running")
        fn(cfg, state, instances, dry_run)  # idempotent: verifies real resources every run
        if not dry_run:
            state.mark_step(name, "done")
