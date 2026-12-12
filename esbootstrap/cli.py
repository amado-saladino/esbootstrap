from __future__ import annotations

import logging
import sys

import click

from .config import ConfigError, load_config
from .logging_setup import setup_logging
from .preflight import ERROR, run_preflight
from .cluster import QueryError, es_get
from .state import State
from .steps import run_steps

log = logging.getLogger("esbootstrap")


@click.group()
@click.option("-c", "--config", "config_path", required=True, type=click.Path(), help="YAML config file")
@click.pass_context
def main(ctx, config_path):
    """Bootstrap an Elasticsearch cluster on existing EC2 instances."""
    try:
        ctx.obj = load_config(config_path)
    except ConfigError as e:
        raise click.ClickException(str(e))


@main.command()
@click.pass_obj
def preflight(cfg):
    """Run all preflight checks."""
    logfile = setup_logging(cfg.log_dir, "preflight")
    log.info("log file: %s", logfile)
    results, _ = run_preflight(cfg)
    for r in results:
        lvl = {"ok": logging.INFO, "warn": logging.WARNING, "error": logging.ERROR}[r.level]
        log.log(lvl, "[%s] %s", r.check, r.message)
    errors = sum(r.level == ERROR for r in results)
    if errors:
        log.error("preflight FAILED with %d error(s)", errors)
        sys.exit(1)
    log.info("preflight passed")


@main.command()
@click.option("--dry-run", is_flag=True, help="Only report what would be created; change nothing")
@click.pass_obj
def bootstrap(cfg, dry_run):
    """Run preflight, then all (resumable) bootstrap steps."""
    logfile = setup_logging(cfg.log_dir, "bootstrap")
    log.info("log file: %s", logfile)
    results, instances = run_preflight(cfg)
    for r in results:
        lvl = {"ok": logging.INFO, "warn": logging.WARNING, "error": logging.ERROR}[r.level]
        log.log(lvl, "[%s] %s", r.check, r.message)
    if any(r.level == ERROR for r in results):
        log.error("preflight failed; aborting")
        sys.exit(1)
    state = State.for_config(cfg.state_dir, cfg.nlb_name)
    run_steps(cfg, state, instances, dry_run)
    log.info("bootstrap %s", "dry-run complete" if dry_run else "complete")


_via = click.option("--via", type=click.Choice(["auto", "nlb", "ssm"]), default="auto", show_default=True,
                    help="auto: NLB if reachable from here, else SSM on the leader")
_url = click.option("--url", help="NLB base URL override, e.g. https://es.example.com")
_insecure = click.option("--insecure", is_flag=True, help="Do not verify the NLB TLS certificate")


def _state(cfg) -> State:
    return State.for_config(cfg.state_dir, cfg.nlb_name)


@main.command()
@_via
@_url
@_insecure
@click.pass_obj
def health(cfg, via, url, insecure):
    """Cluster health. Exit code: 0 green, 1 yellow, 2 red, 3 unreachable."""
    try:
        h, how = es_get(cfg, _state(cfg), "/_cluster/health", via, url, insecure)
    except QueryError as e:
        click.echo(f"unreachable: {e}", err=True)
        sys.exit(3)
    click.echo(f"cluster {h['cluster_name']}: {h['status'].upper()}  nodes={h['number_of_nodes']} "
               f"data_nodes={h['number_of_data_nodes']} active_shards={h['active_shards']} "
               f"unassigned={h['unassigned_shards']}  (via {how})")
    sys.exit({"green": 0, "yellow": 1}.get(h["status"], 2))


@main.command()
@_via
@_url
@_insecure
@click.pass_obj
def status(cfg, via, url, insecure):
    """Node table, versions and differences from the local state file."""
    st = _state(cfg)
    try:
        nodes, how = es_get(cfg, st, "/_cat/nodes?format=json&h=name,ip,node.role,master,heap.percent,version", via, url, insecure)
        h, _ = es_get(cfg, st, "/_cluster/health", via, url, insecure)
    except QueryError as e:
        click.echo(f"unreachable: {e}", err=True)
        sys.exit(3)
    click.echo(f"cluster {h['cluster_name']}: {h['status'].upper()} (via {how})")
    click.echo(f"{'NAME':<18}{'IP':<16}{'ROLES':<10}{'MASTER':<7}{'HEAP%':<7}VERSION")
    for n in sorted(nodes, key=lambda x: x["name"]):
        click.echo(f"{n['name']:<18}{n['ip']:<16}{n['node.role']:<10}{n['master']:<7}{n['heap.percent']:<7}{n['version']}")
    expected = {v["hostname"] for v in st.data["nodes"].values() if "hostname" in v}
    missing = sorted(expected - {n["name"] for n in nodes})
    leader = st.data["nodes"].get(st.leader or "", {}).get("hostname")
    click.echo(f"leader (state file): {leader}")
    if missing:
        click.echo(f"MISSING from cluster: {', '.join(missing)}", err=True)
        sys.exit(2)


if __name__ == "__main__":
    main()
