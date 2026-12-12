"""Parameter Store helpers (standard tier = free, 4 KB value limit)."""
from __future__ import annotations

import logging

from botocore.exceptions import ClientError

log = logging.getLogger("esbootstrap")
STANDARD_LIMIT = 4096


class ParameterTooLarge(Exception):
    pass


def get_param(ssm, name: str) -> str | None:
    try:
        return ssm.get_parameter(Name=name, WithDecryption=True)["Parameter"]["Value"]
    except ClientError as e:
        if e.response["Error"]["Code"] == "ParameterNotFound":
            return None
        raise


def put_secure(ssm, name: str, value: str, tags: list[dict]) -> None:
    """Create or replace a SecureString (standard tier). Tags are applied separately
    because the API rejects Tags together with Overwrite."""
    size = len(value.encode())
    if size > STANDARD_LIMIT:
        raise ParameterTooLarge(f"{name} is {size} bytes; free-tier Parameter Store limit is {STANDARD_LIMIT}")
    ssm.put_parameter(Name=name, Value=value, Type="SecureString", Tier="Standard", Overwrite=True)
    if tags:
        ssm.add_tags_to_resource(ResourceType="Parameter", ResourceId=name, Tags=tags)
