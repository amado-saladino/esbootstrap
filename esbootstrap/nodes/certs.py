"""CA and per-node certificates (elasticsearch-certutil, no passwords anywhere).

Flow: the leader creates the CA once; it is stored in Parameter Store as one
SecureString (PKCS#12, must fit the 4 KB free tier). Every node gets the CA at
`elasticsearch.ca_path` and generates its own certificate from it, with the
hostname as the only name (no IPs). Each node's key and certificate are stored
as PEM in Parameter Store too.
"""
from __future__ import annotations

import base64
import binascii
import logging
import re

from ..aws.params import get_param, put_secure
from ..config import Config
from .remote import Runner, run_checked, run_parallel

log = logging.getLogger("esbootstrap")

CERTUTIL = "/usr/share/elasticsearch/bin/elasticsearch-certutil"
CERT_DIR = "/etc/elasticsearch/certs"
CERT_DAYS = 3650


def ca_param(cfg: Config) -> str:
    return f"{cfg.parameter_store_prefix}/ca"


def node_params(cfg: Config, hostname: str) -> tuple[str, str]:
    base = f"{cfg.parameter_store_prefix}/nodes/{hostname}"
    return f"{base}/key", f"{base}/cert"


def node_cert_path(hostname: str, cert_dir: str = CERT_DIR) -> str:
    return f"{cert_dir}/{hostname}.p12"


def ca_generate_script(certutil: str = CERTUTIL) -> str:
    """Creates a passwordless CA in a temp dir and prints it base64-encoded on one line."""
    return f'''set -euo pipefail
export ES_PATH_CONF=${{ES_PATH_CONF:-/etc/elasticsearch}}
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
{certutil} ca --silent --days {CERT_DAYS} --out "$T/ca.p12" --pass ""
base64 -w0 "$T/ca.p12"
'''


def node_cert_script(hostname: str, ca_b64: str, ca_path: str, emit: bool,
                     certutil: str = CERTUTIL, cert_dir: str = CERT_DIR) -> str:
    """Idempotent per-node script.

    1. install the CA at ca_path (only rewritten if different)
    2. keep the existing node certificate if it is signed by that CA and matches the
       hostname; otherwise generate a new one (--dns hostname only, no --ip)
    3. print the PEM key/cert between markers when freshly generated or emit=True
    Ends with STATUS=generated|existing.
    """
    assert re.fullmatch(r"[a-z0-9][a-z0-9-]*", hostname) and re.fullmatch(r"[A-Za-z0-9+/=]+", ca_b64)
    return f'''set -euo pipefail
CA={ca_path}
DIR={cert_dir}
H={hostname}
EMIT={1 if emit else 0}
export ES_PATH_CONF=${{ES_PATH_CONF:-/etc/elasticsearch}}
p12() {{ openssl pkcs12 "$@" 2>/dev/null || openssl pkcs12 -legacy "$@" 2>/dev/null; }}
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
mkdir -p "$(dirname "$CA")" "$DIR"
base64 -d > "$T/ca.p12" <<'EOF_CA'
{ca_b64}
EOF_CA
if ! cmp -s "$T/ca.p12" "$CA"; then install -m 640 "$T/ca.p12" "$CA"; fi
chmod 640 "$CA"; chgrp elasticsearch "$CA" 2>/dev/null || true
P="$DIR/$H.p12"
valid=no
if [ -s "$P" ]; then
  p12 -in "$CA" -passin pass: -nokeys > "$T/ca.crt" || true
  p12 -in "$P" -passin pass: -nokeys -clcerts > "$T/node.crt" || true
  if [ -s "$T/ca.crt" ] && [ -s "$T/node.crt" ]; then
    chk=$(openssl x509 -in "$T/node.crt" -noout -checkhost "$H" 2>&1 || true)
    case "$chk" in *"does match"*)
      if openssl verify -CAfile "$T/ca.crt" "$T/node.crt" >/dev/null 2>&1; then valid=yes; fi;;
    esac
  fi
fi
status=existing
if [ "$valid" = no ]; then
  {certutil} cert --silent --ca "$CA" --ca-pass "" --name "$H" --dns "$H" --days {CERT_DAYS} --out "$T/node.p12" --pass ""
  install -m 640 "$T/node.p12" "$P"
  chgrp elasticsearch "$P" 2>/dev/null || true
  status=generated
fi
if [ "$status" = generated ] || [ "$EMIT" = 1 ]; then
  echo "===KEY==="
  p12 -in "$P" -passin pass: -nodes -nocerts | openssl pkey
  echo "===CERT==="
  p12 -in "$P" -passin pass: -nokeys -clcerts | openssl x509
  echo "===END==="
fi
echo "STATUS=$status"
'''


def parse_pems(out: str) -> tuple[str, str] | None:
    m = re.search(r"===KEY===\n(.*?)===CERT===\n(.*?)===END===", out, re.S)
    return (m.group(1).strip() + "\n", m.group(2).strip() + "\n") if m else None


def ensure_ca(runner: Runner, ssm, cfg: Config, leader_id: str, dry_run: bool = False,
              certutil: str | None = None) -> str | None:
    """Returns the base64 CA, creating and storing it (from the leader) only if absent."""
    existing = get_param(ssm, ca_param(cfg))
    if existing:
        log.info("CA found in Parameter Store (%s)", ca_param(cfg))
        return existing
    if dry_run:
        log.info("[dry-run] would generate the CA on leader %s and store it at %s", leader_id, ca_param(cfg))
        return None
    out = run_checked(runner, leader_id, ca_generate_script(certutil or CERTUTIL), sensitive=True).stdout.strip()
    try:
        base64.b64decode(out, validate=True)
    except (binascii.Error, ValueError):
        raise RuntimeError("CA generation on the leader did not return valid base64")
    put_secure(ssm, ca_param(cfg), out, cfg.aws_tags)  # raises if over the 4 KB free-tier limit
    log.info("CA generated on leader %s and stored at %s", leader_id, ca_param(cfg))
    return out


def ensure_node_certs(runner: Runner, ssm, cfg: Config, instances: list[dict], names: dict[str, str],
                      leader_id: str, dry_run: bool = False, certutil: str | None = None,
                      cert_dir: str | None = None) -> None:
    ca_b64 = ensure_ca(runner, ssm, cfg, leader_id, dry_run, certutil)
    if dry_run:
        for i in instances:
            log.info("[dry-run] would place the CA at %s and ensure certificate for %s", cfg.ca_path, names[i["id"]])
        return

    def one(iid: str) -> None:
        host = names[iid]
        key_p, cert_p = node_params(cfg, host)
        stored = bool(get_param(ssm, key_p)) and bool(get_param(ssm, cert_p))
        res = run_checked(runner, iid, node_cert_script(host, ca_b64, cfg.ca_path, not stored, certutil or CERTUTIL, cert_dir or CERT_DIR), sensitive=True)
        status = re.search(r"^STATUS=(\w+)$", res.stdout, re.M)
        pems = parse_pems(res.stdout)
        if pems:
            put_secure(ssm, key_p, pems[0], cfg.aws_tags)
            put_secure(ssm, cert_p, pems[1], cfg.aws_tags)
        log.info("%s (%s): certificate %s%s", iid, host, status.group(1) if status else "?",
                 ", key+cert stored in Parameter Store" if pems else "")

    run_parallel(one, [i["id"] for i in instances])
