"""elasticsearch.yml, service start and cluster formation."""
from __future__ import annotations

import json
import logging
import re
import shlex

from ..config import Config
from .remote import Runner, run_checked, run_parallel

log = logging.getLogger("esbootstrap")

CONF_DIR = "/etc/elasticsearch"
KEYSTORE_BIN = "/usr/share/elasticsearch/bin/elasticsearch-keystore"
CERT_DIR = "/etc/elasticsearch/certs"
ROLES = {"master": ["master"], "data": ["data"], "master-data": ["master", "data"]}
# Written by the package's security auto-configuration for ITS keystores. Our PKCS#12
# files have no password, so a leftover secure_password would break them.
AUTOCONFIG_KEYSTORE_SETTINGS = (
    "xpack.security.transport.ssl.keystore.secure_password",
    "xpack.security.transport.ssl.truststore.secure_password",
    "xpack.security.http.ssl.keystore.secure_password",
)  # 'autoconfiguration.password_hash' is deliberately kept: it is the elastic password


def render_yml(cfg: Config, hostname: str, role: str, seed_hosts: list[str], leader_host: str,
               bootstrap: bool, cert_dir: str = CERT_DIR) -> str:
    """bootstrap=True (leader, cluster not formed yet) adds cluster.initial_master_nodes."""
    p12 = f"{cert_dir}/{hostname}.p12"
    lines = [
        "# Managed by esbootstrap",
        f"cluster.name: {cfg.cluster_name}",
        f"node.name: {hostname}",
        f"node.roles: [{', '.join(ROLES[role])}]",
        "path.data: /var/lib/elasticsearch",
        "path.logs: /var/log/elasticsearch",
        "network.host: [_local_, _site_]",
        f"discovery.seed_hosts: [{', '.join(seed_hosts)}]",
    ]
    if bootstrap and hostname == leader_host:
        lines.append(f"cluster.initial_master_nodes: [{leader_host}]")
    lines += [
        "xpack.security.enabled: true",
        "xpack.security.transport.ssl.enabled: true",
        # Certs intentionally omit IP SANs (hostname only), while transport connects by IP
        "xpack.security.transport.ssl.verification_mode: certificate",
        f"xpack.security.transport.ssl.keystore.path: {p12}",
        f"xpack.security.transport.ssl.truststore.path: {p12}",
        "xpack.security.http.ssl.enabled: true",
        f"xpack.security.http.ssl.keystore.path: {p12}",
        f"xpack.security.http.ssl.truststore.path: {p12}",
    ]
    return "\n".join(lines) + "\n"


def configure_script(yml: str, conf_dir: str = CONF_DIR, keystore_bin: str = KEYSTORE_BIN) -> str:
    """Idempotent. Writes elasticsearch.yml (one-time .esbootstrap.bak of the original) and
    drops the package's auto-config keystore passwords. Prints 'updated' or 'unchanged'."""
    assert "EOF_YML" not in yml
    settings = " ".join(AUTOCONFIG_KEYSTORE_SETTINGS)
    return f'''set -euo pipefail
CONF={conf_dir}
KS={keystore_bin}
changed=0
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
cat > "$T/new.yml" <<'EOF_YML'
{yml}EOF_YML
if ! cmp -s "$T/new.yml" "$CONF/elasticsearch.yml"; then
  [ ! -e "$CONF/elasticsearch.yml" ] || [ -e "$CONF/elasticsearch.yml.esbootstrap.bak" ] || cp -p "$CONF/elasticsearch.yml" "$CONF/elasticsearch.yml.esbootstrap.bak"
  install -m 660 "$T/new.yml" "$CONF/elasticsearch.yml"
  chgrp elasticsearch "$CONF/elasticsearch.yml" 2>/dev/null || true
  changed=1
fi
if [ -f "$CONF/elasticsearch.keystore" ]; then
  lst=$(ES_PATH_CONF="$CONF" "$KS" list 2>/dev/null || true)
  ks_changed=0
  for k in {settings}; do
    if printf '%s\\n' "$lst" | grep -qxF "$k" >/dev/null; then
      ES_PATH_CONF="$CONF" "$KS" remove "$k"
      changed=1
      ks_changed=1
    fi
  done
  if [ "$ks_changed" = 1 ]; then
    chmod 660 "$CONF/elasticsearch.keystore"
    chgrp elasticsearch "$CONF/elasticsearch.keystore" 2>/dev/null || true
  fi
fi
if [ "$changed" = 1 ]; then echo updated; else echo unchanged; fi
'''


