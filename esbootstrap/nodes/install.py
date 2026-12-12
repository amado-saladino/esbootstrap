"""Install the Elasticsearch .deb/.rpm from artifacts.elastic.co (does not start the service)."""
from __future__ import annotations

import logging
import re

from ..config import Config
from ..preflight import es_package_url
from ..secrets import default_password_file, save_password
from .remote import Runner, run_checked, run_parallel

log = logging.getLogger("esbootstrap")


def install_script(version: str, fmt: str, url: str, emit_password: bool = False) -> str:
    """Idempotent. Prints 'already-installed' or 'installed'.

    - same version present -> no-op; different version present -> fail (never silently up/downgrade)
    - package is verified against Elastic's published .sha512 before installing
    - installer output is discarded on success because the package prints the generated
      'elastic' password there; on failure only the tail goes to stderr
    - emit_password (leader only): after a fresh install also print ELASTIC_PASSWORD=<pw>
      (or ELASTIC_PASSWORD_NOT_FOUND) so the client can save it locally
    """
    if fmt == "debian":
        query = "dpkg-query -W -f='${Version}' elasticsearch 2>/dev/null || true"
        installer = 'dpkg -i "$f"'
        tool = "dpkg"
    else:
        query = "if rpm -q elasticsearch >/dev/null 2>&1; then rpm -q --qf '%{VERSION}' elasticsearch; fi"
        installer = 'rpm --install "$f"'
        tool = "rpm"
    return f'''set -euo pipefail
VER={version}
URL={url}
installed=$({query})
if [ "$installed" = "$VER" ]; then echo already-installed; exit 0; fi
if [ -n "$installed" ]; then echo "elasticsearch $installed is installed, expected $VER; refusing to change it" >&2; exit 3; fi
for c in {tool} curl sha512sum; do command -v $c >/dev/null || {{ echo "missing required command: $c (is package_format={fmt} right for this OS?)" >&2; exit 4; }}; done
D=$(mktemp -d /var/tmp/esinstall.XXXXXX)
trap 'rm -rf "$D"' EXIT
cd "$D"
f=$(basename "$URL")
curl -fsSL --retry 3 -o "$f" "$URL"
curl -fsSL --retry 3 -o "$f.sha512" "$URL.sha512"
sha512sum -c "$f.sha512" >/dev/null
if ! {installer} >"$D/install.log" 2>&1; then tail -n 30 "$D/install.log" >&2; exit 5; fi
systemctl daemon-reload || true
echo installed
if [ "{1 if emit_password else 0}" = 1 ]; then
  pw=$(sed -n 's/.*generated password for the elastic built-in superuser is *: *//p' "$D/install.log" | head -n1 | tr -d '\\r')
  if [ -n "$pw" ]; then echo "ELASTIC_PASSWORD=$pw"; else echo ELASTIC_PASSWORD_NOT_FOUND; fi
fi
'''


def install_elasticsearch(runner: Runner, cfg: Config, instances: list[dict], leader_id: str | None,
                          dry_run: bool = False) -> None:
    password_file = default_password_file(cfg)

    def one(inst: dict) -> None:
        url = es_package_url(cfg.es_version, cfg.es_package_format, inst["arch"])
        if dry_run:
            log.info("[dry-run] would install %s on %s", url, inst["id"])
            return
        is_leader = inst["id"] == leader_id
        res = run_checked(runner, inst["id"], install_script(cfg.es_version, cfg.es_package_format, url, is_leader),
                          timeout=1800, sensitive=is_leader)
        status = res.stdout.splitlines()[0].strip() if res.stdout.strip() else "?"
        log.info("%s: elasticsearch %s %s", inst["id"], cfg.es_version, status)
        if not is_leader or status != "installed":
            if is_leader and not password_file.exists():
                log.warning("leader was already installed and no local password file exists; "
                            "the elastic password must be reset later (elasticsearch-reset-password)")
            return
        m = re.search(r"^ELASTIC_PASSWORD=(.+)$", res.stdout, re.M)
        if not m:
            raise RuntimeError("leader installed but the generated elastic password was not found in the installer output")
        replaced = password_file.exists()
        save_password(password_file, m.group(1).strip())
        log.info("elastic password %s %s (mode 600) - keep it, it is required to manage the cluster",
                 "replaced in" if replaced else "saved to", password_file)

    by_id = {i["id"]: i for i in instances}
    run_parallel(lambda iid: one(by_id[iid]), sorted(by_id))
