"""Run shell scripts on instances through SSM Run Command.

Note: Run Command executes as root (Session Manager is what uses ssm-user, which
has passwordless sudo), so scripts need no sudo. Steps depend only on the Runner
interface, so tests use FakeRunner and never touch AWS.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Protocol

from botocore.exceptions import ClientError

log = logging.getLogger("esbootstrap")


@dataclass
class CmdResult:
    rc: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.rc == 0


class RemoteError(Exception):
    def __init__(self, instance_id: str, script: str, result: CmdResult):
        self.result = result
        super().__init__(f"{instance_id}: command failed rc={result.rc}: {script.strip().splitlines()[0][:80]}\n{result.stderr.strip()[-500:]}")


class Runner(Protocol):
    def run(self, instance_id: str, script: str, timeout: int = 600) -> CmdResult: ...


class SsmRunner:
    def __init__(self, ssm_client, poll_interval: float = 2.0, sleep=time.sleep):
        self.ssm = ssm_client
        self.poll = poll_interval
        self._sleep = sleep

    def run(self, instance_id: str, script: str, timeout: int = 600) -> CmdResult:
        resp = self.ssm.send_command(
            InstanceIds=[instance_id], DocumentName="AWS-RunShellScript",
            Parameters={"commands": [script], "executionTimeout": [str(timeout)]},
            TimeoutSeconds=max(30, timeout),
        )
        cmd_id = resp["Command"]["CommandId"]
        log.debug("ssm %s: command %s sent", instance_id, cmd_id)
        deadline = time.monotonic() + timeout + 60
        while time.monotonic() < deadline:
            self._sleep(self.poll)
            try:
                inv = self.ssm.get_command_invocation(CommandId=cmd_id, InstanceId=instance_id)
            except ClientError as e:  # invocation not visible yet right after send
                if e.response["Error"]["Code"] == "InvocationDoesNotExist":
                    continue
                raise
            if inv["Status"] in ("Pending", "InProgress", "Delayed"):
                continue
            rc = inv.get("ResponseCode", -1)
            if inv["Status"] != "Success" and rc == 0:
                rc = -1  # TimedOut / Cancelled
            return CmdResult(rc, inv.get("StandardOutputContent", ""), inv.get("StandardErrorContent", ""))
        raise TimeoutError(f"{instance_id}: SSM command {cmd_id} did not finish in {timeout}s")


def run_checked(runner: Runner, instance_id: str, script: str, timeout: int = 600, sensitive: bool = False) -> CmdResult:
    """Run and raise RemoteError on non-zero exit. sensitive=True keeps the script and
    stdout (which may hold keys or passwords) out of the log file."""
    if sensitive:
        log.debug("%s$ <sensitive script, %d bytes>", instance_id, len(script))
    else:
        log.debug("%s$ %s", instance_id, script)
    res = runner.run(instance_id, script, timeout)
    if sensitive:
        log.debug("%s rc=%d <output withheld>", instance_id, res.rc)
    else:
        log.debug("%s rc=%d stdout=%s stderr=%s", instance_id, res.rc, res.stdout.strip()[-300:], res.stderr.strip()[-300:])
    if not res.ok:
        raise RemoteError(instance_id, script, res)
    return res


def run_parallel(fn, instance_ids: list[str], max_workers: int = 8) -> None:
    """Call fn(instance_id) for every node concurrently. Every node is attempted;
    failures are collected and raised together so a resume continues from there."""
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=max(1, min(max_workers, len(instance_ids)))) as pool:
        futures = {i: pool.submit(fn, i) for i in instance_ids}
    errors = {i: f.exception() for i, f in futures.items() if f.exception()}
    if errors:
        for i, e in errors.items():
            log.error("%s failed: %s", i, e)
        raise RuntimeError(f"{len(errors)} node(s) failed: {', '.join(sorted(errors))}")


class FakeRunner:
    """Test double: records calls, answers by substring match on the script."""

    def __init__(self, responses: dict[str, CmdResult] | None = None):
        self.responses = responses or {}
        self.calls: list[tuple[str, str]] = []

    def run(self, instance_id: str, script: str, timeout: int = 600) -> CmdResult:
        self.calls.append((instance_id, script))
        for needle, res in self.responses.items():
            if needle in script:
                return res
        return CmdResult(0, "", "")
