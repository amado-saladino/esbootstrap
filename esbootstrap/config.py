"""Load and validate the YAML configuration."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

VALID_ROLES = ("master", "data", "master-data")
MASTER_ELIGIBLE = ("master", "master-data")
PACKAGE_FORMATS = ("debian", "rpm")
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")


class ConfigError(Exception):
    pass


@dataclass
class Config:
    region: str
    vpc_id: str
    resource_group_name: str
    nlb_name: str
    nlb_subnet_ids: list[str]
    target_group_prefix: str
    acm_arn: str
    parameter_store_prefix: str
    hostname_prefix: str
    es_version: str
    es_package_format: str
    ca_path: str
    cluster_name: str = ""
    tags: list[dict] = field(default_factory=list)
    state_dir: str = ".esbootstrap"
    log_dir: str = "logs"

    @property
    def aws_tags(self) -> list[dict]:
        return [{"Key": t["Key"], "Value": t["Value"]} for t in self.tags]


def _req(d: dict, key: str, where: str = "") -> object:
    if key not in d or d[key] in (None, "", []):
        raise ConfigError(f"missing required config key: {where}{key}")
    return d[key]


def load_config(path: str | Path) -> Config:
    try:
        raw = yaml.safe_load(Path(path).read_text())
    except FileNotFoundError:
        raise ConfigError(f"config file not found: {path}")
    except yaml.YAMLError as e:
        raise ConfigError(f"invalid YAML in {path}: {e}")
    if not isinstance(raw, dict):
        raise ConfigError("config root must be a mapping")

    nlb = _req(raw, "nlb")
    es = _req(raw, "elasticsearch")
    if not isinstance(nlb, dict) or not isinstance(es, dict):
        raise ConfigError("'nlb' and 'elasticsearch' must be mappings")

    tags = raw.get("tags") or []
    for t in tags:
        if not isinstance(t, dict) or "Key" not in t or "Value" not in t:
            raise ConfigError("each tag must be a mapping with Key and Value")

    cfg = Config(
        region=_req(raw, "region"),
        vpc_id=_req(raw, "vpc_id"),
        resource_group_name=_req(raw, "resource_group_name"),
        nlb_name=_req(nlb, "name", "nlb."),
        nlb_subnet_ids=list(_req(nlb, "subnet_ids", "nlb.")),
        target_group_prefix=_req(raw, "target_group_prefix"),
        acm_arn=_req(raw, "acm_arn"),
        parameter_store_prefix="/" + str(_req(raw, "parameter_store_prefix")).strip("/"),
        hostname_prefix=_req(raw, "hostname_prefix"),
        es_version=str(_req(es, "version", "elasticsearch.")),
        es_package_format=str(_req(es, "package_format", "elasticsearch.")).lower(),
        ca_path=_req(es, "ca_path", "elasticsearch."),
        cluster_name=str(es.get("cluster_name") or raw["hostname_prefix"]),
        tags=tags,
        state_dir=raw.get("state_dir", ".esbootstrap"),
        log_dir=raw.get("log_dir", "logs"),
    )
    if cfg.es_package_format not in PACKAGE_FORMATS:
        raise ConfigError(f"elasticsearch.package_format must be one of {PACKAGE_FORMATS}")
    if not VERSION_RE.match(cfg.es_version):
        raise ConfigError("elasticsearch.version must look like 8.15.3")
    if not re.match(r"^[A-Za-z0-9_-]+$", cfg.cluster_name):
        raise ConfigError("elasticsearch.cluster_name must be letters, digits, '-' or '_'")
    if not re.match(r"^[a-z0-9][a-z0-9-]*$", cfg.hostname_prefix):
        raise ConfigError("hostname_prefix must be lowercase alphanumeric/dashes")
    name_re = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?$")
    if not name_re.match(cfg.nlb_name) or len(cfg.nlb_name) > 32:
        raise ConfigError("nlb.name must be 1-32 chars: letters, digits, hyphens")
    if not name_re.match(cfg.target_group_prefix) or len(cfg.target_group_prefix) > 29:
        raise ConfigError("target_group_prefix must be at most 29 chars: letters, digits, hyphens")
    return cfg
