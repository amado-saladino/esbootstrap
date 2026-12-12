"""Query the running cluster: through the NLB when reachable, else via SSM on the leader."""
from __future__ import annotations

import base64
import json
import logging
import socket
import ssl
import urllib.error
import urllib.request

import boto3

from .config import Config
from .nodes.configure import curl_script
from .nodes.remote import SsmRunner, run_checked
from .secrets import load_password
from .state import State

log = logging.getLogger("esbootstrap")


class QueryError(Exception):
    pass


def http_get(url: str, password: str, insecure: bool = False, timeout: int = 10):
    req = urllib.request.Request(url, headers={
        "Authorization": "Basic " + base64.b64encode(f"elastic:{password}".encode()).decode()})
    ctx = None
    if url.startswith("https"):
        ctx = ssl.create_default_context()
        if insecure:
            ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
        return json.loads(r.read())


def nlb_base_url(cfg: Config, state: State) -> str:
    dns = state.data["resources"].get("nlb_dns")
    if not dns:
        lb = boto3.Session(region_name=cfg.region).client("elbv2").describe_load_balancers(Names=[cfg.nlb_name])
        dns = lb["LoadBalancers"][0]["DNSName"]
    return f"https://{dns}"


def es_get(cfg: Config, state: State, path: str, via: str = "auto", url: str | None = None,
           insecure: bool = False, runner=None) -> tuple[object, str]:
    """Returns (parsed JSON, 'nlb' | 'ssm'). via: auto tries the NLB first, then SSM."""
    try:
        password, _ = load_password(cfg)
    except FileNotFoundError as e:
        raise QueryError(str(e))
    if via in ("auto", "nlb"):
        try:
            return http_get((url or nlb_base_url(cfg, state)) + path, password, insecure), "nlb"
        except urllib.error.HTTPError as e:
            if e.code == 401:
                raise QueryError("authentication failed: wrong elastic password")
            err = f"HTTP {e.code}"
        except (urllib.error.URLError, ssl.SSLError, socket.timeout, OSError, ValueError, KeyError, IndexError) as e:
            err = str(getattr(e, "reason", e))
        if via == "nlb":
            raise QueryError(f"NLB not usable: {err}")
        log.warning("NLB not reachable from here (%s); using SSM on the leader", err)
    leader = state.leader
    if not leader:
        raise QueryError("no leader in the state file; run bootstrap first")
    host = state.data["nodes"][leader]["hostname"]
    runner = runner or SsmRunner(boto3.Session(region_name=cfg.region).client("ssm"))
    out = run_checked(runner, leader, curl_script(host, password, path), sensitive=True).stdout
    try:
        return json.loads(out), "ssm"
    except ValueError:
        raise QueryError("unexpected answer from the leader (wrong password or node down?): " + out.strip()[:200])
