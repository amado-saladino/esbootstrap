"""Hostname assignment and the managed /etc/hosts block.

Only the lines between our BEGIN/END markers are ever touched; everything else
in /etc/hosts (localhost, IPv6, cloud-init entries, ...) is preserved byte for byte.
"""
from __future__ import annotations

import logging
import re

from ..config import Config
from ..state import State
from .remote import Runner, run_checked

log = logging.getLogger("esbootstrap")

BEGIN = "# BEGIN esbootstrap managed block"
END = "# END esbootstrap managed block"


def assign_hostnames(cfg: Config, state: State, instance_ids: list[str], persist: bool = True) -> dict[str, str]:
    """Stable instance -> hostname map. Existing assignments are never changed;
    new instances take the next free number (sorted by id for a deterministic first run)."""
    nodes = state.data["nodes"]
    used = {n["hostname"] for n in nodes.values() if "hostname" in n}
    pat = re.compile(rf"^{re.escape(cfg.hostname_prefix)}-(\d+)$")
    nums = [int(m.group(1)) for h in used if (m := pat.match(h))]
    nxt = max(nums, default=0) + 1
    result = {}
    for iid in sorted(instance_ids):
        entry = nodes.get(iid)
        if entry is None or "hostname" not in entry:
            entry = nodes.setdefault(iid, {})
            entry["hostname"] = f"{cfg.hostname_prefix}-{nxt}"
            nxt += 1
        result[iid] = entry["hostname"]
    if persist:
        state.save()
    return result


def render_block(entries: list[tuple[str, str]]) -> str:
    """entries: (private_ip, hostname) pairs."""
    lines = [BEGIN] + [f"{ip} {host}" for ip, host in sorted(entries, key=lambda e: e[1])] + [END]
    return "\n".join(lines) + "\n"


def hosts_script(block: str, path: str = "/etc/hosts") -> str:
    """Idempotent shell script: replace our block (or append it), leave all else alone.

    Safety: refuses to act if the markers are unbalanced/duplicated, writes to a temp
    file in the same directory and renames it (atomic), keeps owner/mode, and saves a
    one-time backup at <path>.esbootstrap.bak. Prints 'updated' or 'unchanged'.
    """
    assert "EOF_BLOCK" not in block
    return f'''set -euo pipefail
F={path}
B='{BEGIN}'
E='{END}'
nb=$(grep -cxF "$B" "$F" || true)
ne=$(grep -cxF "$E" "$F" || true)
if [ "$nb" != "$ne" ] || [ "$nb" -gt 1 ]; then
  echo "refusing to edit $F: esbootstrap markers are unbalanced or duplicated" >&2
  exit 2
fi
NEW=$(mktemp "$F.XXXXXX")
trap 'rm -f "$NEW"' EXIT
awk -v b="$B" -v e="$E" '$0==b{{skip=1;next}} $0==e{{skip=0;next}} !skip' "$F" > "$NEW"
if [ -s "$NEW" ] && [ -n "$(tail -c1 "$NEW")" ]; then echo >> "$NEW"; fi
cat >> "$NEW" <<'EOF_BLOCK'
{block}EOF_BLOCK
if cmp -s "$F" "$NEW"; then echo unchanged; exit 0; fi
[ -e "$F.esbootstrap.bak" ] || cp -p "$F" "$F.esbootstrap.bak"
chmod --reference="$F" "$NEW"
chown --reference="$F" "$NEW" 2>/dev/null || true
mv "$NEW" "$F"
trap - EXIT
echo updated
'''


def hostname_script(hostname: str) -> str:
    """Set the machine hostname persistently (idempotent). Prints 'updated' or 'unchanged'."""
    assert re.fullmatch(r"[a-z0-9][a-z0-9-]*", hostname)
    return f'''set -euo pipefail
H={hostname}
changed=0
if [ "$(hostname)" != "$H" ] || [ "$(cat /etc/hostname 2>/dev/null || true)" != "$H" ]; then
  if command -v hostnamectl >/dev/null 2>&1; then hostnamectl set-hostname "$H"; else hostname "$H"; echo "$H" > /etc/hostname; fi
  changed=1
fi
# keep cloud-init from resetting the name on reboot
if [ -d /etc/cloud/cloud.cfg.d ] && [ ! -e /etc/cloud/cloud.cfg.d/99-esbootstrap-hostname.cfg ]; then
  printf 'preserve_hostname: true\\n' > /etc/cloud/cloud.cfg.d/99-esbootstrap-hostname.cfg
  changed=1
fi
if [ "$changed" = 1 ]; then echo updated; else echo unchanged; fi
'''


def apply_hosts(runner: Runner, instances: list[dict], names: dict[str, str], dry_run: bool = False) -> None:
    entries = [(i["ip"], names[i["id"]]) for i in instances]
    block = render_block(entries)
    for i in sorted(instances, key=lambda x: names[x["id"]]):
        if dry_run:
            log.info("[dry-run] would write hosts block and set hostname on %s (%s)", i["id"], names[i["id"]])
            continue
        out = run_checked(runner, i["id"], hosts_script(block)).stdout.strip()
        log.info("%s (%s): /etc/hosts %s", i["id"], names[i["id"]], out)
        out = run_checked(runner, i["id"], hostname_script(names[i["id"]])).stdout.strip()
        log.info("%s (%s): hostname %s", i["id"], names[i["id"]], out)