def start_script(hostname: str, wait: int = 180) -> str:
    """Start (and enable) the service unless running, then wait for HTTPS to answer (200/401)."""
    assert re.fullmatch(r"[a-z0-9][a-z0-9-]*", hostname)
    return f'''set -euo pipefail
if systemctl is-active --quiet elasticsearch; then echo already-running; else
  systemctl enable elasticsearch >/dev/null 2>&1 || true
  systemctl start elasticsearch
  echo started
fi
for i in $(seq 1 {wait // 2}); do
  code=$(curl -sk -o /dev/null -w '%{{http_code}}' --max-time 5 https://{hostname}:9200 || true)
  case "$code" in 200|401) echo ready; exit 0;; esac
  sleep 2
done
echo "elasticsearch did not answer on https://{hostname}:9200 within {wait}s" >&2
journalctl -u elasticsearch -n 30 --no-pager >&2 || true
exit 6
'''


def curl_script(hostname: str, password: str, path: str, max_time: int = 30) -> str:
    """GET a path from the local node as the elastic user. -k: the call is node-local."""
    return (f"curl -sk --max-time {max_time} -u {shlex.quote('elastic:' + password)} "
            f"{shlex.quote(f'https://{hostname}:9200{path}')}\n")


def configure_nodes(runner: Runner, cfg: Config, instances: list[dict], names: dict[str, str], leader_id: str,
                    formed: bool, dry_run: bool = False) -> None:
    leader_host = names[leader_id]
    seeds = sorted(names[i["id"]] for i in instances if i["role"] in ("master", "master-data"))

    by_id = {i["id"]: i for i in instances}

    def one(iid: str) -> None:
        inst = by_id[iid]
        host = names[iid]
        yml = render_yml(cfg, host, inst["role"], seeds, leader_host, bootstrap=not formed)
        if dry_run:
            log.info("[dry-run] would write elasticsearch.yml on %s (%s, role %s)", inst["id"], host, inst["role"])
            return
        out = run_checked(runner, inst["id"], configure_script(yml)).stdout.strip()
        log.info("%s (%s): elasticsearch.yml %s", inst["id"], host, out)
        if out == "updated" and is_active(runner, inst["id"]):
            log.warning("%s (%s): config changed on a running node; it is NOT restarted, "
                        "restart manually to apply", inst["id"], host)

    run_parallel(one, [i["id"] for i in instances])


def is_active(runner: Runner, instance_id: str) -> bool:
    return runner.run(instance_id, "systemctl is-active --quiet elasticsearch").ok


def form_cluster(runner: Runner, cfg: Config, instances: list[dict], names: dict[str, str], leader_id: str,
                 password: str | None, dry_run: bool = False, timeout: int = 300) -> dict:
    """Start the leader, then the others (they join through the leader), wait for green."""
    n = len(instances)
    if dry_run:
        log.info("[dry-run] would start leader %s, then %d other node(s), and wait for green with %d nodes",
                 names[leader_id], n - 1, n)
        return {}
    for iid in [leader_id]:
        out = run_checked(runner, iid, start_script(names[iid])).stdout.split()
        log.info("leader %s (%s): %s", iid, names[iid], " / ".join(out))
    others = [i["id"] for i in instances if i["id"] != leader_id]

    def start(iid: str) -> None:
        out = run_checked(runner, iid, start_script(names[iid])).stdout.split()
        log.info("%s (%s): %s", iid, names[iid], " / ".join(out))

    if others:
        run_parallel(start, others)
    path = f"/_cluster/health?wait_for_status=green&wait_for_nodes={n}&timeout={timeout}s"
    res = run_checked(runner, leader_id, curl_script(names[leader_id], password, path, timeout + 30),
                      timeout=timeout + 60, sensitive=True)
    try:
        health = json.loads(res.stdout)
    except ValueError:
        raise RuntimeError("cluster health query failed (wrong elastic password?): " + res.stdout.strip()[:200])
    if health.get("status") != "green" or health.get("number_of_nodes") != n:
        raise RuntimeError(f"cluster not ready: status={health.get('status')} nodes={health.get('number_of_nodes')}/{n}")
    log.info("cluster green with %d node(s)", n)
    return health
