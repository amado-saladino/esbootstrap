import os
import stat
import subprocess

import pytest

from esbootstrap.nodes.hosts import hostname_script
from esbootstrap.nodes.install import install_script
from esbootstrap.preflight import es_package_url

URL = es_package_url("8.15.3", "debian", "x86_64")


def test_urls():
    assert URL.endswith("elasticsearch-8.15.3-amd64.deb")
    assert es_package_url("8.15.3", "rpm", "arm64").endswith("elasticsearch-8.15.3-aarch64.rpm")


def fake_bin(tmp_path, installed_version=None, fmt="debian"):
    """PATH with stub dpkg/rpm/curl/sha512sum so the real script logic runs locally."""
    b = tmp_path / "bin"
    b.mkdir()
    log = tmp_path / "calls"
    def w(name, body):
        p = b / name
        p.write_text("#!/bin/bash\n" + body)
        p.chmod(p.stat().st_mode | stat.S_IEXEC)
    ver = installed_version or ""
    w("dpkg-query", f'[ -n "{ver}" ] && printf %s "{ver}"; exit 0' if fmt == "debian" else "exit 1")
    w("dpkg", f'echo "dpkg $@" >> {log}; echo "The generated password for the elastic built-in superuser is : SECRET" ; exit ${{DPKG_RC:-0}}')
    w("rpm", f'if [ "$1" = -q ]; then [ -n "{ver}" ] && {{ [ "$2" = --qf ] && printf %s "{ver}"; exit 0; }}; exit 1; fi; echo "rpm $@" >> {log}')
    w("curl", f'echo "curl $@" >> {log}; for a; do last=$a; done; echo "hash  x" > "${{@: -1:1}}" 2>/dev/null || true; exit 0')
    w("sha512sum", f'echo "sha $@" >> {log}; exit ${{SHA_RC:-0}}')
    w("systemctl", f'echo "systemctl $@" >> {log}')
    return b, log


def run(tmp_path, installed=None, fmt="debian", env=None, emit=False):
    b, log = fake_bin(tmp_path, installed, fmt)
    url = es_package_url("8.15.3", fmt, "x86_64")
    e = {**os.environ, "PATH": f"{b}:{os.environ['PATH']}", **(env or {})}
    r = subprocess.run(["bash", "-c", install_script("8.15.3", fmt, url, emit)], capture_output=True, text=True, env=e)
    return r, (log.read_text() if log.exists() else "")


def test_installs_when_absent(tmp_path):
    r, calls = run(tmp_path)
    assert r.returncode == 0 and r.stdout.strip() == "installed"
    assert "sha -c" in calls and "dpkg -i" in calls
    assert "SECRET" not in r.stdout + r.stderr  # generated password never surfaces


def test_noop_when_same_version(tmp_path):
    r, calls = run(tmp_path, installed="8.15.3")
    assert r.stdout.strip() == "already-installed" and "dpkg -i" not in calls


def test_refuses_other_version(tmp_path):
    r, _ = run(tmp_path, installed="8.14.0")
    assert r.returncode == 3 and "refusing" in r.stderr


def test_checksum_failure_blocks_install(tmp_path):
    r, calls = run(tmp_path, env={"SHA_RC": "1"})
    assert r.returncode != 0 and "dpkg -i" not in calls


def test_install_failure_reports_tail(tmp_path):
    r, _ = run(tmp_path, env={"DPKG_RC": "1"})
    assert r.returncode == 5


def test_rpm_path(tmp_path):
    r, calls = run(tmp_path, fmt="rpm")
    assert r.returncode == 0 and "rpm --install" in calls
    r2, _ = run(tmp_path / "x", installed="8.15.3", fmt="rpm") if (tmp_path / "x").mkdir() is None else (None, None)
    assert r2.stdout.strip() == "already-installed"


def test_hostname_script_syntax():
    out = subprocess.run(["bash", "-n", "-c", hostname_script("es-node-1")], capture_output=True, text=True)
    assert out.returncode == 0
    with pytest.raises(AssertionError):
        hostname_script("bad; rm -rf /")


def test_leader_emits_password(tmp_path):
    r, _ = run(tmp_path, emit=True)
    assert r.returncode == 0 and "ELASTIC_PASSWORD=SECRET" in r.stdout


def test_leader_already_installed_emits_nothing(tmp_path):
    r, _ = run(tmp_path, installed="8.15.3", emit=True)
    assert r.stdout.strip() == "already-installed"
