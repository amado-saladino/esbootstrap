import os
import stat

import pytest

from esbootstrap import secrets
from esbootstrap.config import Config
from esbootstrap.nodes.install import install_elasticsearch
from esbootstrap.nodes.remote import CmdResult, FakeRunner


def cfg(tmp_path):
    return Config(region="r", vpc_id="v", resource_group_name="g", nlb_name="n", nlb_subnet_ids=[],
                  target_group_prefix="t", acm_arn="a", parameter_store_prefix="/p", hostname_prefix="es-node",
                  es_version="9.1.0", es_package_format="debian", ca_path="/ca", state_dir=str(tmp_path / "st"))


def test_save_and_precedence(tmp_path):
    c = cfg(tmp_path)
    path = secrets.default_password_file(c)
    secrets.save_password(path, "filepw")
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert secrets.load_password(c, {}) == ("filepw", str(path))
    other = tmp_path / "other"
    other.write_text("otherpw\n")
    assert secrets.load_password(c, {secrets.ENV_PASSWORD_FILE: str(other)})[0] == "otherpw"
    assert secrets.load_password(c, {secrets.ENV_PASSWORD: "envpw", secrets.ENV_PASSWORD_FILE: str(other)})[0] == "envpw"


def test_missing_password(tmp_path):
    with pytest.raises(FileNotFoundError, match="ESBOOTSTRAP_PASSWORD"):
        secrets.load_password(cfg(tmp_path), {})


def test_leader_install_saves_password_only_for_leader(tmp_path):
    c = cfg(tmp_path)
    runner = FakeRunner({"ELASTIC_PASSWORD=pw": CmdResult(0, "installed\nELASTIC_PASSWORD=s3cret\n", "")})
    # leader script contains the emit branch with "1" = 1; make stub answer only for it
    runner.responses = {'if [ "1" = 1 ]': CmdResult(0, "installed\nELASTIC_PASSWORD=s3cret\n", ""),
                        'if [ "0" = 1 ]': CmdResult(0, "installed\n", "")}
    inst = [{"id": "i-1", "arch": "x86_64"}, {"id": "i-2", "arch": "x86_64"}]
    install_elasticsearch(runner, c, inst, "i-1")
    assert secrets.load_password(c, {})[0] == "s3cret"


def test_leader_missing_password_in_output_fails(tmp_path):
    runner = FakeRunner({'if [ "1" = 1 ]': CmdResult(0, "installed\nELASTIC_PASSWORD_NOT_FOUND\n", "")})
    with pytest.raises(RuntimeError):
        install_elasticsearch(runner, cfg(tmp_path), [{"id": "i-1", "arch": "x86_64"}], "i-1")
