"""Legacy follow acknowledgments: synthetic, bounded transport only."""
from uuid import uuid4
import pytest
from required_network_guard import no_network
from test_original_author_follow import action_stack
from pixivvault_nicegui.pixiv_write_client import WriteIntent, WriteHTTPResponse

@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["follow", "unfollow"])
async def test_literal_empty_array_ack_does_not_require_readback(action_stack, no_network, action):
    s = action_stack
    if action == "unfollow":
        s.http.following["91"] = 0
    posts = []
    def post(*args):
        posts.append(len(s.http.reads))
        return WriteHTTPResponse(200, b" \r\n[ ]\t")
    s.actions._writer._transport = post
    intent = WriteIntent(uuid4().hex, "7", "91", action)
    result = await s.actions.execute(intent, author_name="Synthetic author")
    assert result.status == "confirmed"
    assert result.remote_state is (action == "follow")
    assert s.actions._writer.result(intent.operation_id).reason == "legacy_empty_follow_ack"
    assert len(posts) == 1 and len(s.http.reads) == posts[0]
    assert not s.actions.state("7", "user", "91").unknown

@pytest.mark.asyncio
@pytest.mark.parametrize("httpstatus,body", [
    (401,b"[]"), (403,b"[]"), (429,b"[]"), (500,b"[]"),
    (200,b'{"error":true}'), (200,b"null"), (200,b"<html>login</html>"),
    (200,b"[] trailing"), (200,b"[[]]")])
async def test_empty_ack_scope_leaves_other_replies_unconfirmed(action_stack, no_network, httpstatus, body):
    s = action_stack
    posts = []
    s.actions._writer._transport = lambda *a: posts.append(1) or WriteHTTPResponse(httpstatus, body)
    intent = WriteIntent(uuid4().hex,"7","91","follow")
    outcome = await s.actions.execute(intent)
    assert outcome.status != "confirmed"
    assert s.actions._writer.result(intent.operation_id).reason != "legacy_empty_follow_ack"
    assert posts == [1]
