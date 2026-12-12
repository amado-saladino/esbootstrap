import boto3
import pytest
from botocore.stub import Stubber

from esbootstrap.nodes.remote import CmdResult, FakeRunner, RemoteError, SsmRunner, run_checked


def make(responses):
    ssm = boto3.client("ssm", "eu-west-1", aws_access_key_id="x", aws_secret_access_key="x")
    st = Stubber(ssm)
    st.add_response("send_command", {"Command": {"CommandId": "c" * 36}})
    for r in responses:
        if r == "missing":
            st.add_client_error("get_command_invocation", "InvocationDoesNotExist")
        else:
            st.add_response("get_command_invocation", r)
    st.activate()
    return SsmRunner(ssm, sleep=lambda s: None), st


def inv(status, rc, out="", err=""):
    return {"Status": status, "ResponseCode": rc, "StandardOutputContent": out, "StandardErrorContent": err}


def test_polls_until_done():
    r, st = make(["missing", inv("InProgress", -1), inv("Success", 0, "hi")])
    res = r.run("i-1", "echo hi")
    assert res.ok and res.stdout == "hi"
    st.assert_no_pending_responses()


def test_failure_and_timeout_status_nonzero():
    r, _ = make([inv("Failed", 3, "", "boom")])
    assert r.run("i-1", "false").rc == 3
    r, _ = make([inv("TimedOut", 0)])
    assert r.run("i-1", "sleep 9").rc == -1


def test_run_checked_raises():
    fake = FakeRunner({"bad": CmdResult(1, "", "nope")})
    assert run_checked(fake, "i-1", "good").ok
    with pytest.raises(RemoteError, match="nope"):
        run_checked(fake, "i-1", "bad cmd")
