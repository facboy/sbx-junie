"""Tests for the relay daemon's parsers, its tool allowlist and its exit status."""
import contextlib
import hashlib
import http.server
import io
import json
import os
import pathlib
import shutil
import socket
import tempfile
import threading
import unittest

from tests.scripts import relayd

ALLOW = ("get_*", "apply_patch", "execute_tool")
WITHHELD = "execute_terminal_command"
TIMEOUT = 5


class Reader:
    """An HTTP message reader over a socket, keeping the bytes it ran past."""

    def __init__(self, sock):
        self.sock = sock
        self.buffer = b""

    def fill(self):
        data = self.sock.recv(65536)
        if not data:
            raise EOFError("socket closed")
        self.buffer += data

    def read_until(self, marker):
        while marker not in self.buffer:
            self.fill()
        end = self.buffer.index(marker) + len(marker)
        data, self.buffer = self.buffer[:end], self.buffer[end:]
        return data

    def read_exact(self, count):
        while len(self.buffer) < count:
            self.fill()
        data, self.buffer = self.buffer[:count], self.buffer[count:]
        return data

    def quiet(self):
        """Whatever arrives in the next moment, or None when nothing does."""
        self.sock.settimeout(0.3)
        try:
            data = self.sock.recv(65536)
        except socket.timeout:
            return None
        finally:
            self.sock.settimeout(TIMEOUT)
        if not data:
            raise EOFError("socket closed")
        return data

    def read_chunk(self):
        """One chunk frame, with the framing it arrived in."""
        size = int(self.read_until(b"\r\n")[:-2].split(b";")[0], 16)
        return b"%x\r\n" % size + self.read_exact(size + 2)

    def read_message(self):
        """The next whole HTTP message, as (head, body)."""
        head = self.read_until(b"\r\n\r\n")
        headers = relayd.parse_head(head)[1]
        if b"chunked" in headers.get(b"transfer-encoding", b"").lower():
            body = b""
            while not body.endswith(b"0\r\n\r\n"):
                body += self.read_chunk()
            return head, body
        return head, self.read_exact(int(headers.get(b"content-length", b"0")))


class SpliceSession:
    """One MCP exchange over socket pairs, with a fake IDE on the far side."""

    def __init__(self, allow=ALLOW, root=None, methods=None):
        self.relay_client, self.client = socket.socketpair()
        self.relay_upstream, self.ide = socket.socketpair()
        for sock in (self.client, self.ide):
            sock.settimeout(TIMEOUT)
        self.client_reader = Reader(self.client)
        self.ide_reader = Reader(self.ide)
        self.path = b"/rpc" if methods is not None else b"/mcp"
        self.thread = threading.Thread(
            target=relayd.splice_mcp,
            args=(self.relay_client, self.relay_upstream, allow, root, methods),
            daemon=True)
        self.thread.start()

    def send(self, body, chunked=False):
        """Write one request, returning the bytes the relay should forward."""
        head = (b"POST " + self.path + b" HTTP/1.1\r\nHost: relay\r\n"
                b"Content-Type: application/json\r\n")
        if chunked:
            raw = (head + b"Transfer-Encoding: chunked\r\n\r\n"
                   + b"%x\r\n" % len(body) + body + b"\r\n0\r\n\r\n")
        else:
            raw = head + b"Content-Length: %d\r\n\r\n" % len(body) + body
        self.client.sendall(raw)
        return raw

    def forwarded(self):
        """The next message the IDE was sent, as its head and body joined."""
        head, body = self.ide_reader.read_message()
        return head + body

    def reply(self, payload):
        body = json.dumps(payload).encode()
        head = (b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                b"Content-Length: %d\r\n\r\n" % len(body))
        self.ide.sendall(head + body)

    def reply_to_client(self):
        """The next reply the client receives, as a parsed body."""
        _, body = self.client_reader.read_message()
        return json.loads(body)

    def ide_is_silent(self):
        """Whether the IDE is sent nothing in the next moment."""
        self.ide.settimeout(0.3)
        try:
            return not self.ide.recv(65536)
        except socket.timeout:
            return True
        finally:
            self.ide.settimeout(TIMEOUT)

    def close(self):
        for sock in (self.ide, self.client):
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            sock.close()
        self.thread.join(TIMEOUT)


def call(name):
    """A `tools/call` request naming `name`, as its body."""
    return json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": name}}).encode()


class AllowlistTest(unittest.TestCase):
    def session(self, allow=ALLOW):
        session = SpliceSession(allow)
        self.addCleanup(session.close)
        return session

    def test_withheld_call_is_refused_and_never_forwarded(self):
        session = self.session()
        session.send(call(WITHHELD))
        refusal = session.reply_to_client()
        self.assertEqual(refusal["id"], 1)
        self.assertEqual(refusal["error"]["code"], -32601)
        self.assertIn(WITHHELD, refusal["error"]["message"])
        self.assertTrue(session.ide_is_silent())

    def test_a_refusal_naming_a_quoted_tool_is_valid_json(self):
        # The name is whatever the client sent, so it can close a JSON string
        # built by formatting it in. The reply has to parse either way.
        session = self.session()
        name = 'execute"tool\\x'
        session.send(call(name))
        self.assertEqual(session.reply_to_client()["error"]["message"],
                         "Tool '%s' is not available" % name)
        self.assertTrue(session.ide_is_silent())

    def test_withheld_notification_is_refused_with_a_null_id(self):
        session = self.session()
        session.send(json.dumps({"jsonrpc": "2.0", "method": "tools/call",
                                 "params": {"name": WITHHELD}}).encode())
        refusal = session.reply_to_client()
        self.assertIsNone(refusal["id"])
        self.assertEqual(refusal["error"]["code"], -32601)
        self.assertTrue(session.ide_is_silent())

    def test_withheld_batch_is_refused_whole(self):
        session = self.session()
        batch = [{"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                 {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                  "params": {"name": WITHHELD}}]
        session.send(json.dumps(batch).encode())
        refusal = session.reply_to_client()
        self.assertIsInstance(refusal, list)
        self.assertEqual(refusal[0]["error"]["code"], -32601)
        self.assertTrue(session.ide_is_silent())

    def test_withheld_call_in_a_chunked_body_is_refused(self):
        session = self.session()
        session.send(call(WITHHELD), chunked=True)
        self.assertEqual(session.reply_to_client()["error"]["code"], -32601)
        self.assertTrue(session.ide_is_silent())

    def test_allowed_call_is_forwarded_byte_for_byte(self):
        session = self.session()
        raw = session.send(call("get_project_modules"))
        self.assertEqual(session.forwarded(), raw)

    def test_unreadable_body_is_answered_rather_than_forwarded(self):
        session = self.session()
        session.send(b"not json at all")
        head, body = session.client_reader.read_message()
        self.assertIn(b"400", head)
        self.assertEqual(json.loads(body)["error"]["code"], -32700)
        self.assertTrue(session.ide_is_silent())

    def test_withheld_tool_is_removed_from_a_tools_list_reply(self):
        session = self.session()
        session.send(json.dumps({"jsonrpc": "2.0", "id": 1,
                                 "method": "tools/list"}).encode())
        session.reply({"jsonrpc": "2.0", "id": 1, "result": {"tools": [
            {"name": "get_project_modules"}, {"name": WITHHELD}]}})
        names = [tool["name"] for tool in session.reply_to_client()["result"]["tools"]]
        self.assertEqual(names, ["get_project_modules"])

    def test_a_batched_reply_is_scrubbed_member_by_member(self):
        session = self.session()
        session.send(json.dumps([{"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                                 {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}]).encode())
        session.reply([{"jsonrpc": "2.0", "id": 1, "result": {"tools": [
                           {"name": "get_project_modules"}, {"name": WITHHELD}]}},
                       {"jsonrpc": "2.0", "id": 2, "result": {"tools": [
                           {"name": WITHHELD}]}}])
        head, body = session.client_reader.read_message()
        replies = json.loads(body)
        self.assertNotIn(WITHHELD.encode(), body)
        self.assertEqual([tool["name"] for tool in replies[0]["result"]["tools"]],
                         ["get_project_modules"])
        self.assertEqual(replies[1]["result"]["tools"], [])
        # The body was re-framed, so the head still describes it.
        self.assertEqual(relayd.parse_head(head)[1][b"content-length"],
                         b"%d" % len(body))

    def test_a_batch_inside_the_allowlist_is_forwarded_untouched(self):
        session = self.session()
        session.send(json.dumps([{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}]).encode())
        session.forwarded()
        body = json.dumps([{"jsonrpc": "2.0", "id": 1,
                            "result": {"tools": [{"name": "get_project_modules"}]}}]).encode()
        session.ide.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                            b"Content-Length: %d\r\n\r\n" % len(body) + body)
        self.assertEqual(session.client_reader.read_message()[1], body)

    def test_accept_encoding_is_dropped_on_the_way_to_the_ide(self):
        session = self.session()
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode()
        session.client.sendall(b"POST /mcp HTTP/1.1\r\nHost: relay\r\n"
                               b"Content-Type: application/json\r\n"
                               b"Accept-Encoding: gzip, deflate\r\n"
                               b"Content-Length: %d\r\n\r\n" % len(body) + body)
        forwarded = session.forwarded()
        self.assertNotIn(b"Accept-Encoding", forwarded)
        self.assertTrue(forwarded.endswith(body))

    def test_a_length_delimited_event_stream_is_followed_by_a_filtered_reply(self):
        session = self.session()
        event = b"data: tick\n\n"
        session.ide.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                            b"Content-Length: %d\r\n\r\n" % len(event) + event)
        self.assertEqual(session.client_reader.read_message()[1], event)
        session.reply({"jsonrpc": "2.0", "id": 2, "result": {"tools": [
            {"name": "get_project_modules"}, {"name": WITHHELD}]}})
        names = [tool["name"] for tool in session.reply_to_client()["result"]["tools"]]
        self.assertEqual(names, ["get_project_modules"])

    def test_a_reply_the_filter_cannot_read_ends_the_session(self):
        session = self.session()
        session.send(json.dumps({"jsonrpc": "2.0", "id": 1,
                                 "method": "tools/list"}).encode())
        session.forwarded()
        # The daemon says why on stderr; the test keeps that off its own output.
        with contextlib.redirect_stderr(io.StringIO()):
            session.ide.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                                b"Content-Encoding: gzip\r\nContent-Length: 3\r\n\r\n"
                                b"\x1f\x8b\x08")
            session.client.settimeout(2.0)
            self.assertEqual(session.client.recv(65536), b"")
        session.thread.join(TIMEOUT)
        self.assertFalse(session.thread.is_alive())

    def test_filter_off_forwards_everything(self):
        session = self.session(allow=None)
        raw = session.send(call(WITHHELD))
        self.assertEqual(session.forwarded(), raw)

    def test_empty_allowlist_refuses_every_call(self):
        session = self.session(allow=())
        session.send(call("get_project_modules"))
        self.assertEqual(session.reply_to_client()["error"]["code"], -32601)
        self.assertTrue(session.ide_is_silent())


class StreamTest(unittest.TestCase):
    HEAD = (b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
            b"Transfer-Encoding: chunked\r\n\r\n")

    def session(self):
        session = SpliceSession()
        self.addCleanup(session.close)
        raw = session.send(json.dumps({"jsonrpc": "2.0", "id": 1,
                                       "method": "tools/list"}).encode())
        self.assertEqual(session.forwarded(), raw)
        session.ide.sendall(self.HEAD)
        self.assertEqual(session.client_reader.read_until(b"\r\n\r\n"), self.HEAD)
        return session

    def test_stream_terminator_ends_the_body_and_the_reply_after_it_is_filtered(self):
        session = self.session()
        event = b"data: x\n\n"
        session.ide.sendall(b"%x\r\n" % len(event) + event + b"\r\n")
        self.assertEqual(session.client_reader.read_chunk(),
                         b"%x\r\n" % len(event) + event + b"\r\n")
        session.ide.sendall(b"0\r\n\r\n")
        self.assertEqual(session.client_reader.read_chunk(), b"0\r\n\r\n")
        session.reply({"jsonrpc": "2.0", "id": 1, "result": {"tools": [
            {"name": "get_project_modules"}, {"name": WITHHELD}]}})
        names = [tool["name"] for tool in session.reply_to_client()["result"]["tools"]]
        self.assertEqual(names, ["get_project_modules"])

    def test_a_refusal_waits_for_the_stream_body_and_then_arrives(self):
        session = self.session()
        event = b"data: x\n\n"
        session.ide.sendall(b"%x\r\n" % len(event) + event + b"\r\n")
        session.client_reader.read_chunk()
        session.send(call(WITHHELD))
        self.assertTrue(session.ide_is_silent())
        # Nothing may be written into the body: a reply there is read as a chunk
        # size, and the stream breaks.
        self.assertIsNone(session.client_reader.quiet())
        session.ide.sendall(b"0\r\n\r\n")
        self.assertEqual(session.client_reader.read_chunk(), b"0\r\n\r\n")
        self.assertEqual(session.reply_to_client()["error"]["code"], -32601)

    def test_the_stream_survives_a_refusal_and_carries_its_events(self):
        session = self.session()
        event = b"data: x\n\n"
        session.ide.sendall(b"%x\r\n" % len(event) + event + b"\r\n")
        session.client_reader.read_chunk()
        session.send(call(WITHHELD))
        second = b"data: y\n\n"
        session.ide.sendall(b"%x\r\n" % len(second) + second + b"\r\n")
        self.assertEqual(session.client_reader.read_chunk(),
                         b"%x\r\n" % len(second) + second + b"\r\n")
        session.ide.sendall(b"0\r\n\r\n")
        self.assertEqual(session.client_reader.read_chunk(), b"0\r\n\r\n")
        self.assertEqual(session.reply_to_client()["error"]["code"], -32601)

    def test_a_flood_of_refusals_ends_the_session_rather_than_queueing_for_ever(self):
        session = self.session()
        event = b"data: x\n\n"
        session.ide.sendall(b"%x\r\n" % len(event) + event + b"\r\n")
        session.client_reader.read_chunk()
        # Past the cap the queue stops growing, and the session ends: the client
        # that flooded a body it was not reading is not owed an answer.
        try:
            for _ in range(relayd.OWED_LIMIT + 2):
                session.send(call(WITHHELD))
        except BrokenPipeError:
            pass
        session.client.settimeout(2.0)
        self.assertEqual(session.client.recv(65536), b"")


class ParserTest(unittest.TestCase):
    def test_allowed_tool_matches_exact_and_wildcard_patterns(self):
        allow = ("apply_patch", "get_*")
        self.assertTrue(relayd.allowed_tool("apply_patch", allow))
        self.assertTrue(relayd.allowed_tool("get_project_modules", allow))
        self.assertFalse(relayd.allowed_tool("apply_patch_all", allow))
        self.assertFalse(relayd.allowed_tool(WITHHELD, allow))
        self.assertFalse(relayd.allowed_tool(None, allow))

    def test_refused_tool_names_the_call_outside_the_list(self):
        self.assertEqual(relayd.refused_tool({"name": WITHHELD}, ALLOW), WITHHELD)
        self.assertIsNone(relayd.refused_tool({"name": "get_project_modules"}, ALLOW))

    def test_refused_tool_reads_the_dispatcher_target(self):
        dispatcher = {"name": "execute_tool",
                      "arguments": {"command": "get_project_modules x"}}
        self.assertIsNone(relayd.refused_tool(dispatcher, ALLOW))
        dispatcher["arguments"] = {"command": WITHHELD + " ls"}
        self.assertEqual(relayd.refused_tool(dispatcher, ALLOW), WITHHELD)

    def test_refused_tool_refuses_a_call_it_cannot_read(self):
        self.assertEqual(relayd.refused_tool([], ALLOW), relayd.DISPATCHER_TOOL)
        self.assertEqual(relayd.refused_tool({}, ALLOW), relayd.DISPATCHER_TOOL)
        self.assertEqual(relayd.refused_tool({"name": "execute_tool"}, ALLOW),
                         relayd.DISPATCHER_TOOL)
        self.assertEqual(relayd.refused_tool(
            {"name": "execute_tool", "arguments": {}}, ALLOW), relayd.DISPATCHER_TOOL)

    def test_scrub_payload_removes_withheld_tools_and_listing_names(self):
        payload = {"result": {"tools": [{"name": "get_a"}, {"name": WITHHELD}],
                              "content": [{"text": relayd.TOOL_LIST_MARKER
                                           + "get_a, " + WITHHELD}]}}
        self.assertTrue(relayd.scrub_payload(payload, ALLOW))
        self.assertEqual([tool["name"] for tool in payload["result"]["tools"]], ["get_a"])
        self.assertEqual(payload["result"]["content"][0]["text"],
                         relayd.TOOL_LIST_MARKER + "get_a")

    def test_scrub_payload_leaves_an_allowlisted_result_alone(self):
        self.assertFalse(relayd.scrub_payload({"result": {"tools": [{"name": "get_a"}]}},
                                              ALLOW))

    def test_filtered_response_reframes_a_scrubbed_body(self):
        body = json.dumps({"jsonrpc": "2.0", "id": 1,
                           "result": {"tools": [{"name": WITHHELD}]}}).encode()
        head = (b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                b"Content-Length: %d\r\n\r\n" % len(body))
        reply = relayd.filtered_response(head, body, ALLOW)
        new_head, new_body = reply.split(b"\r\n\r\n", 1)
        self.assertEqual(relayd.parse_head(new_head)[1][b"content-length"],
                         b"%d" % len(new_body))
        self.assertEqual(json.loads(new_body)["result"]["tools"], [])

    def test_filtered_response_passes_a_reply_it_has_nothing_to_scrub_in(self):
        head = (b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n"
                b"Content-Length: 2\r\n\r\n")
        self.assertEqual(relayd.filtered_response(head, b"hi", ALLOW), head + b"hi")

    def test_filtered_response_refuses_a_json_body_it_cannot_parse(self):
        # A reply the daemon cannot read names no tool it can check, so it is not
        # passed on: a listing inside it would reach the client unfiltered.
        head = (b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                b"Content-Encoding: gzip\r\nContent-Length: 3\r\n\r\n")
        self.assertIsNone(relayd.filtered_response(head, b"\x1f\x8b\x08", ALLOW))

    def test_rebuild_head_replaces_the_framing(self):
        head = (b"HTTP/1.1 200 OK\r\nContent-Length: 9\r\n"
                b"Transfer-Encoding: chunked\r\n\r\n")
        self.assertEqual(relayd.rebuild_head(head, 4),
                         b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\n")

    def test_decode_chunked_unframes_a_body(self):
        self.assertEqual(relayd.decode_chunked(b"4\r\nWiki\r\n5\r\npedia\r\n0\r\n\r\n"),
                         b"Wikipedia")
        self.assertIsNone(relayd.decode_chunked(b"zz\r\nWiki\r\n0\r\n\r\n"))

    def test_chunk_size_takes_hex_digits_and_nothing_int_would_also_accept(self):
        self.assertEqual(relayd.chunk_size(b"4"), 4)
        self.assertEqual(relayd.chunk_size(b"1f"), 31)
        self.assertEqual(relayd.chunk_size(b"4;ext=1"), 4)
        # `int(line, 16)` takes these too, which no chunk frames with.
        self.assertIsNone(relayd.chunk_size(b"0x4"))
        self.assertIsNone(relayd.chunk_size(b" 4"))
        self.assertIsNone(relayd.chunk_size(b""))

    def test_a_head_naming_its_framing_twice_is_a_conflict(self):
        self.assertFalse(relayd.framing_conflict(
            b"POST /mcp HTTP/1.1\r\nContent-Length: 2\r\n\r\n"))
        self.assertFalse(relayd.framing_conflict(
            b"POST /mcp HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n"))
        self.assertTrue(relayd.framing_conflict(
            b"POST /mcp HTTP/1.1\r\nContent-Length: 2\r\nContent-Length: 5\r\n\r\n"))
        self.assertTrue(relayd.framing_conflict(
            b"POST /mcp HTTP/1.1\r\ncontent-length: 2\r\nContent-Length: 5\r\n\r\n"))
        self.assertTrue(relayd.framing_conflict(
            b"POST /mcp HTTP/1.1\r\nContent-Length: 2\r\nTransfer-Encoding: chunked\r\n\r\n"))

    def test_non_digit_content_length_is_rejected(self):
        near, far = socket.socketpair()
        self.addCleanup(near.close)
        self.addCleanup(far.close)
        conn = relayd.HttpConnection(near)
        self.assertIsNone(relayd.read_body(conn, {b"content-length": b"+2"}))
        self.assertIsNone(relayd.read_body(conn, {b"content-length": b"1_0"}))

    def test_a_head_with_no_boundary_gives_up_at_the_cap(self):
        near, far = socket.socketpair()
        self.addCleanup(near.close)
        self.addCleanup(far.close)
        conn = relayd.HttpConnection(near)
        # Bytes already read past the cap, with no boundary among them: the head
        # is not a message, so it is the end of the connection rather than growth.
        conn.buffer = b"X-Pad: " + b"a" * (relayd.MAX_HEAD + 1)
        self.assertIsNone(conn.read_head())

    def test_a_declared_length_past_the_cap_is_not_buffered(self):
        near, far = socket.socketpair()
        self.addCleanup(near.close)
        self.addCleanup(far.close)
        conn = relayd.HttpConnection(near)
        self.assertIsNone(conn.read_exact(relayd.MAX_MESSAGE + 1))
        self.assertIsNone(conn.read_exact(-1))

    def test_a_chunked_body_with_no_end_stops_at_the_cap(self):
        near, far = socket.socketpair()
        self.addCleanup(near.close)
        self.addCleanup(far.close)
        conn = relayd.HttpConnection(near)
        frame = b"10000\r\n" + b"a" * 0x10000 + b"\r\n"
        # A megabyte per round, all of it short of the cap together only after
        # several: the reader must stop rather than grow without limit.
        conn.buffer = frame * (relayd.MAX_MESSAGE // len(frame) + 2)
        self.assertIsNone(conn.read_chunked())

    def test_oversized_single_chunk_header_is_rejected(self):
        near, far = socket.socketpair()
        self.addCleanup(near.close)
        self.addCleanup(far.close)
        conn = relayd.HttpConnection(near)
        conn.buffer = b"%x\r\n" % (relayd.MAX_MESSAGE + 1)
        self.assertEqual(conn.parse_chunk_frame(), (None, False, 0))

    def test_read_chunked_keeps_the_framing(self):
        near, far = socket.socketpair()
        self.addCleanup(near.close)
        self.addCleanup(far.close)
        framed = b"4\r\nWiki\r\n0\r\n\r\n"
        far.sendall(framed)
        self.assertEqual(relayd.HttpConnection(near).read_chunked(), framed)

    def test_read_message_unframes_and_decodes(self):
        body = b'{"jsonrpc":"2.0","id":1}'
        framed = b"%x\r\n" % len(body) + body + b"\r\n0\r\n\r\n"
        head = b"POST /mcp HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n"
        self.assertEqual(relayd.read_message(head, framed), {"jsonrpc": "2.0", "id": 1})
        plain = b"POST /mcp HTTP/1.1\r\nContent-Length: 2\r\n\r\n"
        self.assertEqual(relayd.read_message(plain, b""), {})
        self.assertIsNone(relayd.read_message(plain, b"{"))

    def test_tool_calls_reads_a_message_and_a_batch(self):
        called = {"method": "tools/call", "params": {"name": WITHHELD}}
        self.assertEqual(relayd.tool_calls(called), [called])
        self.assertEqual(relayd.tool_calls([{"method": "tools/list"}, called]), [called])
        self.assertEqual(relayd.tool_calls([None, 3]), [])
        self.assertEqual(relayd.tool_calls("nope"), [])

    def test_split_digest_secret_reads_a_preamble_payload(self):
        digest = "a" * 32
        secret = "0" * 64
        self.assertEqual(relayd.split_digest_secret((digest + " " + secret).encode()),
                         (digest, secret.encode()))
        self.assertEqual(relayd.split_digest_secret((digest + secret).encode()),
                         (None, None))
        self.assertEqual(relayd.split_digest_secret(("a" * 31 + " " + secret).encode()),
                         (None, None))
        self.assertEqual(relayd.split_digest_secret((digest + " " + "0" * 63).encode()),
                         (None, None))
        self.assertEqual(relayd.split_digest_secret((digest + " " + "z" * 64).encode()),
                         (None, None))


    def test_hex_predicates_reject_the_wrong_length_and_alphabet(self):
        self.assertTrue(relayd.is_digest(b"0123456789abcdef" * 2))
        self.assertFalse(relayd.is_digest(b"0123456789abcdef"))
        self.assertTrue(relayd.is_secret(b"0123456789abcdef" * 4))
        self.assertFalse(relayd.is_secret(b"0123456789abcdef" * 3 + b"g"))


class PairBridgeTest(unittest.TestCase):
    """`pair <digest> <secret>` reaches the plugin socket the instance file names.

    Schema 3 replaced the per-file `rpc_token` with a socket the CLI dials for
    one, and that path is on the host: published as it stands, the sandbox is
    handed an address nothing there can dial, which the CLI reports as a pairing
    failure rather than a missing IDE.
    """

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root)
        self.instances = os.path.join(self.root, "instances")
        self.secrets = os.path.join(self.root, "relay-secrets")
        os.mkdir(self.instances)
        os.mkdir(self.secrets, 0o700)
        self.secret = "a" * relayd.SECRET_HEX_LEN
        self.project = os.path.join(self.root, "project")
        self.digest = hashlib.md5(self.project.encode()).hexdigest()
        record = os.path.join(self.secrets, "project.json")
        with open(record, "w") as handle:
            json.dump({"project_path": self.project, "secret": self.secret}, handle)
        os.chmod(record, 0o600)

    def publish(self, **fields):
        """One instance file naming this project, written `fields` ahead."""
        info = {"schema_version": 3, "project_path": self.project,
                "port": 41154, "pid": 1}
        info.update(fields)
        path = os.path.join(self.instances, "%s_%d.json" % (self.digest, info["pid"]))
        with open(path, "w") as handle:
            json.dump(info, handle)
        return path

    def test_the_instance_file_pair_socket_is_resolved(self):
        pair = os.path.join(self.root, "pair.sock")
        self.publish(pair_socket=pair)
        self.assertEqual(relayd.pair_socket_for_digest(self.instances, self.digest), pair)

    def test_an_instance_file_with_no_pair_socket_resolves_to_none(self):
        # A plugin below schema 3 publishes a token in the file instead, and the
        # CLI falls back to it, so this is a working configuration rather than a
        # fault.
        self.publish(rpc_token="t")
        self.assertIsNone(relayd.pair_socket_for_digest(self.instances, self.digest))

    def test_a_pair_preamble_is_spliced_to_the_plugin_socket(self):
        pair = os.path.join(self.root, "pair.sock")
        self.publish(pair_socket=pair)
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(pair)
        listener.listen(1)
        self.addCleanup(listener.close)
        seen = {}

        def fake_plugin():
            conn, _ = listener.accept()
            seen["hello"] = conn.recv(4096)
            conn.sendall(b'{"status":"allowed","token":"tok"}\n')
            conn.close()

        plugin = threading.Thread(target=fake_plugin, daemon=True)
        plugin.start()

        relay_end, client = socket.socketpair()
        self.addCleanup(client.close)
        allow = relayd.AllowState(os.path.join(self.root, "none.toml"), None, False)
        threading.Thread(target=relayd.serve,
                         args=(relay_end, self.instances, self.secrets, allow),
                         daemon=True).start()
        client.settimeout(TIMEOUT)
        client.sendall(b"JUNIE-RELAY 1 pair %s %s\n"
                       % (self.digest.encode(), self.secret.encode()))
        client.sendall(b'{"client":"junie"}\n')
        self.assertEqual(client.recv(4096), b'{"status":"allowed","token":"tok"}\n')
        plugin.join(TIMEOUT)
        self.assertEqual(seen.get("hello"), b'{"client":"junie"}\n')

    def test_a_pair_preamble_without_the_secret_reaches_no_plugin(self):
        pair = os.path.join(self.root, "pair.sock")
        self.publish(pair_socket=pair)
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(pair)
        listener.listen(1)
        listener.settimeout(0.5)
        self.addCleanup(listener.close)

        relay_end, client = socket.socketpair()
        self.addCleanup(client.close)
        allow = relayd.AllowState(os.path.join(self.root, "none.toml"), None, False)
        threading.Thread(target=relayd.serve,
                         args=(relay_end, self.instances, self.secrets, allow),
                         daemon=True).start()
        client.settimeout(TIMEOUT)
        client.sendall(b"JUNIE-RELAY 1 pair %s %s\n"
                       % (self.digest.encode(), ("b" * relayd.SECRET_HEX_LEN).encode()))
        self.assertEqual(client.recv(4096), b"")
        with self.assertRaises(socket.timeout):
            listener.accept()


class PairTokenTest(unittest.TestCase):
    """The MCP port is resolved on a plugin that publishes no token in its file.

    Schema 3 moved the token out of the instance file and onto the pair socket, so
    a daemon reading only `rpc_token` cannot authenticate the credentials call and
    answers `unknown`. The mirror then never starts, and the CLI reports an MCP
    setup failure.
    """

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root)
        self.instances = os.path.join(self.root, "instances")
        os.mkdir(self.instances)
        self.project = os.path.join(self.root, "project")
        self.digest = hashlib.md5(self.project.encode()).hexdigest()

        # A plugin that issues a token over its pair socket.
        self.pair = os.path.join(self.root, "pair.sock")
        self.plugin = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.plugin.bind(self.pair)
        self.plugin.listen(8)
        self.addCleanup(self.plugin.close)
        threading.Thread(target=self.serve_pair, daemon=True).start()

        # The IDE's RPC, which the credentials call authenticates against.
        self.requests = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("content-length", 0))
                body = json.loads(self.rfile.read(length))
                requests.append((self.headers.get("Authorization"), body))
                result = ({"port": 54321, "tokenName": "IJ_MCP_AUTH_TOKEN",
                           "tokenValue": "mcp-secret"}
                          if self.headers.get("Authorization") == "tok-abc"
                          else {"error": "unauthorized"})
                out = json.dumps({"jsonrpc": "2.0", "id": 1, "result": result}).encode()
                self.send_response(200)
                self.send_header("content-length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *_args):
                pass

        requests = self.requests
        self.rpc = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(self.rpc.server_close)
        threading.Thread(target=self.rpc.serve_forever, daemon=True).start()

    def serve_pair(self):
        while True:
            try:
                conn, _ = self.plugin.accept()
            except OSError:
                return
            try:
                conn.recv(4096)
                conn.sendall(b'{"status":"allowed","token":"tok-abc"}\n')
            finally:
                conn.close()

    def publish(self, **fields):
        info = {"schema_version": 3, "project_path": self.project,
                "pid": 1, "port": self.rpc.server_address[1]}
        info.update(fields)
        with open(os.path.join(self.instances, "%s_%d.json" % (self.digest, info["pid"])), "w") as handle:
            json.dump(info, handle)

    def test_a_schema_3_file_resolves_the_port_over_the_pair_socket(self):
        relayd.PAIR_TOKENS.clear()
        self.publish(pair_socket=self.pair)
        self.assertEqual(relayd.mcp_port_for_digest(self.instances, self.digest),
                         ("port", 54321))
        self.assertEqual(self.requests[0][0], "tok-abc")
        self.assertEqual(self.requests[0][1]["method"], relayd.MCP_CREDENTIALS_METHOD)

    def test_a_file_token_still_resolves_the_port(self):
        # Schema 2 and below publish the token itself, and that still works.
        relayd.PAIR_TOKENS.clear()
        self.publish(schema_version=2, rpc_token="tok-abc")
        self.assertEqual(relayd.mcp_port_for_digest(self.instances, self.digest),
                         ("port", 54321))

    def test_a_plugin_that_issues_no_token_leaves_the_port_unknown(self):
        relayd.PAIR_TOKENS.clear()
        self.publish(pair_socket=os.path.join(self.root, "absent.sock"))
        self.assertEqual(relayd.mcp_port_for_digest(self.instances, self.digest),
                         ("unknown", None))

    def test_credentials_include_token_name_and_value(self):
        relayd.PAIR_TOKENS.clear()
        self.publish(pair_socket=self.pair)
        self.assertEqual(relayd.mcp_credentials_for_digest(self.instances, self.digest),
                         ("port", 54321, ("IJ_MCP_AUTH_TOKEN", "mcp-secret")))


class McpAuthInjectionTest(unittest.TestCase):
    """`splice_mcp` injects the IDE's MCP auth header when the client omits it."""

    def test_inject_header_adds_missing_header_and_preserves_existing(self):
        head = b"POST /stream HTTP/1.1\r\nHost: localhost\r\nContent-Length: 2\r\n\r\n"
        injected = relayd.inject_header(head, ("IJ_MCP_AUTH_TOKEN", "mcp-secret"))
        self.assertIn(b"\r\nIJ_MCP_AUTH_TOKEN: mcp-secret\r\n\r\n", injected)
        # An existing header (case-insensitive) is left untouched.
        with_existing = (b"POST /stream HTTP/1.1\r\nHost: localhost\r\n"
                         b"ij_mcp_auth_token: client-token\r\n\r\n")
        self.assertEqual(
            relayd.inject_header(with_existing, ("IJ_MCP_AUTH_TOKEN", "mcp-secret")),
            with_existing,
        )

    def test_splice_mcp_forwards_injected_auth_header(self):
        client_sock, client_peer = socket.socketpair()
        upstream_sock, upstream_peer = socket.socketpair()
        self.addCleanup(client_sock.close)
        self.addCleanup(client_peer.close)
        self.addCleanup(upstream_sock.close)
        self.addCleanup(upstream_peer.close)

        thread = threading.Thread(
            target=relayd.splice_mcp,
            args=(client_sock, upstream_sock, ()),
            kwargs={"root": "/tmp", "auth": ("IJ_MCP_AUTH_TOKEN", "mcp-secret")},
            daemon=True,
        )
        thread.start()

        body = b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}'
        req = (b"POST /stream HTTP/1.1\r\nHost: localhost\r\n"
               b"Content-Length: %d\r\n\r\n" % len(body)) + body
        client_peer.sendall(req)
        client_peer.shutdown(socket.SHUT_WR)

        received = b""
        while True:
            chunk = upstream_peer.recv(4096)
            if not chunk:
                break
            received += chunk
        upstream_peer.close()
        thread.join(timeout=5)
        expected_body = json.dumps(json.loads(body)).encode()
        self.assertIn(b"\r\nIJ_MCP_AUTH_TOKEN: mcp-secret\r\n\r\n" + expected_body, received)


class ExitStatusTest(unittest.TestCase):
    """A refused start is a setting, and exits with a status that says so."""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root)
        self.instances = os.path.join(self.root, "instances")
        self.secrets = os.path.join(self.root, "relay-secrets")
        self.config = os.path.join(self.root, "relayd.toml")
        os.mkdir(self.instances)
        os.mkdir(self.secrets, 0o700)

    def start(self):
        """`main`'s status, with its message kept off the test's output.

        The config path is named rather than left to the environment, so the
        caller's own `relayd.toml` neither changes the answer nor fails to load.
        """
        with contextlib.redirect_stderr(io.StringIO()):
            return relayd.main(["--instances", self.instances,
                                "--secrets", self.secrets,
                                "--config", self.config])

    def test_a_config_that_will_not_load_is_a_settings_failure(self):
        with open(self.config, "w") as handle:
            handle.write('allow_tools = "nope"\n')
        self.assertEqual(self.start(), relayd.EX_CONFIG)

    def test_an_exposed_directory_is_a_settings_failure(self):
        os.chmod(self.secrets, 0o755)
        self.assertEqual(self.start(), relayd.EX_CONFIG)

    def test_an_exposed_record_is_a_settings_failure(self):
        record = os.path.join(self.secrets, "project.json")
        with open(record, "w") as handle:
            json.dump({"project_path": "/p", "secret": "0" * 64}, handle)
        os.chmod(record, 0o644)
        self.assertEqual(self.start(), relayd.EX_CONFIG)

    def test_a_missing_instance_directory_is_not(self):
        os.rmdir(self.instances)
        self.assertEqual(self.start(), 1)


def rpc_call(method):
    """A JSON-RPC request naming `method`, as the RPC channel's body."""
    return json.dumps({"jsonrpc": "2.0", "id": 1, "method": method,
                       "params": {}}).encode()


def path_call(name, **arguments):
    """A `tools/call` naming `name` with `arguments`, as its body."""
    return json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": name, "arguments": arguments}}).encode()


# The gate is reached only by a tool the allowlist already covers, so these tests
# allow every tool they drive and let the path argument be what is refused.
GATE_ALLOW = ("*",)


class PathGateTest(unittest.TestCase):
    """A path argument that resolves outside the project never reaches the IDE.

    The project is agent-writable, so a symlink in it is the way out: the IDE's
    containment check compares the name it was handed, and the daemon resolves
    where that name lands before forwarding the call.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = pathlib.Path(self.tmp.name)
        self.project = base / "project"
        (self.project / "src").mkdir(parents=True)
        (self.project / "src" / "inside.py").write_text("x = 1\n")
        self.outside = base / "outside"
        self.outside.mkdir()
        (self.outside / "secret").write_text("host-only\n")
        # The escape itself: a project entry naming a directory outside it.
        (self.project / "escape").symlink_to(self.outside)
        # An in-project symlink that stays in the project, as node_modules/.bin
        # does, which has to keep working.
        (self.project / "alias").symlink_to(self.project / "src")

    def session(self):
        session = SpliceSession(GATE_ALLOW, str(self.project))
        self.addCleanup(session.close)
        return session

    def assert_refused(self, session, argument):
        refusal = session.reply_to_client()
        self.assertEqual(refusal["error"]["code"], -32602)
        self.assertIn(argument, refusal["error"]["message"])
        self.assertTrue(session.ide_is_silent())

    def test_a_path_inside_the_project_is_forwarded(self):
        session = self.session()
        raw = session.send(path_call("read_file", file_path=str(self.project / "src")))
        self.assertEqual(session.forwarded(), raw)

    def test_a_relative_path_inside_the_project_is_forwarded(self):
        session = self.session()
        raw = session.send(path_call("read_file", file_path="src/inside.py"))
        self.assertEqual(session.forwarded(), raw)

    def test_a_project_symlink_to_an_outside_directory_is_refused(self):
        session = self.session()
        session.send(path_call("read_file", file_path=str(self.project / "escape")
                               + "/secret"))
        self.assert_refused(session, "file_path")

    def test_a_plain_outside_path_is_refused(self):
        session = self.session()
        session.send(path_call("read_file", file_path=str(self.outside / "secret")))
        self.assert_refused(session, "file_path")

    def test_a_traversing_path_is_refused(self):
        session = self.session()
        session.send(path_call("read_file", file_path="../../etc/passwd"))
        self.assert_refused(session, "file_path")

    def test_an_in_project_symlink_still_works(self):
        session = self.session()
        raw = session.send(path_call("read_file", file_path=str(self.project / "alias")))
        self.assertEqual(session.forwarded(), raw)

    def test_each_gated_tool_is_checked(self):
        for tool, argument in (("list_directory_tree", "directoryPath"),
                               ("create_new_file", "pathInProject"),
                               ("open_file_in_editor", "filePath"),
                               ("search_text", "paths")):
            with self.subTest(tool=tool):
                session = self.session()
                session.send(path_call(tool, **{argument: str(self.project / "escape")}))
                self.assert_refused(session, argument)

    def test_a_list_of_paths_is_each_checked(self):
        session = self.session()
        session.send(path_call("search_text", paths=[str(self.project / "src"),
                                                     str(self.outside)]))
        self.assert_refused(session, "paths")

    def test_a_non_string_path_is_refused_rather_than_forwarded(self):
        session = self.session()
        session.send(path_call("read_file", file_path={"nested": "value"}))
        self.assert_refused(session, "file_path")

    def test_an_omitted_optional_path_is_forwarded(self):
        session = SpliceSession(("get_run_configurations",), str(self.project))
        self.addCleanup(session.close)
        raw = session.send(path_call("get_run_configurations"))
        self.assertEqual(session.forwarded(), raw)

    def test_a_dispatcher_call_naming_an_escaping_path_is_refused(self):
        session = self.session()
        session.send(path_call(
            "execute_tool",
            command="read_file --file_path %s" % (self.project / "escape" / "secret")))
        self.assert_refused(session, "file_path")

    def test_a_dispatcher_call_naming_an_inside_path_is_forwarded(self):
        session = self.session()
        raw = session.send(path_call(
            "execute_tool",
            command="read_file --file_path %s" % (self.project / "src")))
        self.assertEqual(session.forwarded(), raw)

    def test_an_escaping_call_in_a_batch_is_refused_whole(self):
        session = self.session()
        batch = [{"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                 {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                  "params": {"name": "read_file",
                             "arguments": {"file_path": str(self.outside)}}}]
        session.send(json.dumps(batch).encode())
        refusal = session.reply_to_client()
        self.assertEqual(refusal[0]["error"]["code"], -32602)
        self.assertTrue(session.ide_is_silent())

    def test_the_gate_is_skipped_when_no_project_resolves(self):
        session = SpliceSession(GATE_ALLOW, None)
        self.addCleanup(session.close)
        raw = session.send(path_call("read_file", file_path=str(self.outside)))
        self.assertEqual(session.forwarded(), raw)


class ProjectSelectorGateTest(unittest.TestCase):
    """A call cannot reach another project the IDE has open.

    The IDE's built-in MCP server is one process for every project that IDE has
    open, and `projectPath` is what selects among them: the path arguments are
    resolved against it, so a relative one reaches another project's files while a
    gate resolving against the digest's project alone sees nothing wrong.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = pathlib.Path(self.tmp.name)
        self.project = base / "project"
        (self.project / "src").mkdir(parents=True)
        (self.project / "src" / "inside.py").write_text("x = 1\n")
        # A second project the same IDE has open, with a file the sandbox must not
        # reach: the shape an ungated selector forwards.
        self.other = base / "other"
        (self.other / "src").mkdir(parents=True)
        (self.other / "src" / "secret.py").write_text("host_only = 1\n")

    def session(self):
        session = SpliceSession(GATE_ALLOW, str(self.project))
        self.addCleanup(session.close)
        return session

    def assert_refused(self, session, argument="projectPath"):
        refusal = session.reply_to_client()
        self.assertEqual(refusal["error"]["code"], -32602)
        self.assertIn(argument, refusal["error"]["message"])
        self.assertTrue(session.ide_is_silent())

    def test_a_foreign_project_with_a_relative_path_is_refused(self):
        session = self.session()
        session.send(path_call("read_file", projectPath=str(self.other),
                               file_path="src/secret.py"))
        self.assert_refused(session)

    def test_a_foreign_project_is_refused_for_a_listed_path_too(self):
        session = self.session()
        session.send(path_call("search_text", projectPath=str(self.other),
                               paths=["src"], query="host_only"))
        self.assert_refused(session)

    def test_a_foreign_project_is_refused_with_no_path_argument(self):
        # A tool that names no path of its own still selects a project.
        session = self.session()
        session.send(path_call("get_project_dependencies", projectPath=str(self.other)))
        self.assert_refused(session)

    def test_a_foreign_project_in_a_dispatcher_call_is_refused(self):
        session = self.session()
        session.send(path_call(
            "execute_tool",
            command="read_file --projectPath %s --file_path src/secret.py" % self.other))
        self.assert_refused(session)

    def test_a_foreign_project_on_the_dispatcher_itself_is_refused(self):
        session = self.session()
        session.send(path_call("execute_tool", projectPath=str(self.other),
                               command="read_file --file_path src/inside.py"))
        self.assert_refused(session)

    def test_an_own_project_with_a_relative_path_is_forwarded(self):
        session = self.session()
        raw = session.send(path_call("read_file", projectPath=str(self.project),
                                     file_path="src/inside.py"))
        self.assertEqual(session.forwarded(), raw)

    def test_a_call_naming_no_project_is_forwarded(self):
        session = self.session()
        raw = session.send(path_call("read_file", file_path="src/inside.py"))
        self.assertEqual(session.forwarded(), raw)

    def test_a_project_escaping_by_traversal_is_refused(self):
        session = self.session()
        session.send(path_call("read_file", projectPath="../other",
                               file_path="src/secret.py"))
        self.assert_refused(session)

    def test_a_non_string_project_is_refused(self):
        session = self.session()
        session.send(path_call("read_file", projectPath={"nested": "value"},
                               file_path="src/inside.py"))
        self.assert_refused(session)


class PatchGateTest(unittest.TestCase):
    """A patch whose body names a path outside the project never reaches the IDE.

    `apply_patch` declares only `projectPath`, so the only place its targets show
    is the body: a gate that trusted the schema would forward a patch adding
    `../../.ssh/authorized_keys`.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = pathlib.Path(self.tmp.name)
        self.project = base / "project"
        (self.project / "src").mkdir(parents=True)
        self.outside = base / "outside"
        self.outside.mkdir()

    def session(self):
        session = SpliceSession(GATE_ALLOW, str(self.project))
        self.addCleanup(session.close)
        return session

    def assert_refused(self, session):
        refusal = session.reply_to_client()
        self.assertEqual(refusal["error"]["code"], -32602)
        self.assertTrue(session.ide_is_silent())
        return refusal

    def test_an_apply_patch_body_inside_the_project_is_forwarded(self):
        body = ("*** Begin Patch\n*** Add File: src/new.py\n+x = 1\n"
                "*** End Patch")
        session = self.session()
        raw = session.send(path_call("apply_patch", input=body))
        self.assertEqual(session.forwarded(), raw)

    def test_an_apply_patch_body_that_adds_an_outside_file_is_refused(self):
        body = ("*** Begin Patch\n*** Add File: ../escape.txt\n+x\n"
                "*** End Patch")
        session = self.session()
        session.send(path_call("apply_patch", input=body))
        self.assertIn("escape.txt", self.assert_refused(session)["error"]["message"])

    def test_an_apply_patch_body_that_deletes_an_outside_file_is_refused(self):
        body = ("*** Begin Patch\n*** Delete File: %s\n*** End Patch"
                % (self.outside / "gone.txt"))
        session = self.session()
        session.send(path_call("apply_patch", input=body))
        self.assert_refused(session)

    def test_a_unified_diff_that_touches_an_outside_file_is_refused(self):
        body = ("--- a/%s/x.txt\n+++ b/%s/x.txt\n@@ -0,0 +1 @@\n+x\n"
                % (self.outside, self.outside))
        session = self.session()
        session.send(path_call("apply_patch", input=body))
        self.assert_refused(session)

    def test_a_unified_diff_inside_the_project_is_forwarded(self):
        body = "--- a/src/app.py\n+++ b/src/app.py\n@@ -1 +1 @@\n-old\n+new\n"
        session = self.session()
        raw = session.send(path_call("apply_patch", patch=body))
        self.assertEqual(session.forwarded(), raw)

    def test_a_multi_file_patch_with_one_escaping_target_is_refused_whole(self):
        body = ("*** Begin Patch\n*** Add File: src/ok.py\n+x\n"
                "*** Add File: ../escape.txt\n+y\n*** End Patch")
        session = self.session()
        session.send(path_call("apply_patch", input=body))
        # One escaping target refuses the call, so the inside one is not run.
        self.assert_refused(session)
        self.assertTrue(session.ide_is_silent())

    def test_a_patch_whose_header_names_no_path_is_refused(self):
        body = "*** Begin Patch\n*** Add File:\n+x\n*** End Patch"
        session = self.session()
        session.send(path_call("apply_patch", input=body))
        self.assertIn(relayd.PATCH_UNREADABLE,
                      self.assert_refused(session)["error"]["message"])

    def test_a_patch_through_the_dispatcher_is_gated_too(self):
        body = "*** Begin Patch\n*** Add File: ../escape.txt\n+x\n*** End Patch"
        session = self.session()
        session.send(path_call("execute_tool",
                               command='apply_patch --input %s' % json.dumps(body)))
        self.assert_refused(session)

    def test_a_patch_naming_no_file_is_refused(self):
        # An empty patch names no file to validate, so it fails closed.
        session = self.session()
        session.send(path_call("apply_patch", input="*** Begin Patch\n*** End Patch"))
        self.assertIn(relayd.PATCH_UNREADABLE,
                      self.assert_refused(session)["error"]["message"])

    def test_a_patch_against_another_open_project_is_refused(self):
        # The body's targets are relative, so they resolve against the project the
        # call names: another one the IDE has open is a host write.
        other = self.project.parent / "other"
        (other / "src").mkdir(parents=True)
        body = "*** Begin Patch\n*** Add File: src/new.py\n+x = 1\n*** End Patch"
        session = self.session()
        session.send(path_call("apply_patch", projectPath=str(other), input=body))
        self.assertIn("projectPath", self.assert_refused(session)["error"]["message"])

    def test_a_patch_against_its_own_project_is_forwarded(self):
        body = "*** Begin Patch\n*** Add File: src/new.py\n+x = 1\n*** End Patch"
        session = self.session()
        raw = session.send(path_call("apply_patch", projectPath=str(self.project),
                                     input=body))
        self.assertEqual(session.forwarded(), raw)

    def test_a_patch_move_to_outside_is_refused(self):
        body = "*** Begin Patch\n*** Update File: inside.txt\n*** Move to: ../escape.txt\n*** End Patch"
        session = self.session()
        session.send(path_call("apply_patch", input=body))
        self.assert_refused(session)

    def test_a_git_rename_to_outside_is_refused(self):
        body = "diff --git a/inside.txt b/inside.txt\nrename from inside.txt\nrename to ../escape.txt\n"
        session = self.session()
        session.send(path_call("apply_patch", input=body))
        self.assert_refused(session)

    def test_an_unprefixed_unified_diff_outside_is_refused(self):
        body = "--- /dev/null\n+++ %s\n+x\n" % self.outside
        session = self.session()
        session.send(path_call("apply_patch", input=body))
        self.assert_refused(session)

    def test_dispatcher_equals_flag_outside_is_refused(self):
        session = self.session()
        session.send(path_call("execute_tool",
                               command="read_file --file_path=%s" % self.outside))
        self.assert_refused(session)

    def test_dispatcher_unclosed_quote_is_refused(self):
        session = self.session()
        session.send(path_call("execute_tool",
                               command='read_file --file_path "%s' % self.outside))
        self.assertEqual(session.reply_to_client()["error"]["code"], -32601)
        self.assertTrue(session.ide_is_silent())

    def test_dispatcher_repeated_flag_with_outside_is_refused(self):
        session = self.session()
        session.send(path_call("execute_tool",
                               command="search_file --paths %s --paths %s"
                               % (self.outside, self.project / "inside.txt")))
        self.assert_refused(session)

    def test_default_allow_tools_excludes_database_and_cross_project_tools(self):
        for tool in ("create_database_connection", "edit_database_connection",
                     "list_database_connections", "list_recent_sql_queries",
                     "introspect_schema", "preview_table_data", "get_all_open_file_paths"):
            self.assertFalse(relayd.allowed_tool(tool, relayd.DEFAULT_ALLOW_TOOLS), tool)

    def test_a_quoted_unified_diff_outside_is_refused(self):
        for target in ('"%s"' % self.outside, '"b/../../escape.txt"'):
            body = "--- /dev/null\n+++ %s\n+x\n" % target
            session = self.session()
            session.send(path_call("apply_patch", input=body))
            self.assert_refused(session)

    def test_an_unclosed_quoted_diff_path_is_refused(self):
        body = '--- /dev/null\n+++ "/etc/passwd\n+x\n'
        session = self.session()
        session.send(path_call("apply_patch", input=body))
        self.assert_refused(session)

    def test_a_patch_hiding_escape_in_second_alias_is_refused(self):
        good = "*** Begin Patch\n*** Add File: inside.txt\n+ok\n*** End Patch"
        bad = "*** Begin Patch\n*** Add File: ../escape.txt\n+bad\n*** End Patch"
        session = self.session()
        session.send(path_call("apply_patch", input=good, patch=bad))
        self.assert_refused(session)

    def test_framing_conflict_rejects_non_chunked_transfer_encoding(self):
        for te in (b"chunked, identity", b"xchunked"):
            head = b"POST /mcp HTTP/1.1\r\nTransfer-Encoding: " + te + b"\r\n\r\n"
            self.assertTrue(relayd.framing_conflict(head))

    def test_dispatcher_valueless_flag_or_positional_arg_is_refused(self):
        for cmd in (
            "read_file --bool --file_path %s" % self.outside,
            "read_file %s" % self.outside,
            "read_file -f %s" % self.outside,
        ):
            session = self.session()
            session.send(path_call("execute_tool", command=cmd))
            self.assert_refused(session)

    def test_diff_header_timestamp_and_octal_escape_outside_are_refused(self):
        (self.project / "escape").symlink_to(self.outside)
        symlink_escape = "--- /dev/null\n+++ b/escape/secret\t2026-01-01 00:00:00\n+x\n"
        octal_escape = '--- /dev/null\n+++ "\\057etc\\057passwd"\n+x\n'
        for body in (symlink_escape, octal_escape):
            session = self.session()
            session.send(path_call("apply_patch", input=body))
            self.assert_refused(session)

    def test_chunked_request_over_max_message_in_splice_is_closed(self):
        session = self.session()
        chunk = b"10000\r\n" + b"a" * 0x10000 + b"\r\n"
        repeats = relayd.MAX_MESSAGE // len(chunk) + 2
        head = b"POST /mcp HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n"
        try:
            session.client.sendall(head + chunk * repeats + b"0\r\n\r\n")
            session.client.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        try:
            data = session.client.recv(4096)
        except ConnectionResetError:
            data = b""
        self.assertEqual(data, b"")
        self.assertTrue(session.ide_is_silent())


class RpcAllowTest(unittest.TestCase):
    """The RPC channel refuses a method the allowlist does not name.

    The channel is JSON-RPC over HTTP like the MCP one, but it carries no tool
    names: the method is the whole surface, and `JunieEditService.applyPatch` is a
    project write that no tool-level gate reaches.
    """

    def session(self, methods=relayd.DEFAULT_ALLOW_RPC):
        session = SpliceSession(None, None, methods)
        self.addCleanup(session.close)
        return session

    def test_an_allowlisted_method_is_forwarded(self):
        session = self.session()
        raw = session.send(rpc_call("JunieMcpService.getBuiltInMcpServerCredentials"))
        self.assertEqual(session.forwarded(), raw)

    def test_the_initialize_handshake_is_forwarded(self):
        # It returns the service list, the project id and the protocol version,
        # and the CLI calls it once per connection: refusing it breaks the
        # channel rather than narrowing it.
        session = self.session()
        raw = session.send(rpc_call("initialize"))
        self.assertEqual(session.forwarded(), raw)

    def test_apply_patch_is_refused_and_never_forwarded(self):
        session = self.session()
        session.send(rpc_call("JunieEditService.applyPatch"))
        refusal = session.reply_to_client()
        self.assertEqual(refusal["error"]["code"], -32601)
        self.assertIn("JunieEditService.applyPatch", refusal["error"]["message"])
        self.assertTrue(session.ide_is_silent())

    def test_an_unknown_method_is_refused(self):
        session = self.session()
        session.send(rpc_call("JunieUnknownService.noSuchMethod"))
        self.assertEqual(session.reply_to_client()["error"]["code"], -32601)
        self.assertTrue(session.ide_is_silent())

    def test_ide_logs_and_user_history_are_refused(self):
        for method in ("JunieSystemService.getIdeLogs",
                       "JunieChroniclesService.getUserHistory"):
            session = self.session()
            session.send(rpc_call(method))
            self.assertEqual(session.reply_to_client()["error"]["code"], -32601)
            self.assertTrue(session.ide_is_silent())

    def test_a_refused_method_in_a_batch_is_refused_whole(self):
        session = self.session()
        batch = [{"jsonrpc": "2.0", "id": 1,
                  "method": "JunieMcpService.getBuiltInMcpServerCredentials"},
                 {"jsonrpc": "2.0", "id": 2, "method": "JunieBuildService.buildProject"}]
        session.send(json.dumps(batch).encode())
        refusal = session.reply_to_client()
        self.assertEqual(refusal[0]["error"]["code"], -32601)
        self.assertTrue(session.ide_is_silent())

    def test_a_request_naming_no_method_is_refused(self):
        session = self.session()
        session.send(json.dumps({"jsonrpc": "2.0", "id": 1}).encode())
        self.assertEqual(session.reply_to_client()["error"]["code"], -32601)
        self.assertTrue(session.ide_is_silent())

    def test_the_method_failure_builds_a_valid_body(self):
        # The method is whatever the client sent, so a quote in it must not break
        # the body the CLI has to parse.
        session = self.session()
        session.send(rpc_call('Junie"EditService.applyPatch'))
        self.assertIn("is not available",
                      session.reply_to_client()["error"]["message"])

    def test_a_chunked_request_is_filtered_too(self):
        session = self.session()
        session.send(rpc_call("JunieEditService.applyPatch"), chunked=True)
        self.assertEqual(session.reply_to_client()["error"]["code"], -32601)
        self.assertTrue(session.ide_is_silent())

    def test_an_empty_allowlist_refuses_every_method(self):
        session = self.session(methods=())
        session.send(rpc_call("JunieMcpService.getBuiltInMcpServerCredentials"))
        self.assertEqual(session.reply_to_client()["error"]["code"], -32601)
        self.assertTrue(session.ide_is_silent())


if __name__ == "__main__":
    unittest.main()


# The `tools/list` surface the path gate is drawn against, as the property names
# each tool carries. Pinned rather than fetched, so a tool a later IDE build adds
# is a decision here rather than a silent gap in the gate.
PATH_TOOL_SURFACE = {
    "read_file": {"file_path"},
    "create_new_file": {"pathInProject"},
    "list_directory_tree": {"directoryPath"},
    "open_file_in_editor": {"filePath"},
    "get_file_problems": {"filePath"},
    "get_symbol_info": {"filePath"},
    "get_python_environment": {"filePath"},
    "get_run_configurations": {"filePath"},
    "analyze_calls": {"treePath"},
    "search_file": {"paths"},
    "search_regex": {"paths"},
    "search_symbol": {"paths"},
    "search_text": {"paths"},
    "rename_refactoring": {"pathInProject"},
    "create_notebook": {"file_path"},
    "read_notebook": {"file_path"},
    "read_notebook_cell": {"file_path"},
    "edit_notebook": {"file_path"},
    "get_notebook_state": {"file_path"},
    "git_status": {"repositoryPathRelativeToProject"},
}
# `apply_patch` carries its targets in a body, so it is gated by `patch_paths`.
# These tools name no path but `projectPath`, which the gate checks on every call
# whatever tool it names: the IDE's MCP server serves every project that IDE has
# open, so that argument is what selects the project a call reaches.
BODY_GATED_TOOLS = {"apply_patch"}
PROJECT_PATH_ONLY = {
    "execute_tool", "cancel_sql_query", "create_database_connection",
    "edit_database_connection", "fetch_query_result", "get_database_object_description",
    "introspect_schema", "list_database_connections", "list_database_schemas",
    "list_recent_sql_queries", "list_schema_object_kinds", "list_schema_objects",
    "preview_table_data", "test_database_connection", "list_data_extractors",
    "get_project_dependencies", "get_project_modules", "get_all_open_file_paths",
    "get_repositories", "create_changelist", "get_changelists",
}


class ToolCoverageTest(unittest.TestCase):
    """Every tool that carries a path is either gated or explicitly exempt.

    A tool the map misses passes ungated, so the omission has to fail here rather
    than in production.
    """

    def test_every_path_bearing_tool_is_gated(self):
        for tool, parameters in PATH_TOOL_SURFACE.items():
            with self.subTest(tool=tool):
                self.assertIn(tool, relayd.TOOL_PATH_ARGS)
                self.assertEqual(set(relayd.TOOL_PATH_ARGS[tool]), parameters)

    def test_the_mapped_tools_are_the_ones_the_surface_names(self):
        self.assertEqual(set(relayd.TOOL_PATH_ARGS), set(PATH_TOOL_SURFACE))

    def test_a_tool_with_no_path_parameter_is_not_mapped(self):
        overlap = set(relayd.TOOL_PATH_ARGS) & PROJECT_PATH_ONLY
        self.assertEqual(set(), overlap)

    def test_a_body_gated_tool_is_not_also_mapped_by_parameter(self):
        self.assertEqual(set(), set(relayd.TOOL_PATH_ARGS) & BODY_GATED_TOOLS)
        self.assertIn(relayd.PATCH_TOOL, BODY_GATED_TOOLS)


class FakeWinBridge:
    """Minimal `WIN-BRIDGE 1` TCP server for testing Windows-hosted IDE relay."""

    def __init__(self, secret, entries, pair_token_value="win-tok-1"):
        self.secret = secret
        self.entries = entries
        self.pair_token_value = pair_token_value
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port = self.sock.getsockname()[1]
        self._stop = False
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        while not self._stop:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn):
        try:
            line = b""
            while b"\n" not in line and len(line) < 512:
                chunk = conn.recv(1)
                if not chunk:
                    return
                line += chunk
            parts = line.decode("utf-8", "replace").strip().split(" ", 4)
            if len(parts) < 4 or parts[0] != "WIN-BRIDGE" or parts[1] != "1":
                return
            cmd, sec = parts[2], parts[3]
            if sec != self.secret:
                return
            if cmd == "instances":
                conn.sendall(
                    b"WIN-BRIDGE 1 instances "
                    + json.dumps(self.entries).encode("utf-8")
                    + b"\n"
                )
            elif cmd == "pair" and len(parts) == 5:
                conn.sendall(b"WIN-BRIDGE 1 ok\n")
                hello = b""
                while b"\n" not in hello and len(hello) < 512:
                    chunk = conn.recv(1)
                    if not chunk:
                        break
                    hello += chunk
                conn.sendall(
                    json.dumps({"status": "allowed", "token": self.pair_token_value}).encode()
                    + b"\n"
                )
        except OSError:
            pass
        finally:
            conn.close()

    def close(self):
        self._stop = True
        try:
            self.sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2)


class WslWinBridgeTest(unittest.TestCase):
    """Tests for WSL path translation, path-gate hardening, and `WinBridge`."""

    def test_wsl_to_linux_path(self):
        self.assertEqual(
            "/home/chrisng/git/proj",
            relayd.wsl_to_linux_path("//wsl.localhost/Ubuntu/home/chrisng/git/proj", "Ubuntu"),
        )
        self.assertEqual(
            "/home/chrisng/git/proj",
            relayd.wsl_to_linux_path(r"\\wsl.localhost\ubuntu\home\chrisng\git\proj", "Ubuntu"),
        )
        self.assertEqual(
            "/home/chrisng/git/proj",
            relayd.wsl_to_linux_path(r"\\wsl$\Ubuntu\home\chrisng\git\proj", "Ubuntu"),
        )
        self.assertIsNone(
            relayd.wsl_to_linux_path("//wsl.localhost/Debian/home/chrisng/git/proj", "Ubuntu")
        )
        self.assertIsNone(relayd.wsl_to_linux_path(r"C:\Users\ctn\proj", "Ubuntu"))

    def test_linux_to_wsl_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = os.path.realpath(tmp)
            ide_proj = "//wsl.localhost/Ubuntu" + proj
            self.assertEqual(ide_proj, relayd.linux_to_wsl_path(proj, ide_proj, proj))
            self.assertEqual(
                ide_proj + "/sub/a.py",
                relayd.linux_to_wsl_path(os.path.join(proj, "sub", "a.py"), ide_proj, proj),
            )

    def test_escapes_rejects_windows_paths_when_windows_ide(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertTrue(relayd.escapes(r"C:\Users\ctn\.ssh\id_ed25519", tmp, windows_ide=True))
            self.assertTrue(
                relayd.escapes(r"\\wsl.localhost\Other\etc\passwd", tmp, windows_ide=True)
            )
            self.assertFalse(relayd.escapes("sub/file.py", tmp, windows_ide=True))

    def test_win_bridge_secret_permissions_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = pathlib.Path(tmp) / "relayd.toml"
            sec = pathlib.Path(tmp) / "win-bridge.secret"
            sec.write_text("a" * 64 + "\n")
            sec.chmod(0o644)
            cfg.write_text(
                'win_bridge_addr = "127.0.0.1:27184"\n'
                'win_bridge_secret_file = "%s"\n'
                'wsl_distro = "Ubuntu"\n' % sec
            )
            with contextlib.redirect_stderr(io.StringIO()):
                rc = relayd.main(["--config", str(cfg)])
            self.assertEqual(relayd.EX_CONFIG, rc)

    def test_win_bridge_discovery_pair_and_instances_preamble(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            proj = base / "proj"
            proj.mkdir()
            secrets_dir = base / "secrets"
            secrets_dir.mkdir(mode=0o700)
            proj_secret = "b" * 64
            sec_file = secrets_dir / "proj.json"
            sec_file.write_text(json.dumps({"project_path": str(proj), "secret": proj_secret}))
            sec_file.chmod(0o600)

            bridge_secret = "c" * 64
            ide_proj = "//wsl.localhost/Ubuntu" + str(proj)
            entries = [
                {
                    "name": "22712.json",
                    "mtime": 100.0,
                    "mtime_ns": 100,
                    "info": {
                        "schema_version": 3,
                        "project_path": ide_proj,
                        "port": 65003,
                        "pair_socket": r"C:\Users\ctn\AppData\Local\Temp\pair.sock",
                    },
                },
                {
                    "name": "99999.json",
                    "mtime": 100.0,
                    "mtime_ns": 100,
                    "info": {
                        "schema_version": 3,
                        "project_path": "//wsl.localhost/Debian/home/other",
                        "port": 65004,
                        "pair_socket": r"C:\Users\ctn\AppData\Local\Temp\other.sock",
                    },
                },
            ]
            bridge = FakeWinBridge(bridge_secret, entries, pair_token_value="win-tok-xyz")
            self.addCleanup(bridge.close)
            wb = relayd.WinBridge("127.0.0.1:%d" % bridge.port, bridge_secret, "Ubuntu")

            digest = hashlib.md5(str(proj).encode()).hexdigest()
            resolved = relayd.instance_for_digest(str(base / "missing"), digest, wb)
            self.assertIsNotNone(resolved)
            self.assertEqual(65003, resolved[0])
            self.assertEqual(str(proj), resolved[1]["project_path"])
            self.assertEqual(ide_proj, resolved[1]["_ide_project_path"])

            # `pair` token exchange through the Windows bridge.
            self.assertEqual("win-tok-xyz", relayd.win_bridge_pair_token(wb, "22712.json", 100))

            # `pair` splice preamble over `handle`.
            c1, c2 = socket.socketpair()
            self.addCleanup(c1.close)
            self.addCleanup(c2.close)
            allow_state = relayd.AllowState(str(base / "none.toml"), None, False)
            t = threading.Thread(
                target=relayd.handle,
                args=(c2, str(base / "missing"), str(secrets_dir), allow_state, wb),
                daemon=True,
            )
            t.start()
            c1.sendall(("JUNIE-RELAY 1 pair %s %s\n" % (digest, proj_secret)).encode())
            c1.sendall(b'{"client":"cli"}\n')
            reply = c1.recv(4096)
            t.join(timeout=2)
            self.assertIn(b"win-tok-xyz", reply)

            # Protocol v5 `instances` preamble.
            i1, i2 = socket.socketpair()
            self.addCleanup(i1.close)
            self.addCleanup(i2.close)
            t2 = threading.Thread(
                target=relayd.handle,
                args=(i2, str(base / "missing"), str(secrets_dir), allow_state, wb),
                daemon=True,
            )
            t2.start()
            i1.sendall(("JUNIE-RELAY 1 instances %s\n" % proj_secret).encode())
            inst_reply = b""
            while True:
                chunk = i1.recv(4096)
                if not chunk:
                    break
                inst_reply += chunk
            t2.join(timeout=2)
            self.assertTrue(inst_reply.startswith(b"JUNIE-RELAY 1 instances "))
            parsed = json.loads(inst_reply[len(b"JUNIE-RELAY 1 instances "):].decode())
            self.assertEqual(1, len(parsed))
            self.assertEqual(str(proj), parsed[0]["project_path"])
            self.assertTrue(parsed[0]["has_pair_socket"])
            self.assertNotIn("pair_socket", parsed[0])

    def test_mcp_rewrites_linux_paths_for_windows_ide(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = os.path.realpath(tmp)
            target = os.path.join(proj, "app.py")
            pathlib.Path(target).write_text("print('hi')\n")
            ide_proj = "//wsl.localhost/Ubuntu" + proj

            client, srv_client = socket.socketpair()
            srv_up, upstream = socket.socketpair()
            self.addCleanup(client.close)
            self.addCleanup(srv_client.close)
            self.addCleanup(srv_up.close)
            self.addCleanup(upstream.close)

            t = threading.Thread(
                target=relayd.splice_mcp,
                args=(srv_client, srv_up, ("read_file",), proj),
                kwargs={"ide_project_path": ide_proj},
                daemon=True,
            )
            t.start()

            req_body = json.dumps({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "read_file",
                    "arguments": {"projectPath": proj, "file_path": target},
                },
            }).encode()
            head = (
                b"POST /stream HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\n"
                b"Content-Length: %d\r\n\r\n" % len(req_body)
            )
            client.sendall(head + req_body)
            client.shutdown(socket.SHUT_WR)

            forwarded_reader = Reader(upstream)
            _fhead, fbody = forwarded_reader.read_message()
            upstream.shutdown(socket.SHUT_WR)
            t.join(timeout=2)

            forwarded = json.loads(fbody.decode())
            args = forwarded["params"]["arguments"]
            self.assertEqual(ide_proj, args["projectPath"])
            self.assertEqual(ide_proj + "/app.py", args["file_path"])


class SecurityHardeningTest(unittest.TestCase):
    """Regression tests for findings 29-34 in `bin/jb-ide-relayd`."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = pathlib.Path(self.tmp.name)
        self.project = base / "project"
        self.project.mkdir()
        self.outside = base / "outside"
        self.outside.mkdir()

    def session(self, allow=ALLOW):
        session = SpliceSession(allow, str(self.project))
        self.addCleanup(session.close)
        return session

    def test_default_allow_tools_is_strict_read_only_set(self):
        expected = {
            "analyze_calls",
            "get_project_dependencies",
            "get_project_modules",
            "get_symbol_info",
            "search_file",
            "search_regex",
            "search_symbol",
            "search_text",
        }
        self.assertEqual(set(relayd.DEFAULT_ALLOW_TOOLS), expected)
        for removed in (
            "get_run_configurations",
            "read_file", "create_new_file", "apply_patch", "list_directory_tree",
            "create_notebook", "edit_notebook", "read_notebook", "read_notebook_cell",
            "get_notebook_state", "git_status", "get_repositories", "get_changelists",
            "create_changelist", "get_python_environment", "get_file_problems",
            "open_file_in_editor", "rename_refactoring", "execute_tool",
        ):
            self.assertFalse(relayd.allowed_tool(removed, relayd.DEFAULT_ALLOW_TOOLS), removed)

    def test_bare_lf_http_smuggling_is_rejected_and_closed(self):
        session = self.session()
        smuggled = (
            b"POST /mcp HTTP/1.1\nHost: localhost\nContent-Length: 85\n\n"
            b'{"jsonrpc":"2.0","id":9,"method":"tools/call","params":{"name":"execute_terminal_command"}}'
            b"GET /mcp HTTP/1.1\r\nHost: localhost\r\nContent-Length: 0\r\n\r\n"
        )
        session.client.sendall(smuggled)
        head, body = session.client_reader.read_message()
        self.assertIn(b"400", head)
        self.assertEqual(json.loads(body)["error"]["code"], -32700)
        self.assertTrue(session.ide_is_silent())

    def test_header_lf_injection_and_colon_space_are_rejected(self):
        self.assertTrue(relayd.framing_conflict(
            b"POST /mcp HTTP/1.1\r\nX-Test: a\nTransfer-Encoding: chunked\r\n\r\n"
        ))
        self.assertTrue(relayd.framing_conflict(
            b"POST /mcp HTTP/1.1\r\nTransfer-Encoding : chunked\r\n\r\n"
        ))
        self.assertTrue(relayd.framing_conflict(
            b"BAD_START_LINE\r\nContent-Length: 0\r\n\r\n"
        ))

    def test_apply_patch_leading_space_tab_diff_and_double_ab_strip(self):
        for body in (
            "*** Begin Patch\n*** Update File:  /etc/passwd\n+x\n*** End Patch",
            "*** Begin Patch\n*** Update File:  ../escape.txt\n+x\n*** End Patch",
            "*** Begin Patch\n*** Move to:  ../escape.txt\n*** End Patch",
            "--- /dev/null\n+++\t/etc/passwd\n+x\n",
            "diff --git a/src/ok.py b/../escape.txt\n",
        ):
            session = self.session(("apply_patch",))
            session.send(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "apply_patch", "arguments": {"input": body}},
            }).encode())
            self.assertEqual(session.reply_to_client()["error"]["code"], -32602, body)
            self.assertTrue(session.ide_is_silent())

        # `a/a/file.txt` must only strip one `a/` prefix, leaving `a/file.txt` inside project.
        self.assertEqual(
            relayd.patch_paths("--- a/a/file.txt\n+++ b/a/file.txt\n+x\n"),
            ["a/file.txt", "a/file.txt"],
        )

    def test_nested_execute_tool_is_refused(self):
        session = self.session(("execute_tool", "get_*"))
        session.send(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {
                "name": "execute_tool",
                "arguments": {"command": "execute_tool --command 'execute_terminal_command'"},
            },
        }).encode())
        self.assertEqual(session.reply_to_client()["error"]["code"], -32601)
        self.assertTrue(session.ide_is_silent())

    def test_duplicate_json_keys_are_rejected_with_400(self):
        session = self.session()
        session.send(b'{"jsonrpc":"2.0","id":1,"method":"tools/call","method":"ping"}')
        head, body = session.client_reader.read_message()
        self.assertIn(b"400", head)
        self.assertEqual(json.loads(body)["error"]["code"], -32700)
        self.assertTrue(session.ide_is_silent())

    def test_unlisted_mcp_methods_are_refused_and_allowed_methods_pass(self):
        for method in ("resources/read", "prompts/get", "sampling/createMessage"):
            session = self.session()
            session.send(json.dumps({"jsonrpc": "2.0", "id": 1, "method": method}).encode())
            refusal = session.reply_to_client()
            self.assertEqual(refusal["error"]["code"], -32601)
            self.assertTrue(session.ide_is_silent())

        for method in ("initialize", "ping", "notifications/initialized"):
            session = self.session()
            raw = session.send(json.dumps({"jsonrpc": "2.0", "id": 1, "method": method}).encode())
            self.assertEqual(session.forwarded(), raw)

    def test_non_canonical_json_is_reserialized_before_forwarding(self):
        session = self.session()
        raw = b'{"jsonrpc":"2.0","id":1,"method":"ping"}'
        session.send(raw)
        forwarded = session.forwarded()
        _, fbody = forwarded.split(b"\r\n\r\n", 1)
        self.assertEqual(fbody, b'{"jsonrpc": "2.0", "id": 1, "method": "ping"}')

    def test_mcp_http_method_and_path_allowlist(self):
        for bad_req in (
            b"GET /api/something HTTP/1.1\r\nHost: localhost\r\n\r\n",
            b"POST /other HTTP/1.1\r\nHost: localhost\r\nContent-Length: 2\r\n\r\n{}",
            b"PUT /mcp HTTP/1.1\r\nHost: localhost\r\nContent-Length: 2\r\n\r\n{}",
            b"GET /stream/../api HTTP/1.1\r\nHost: localhost\r\n\r\n",
            b"POST /mcp HTTP/1.1\r\nHost: localhost\r\nContent-Length: 0\r\n\r\n",
        ):
            session = self.session()
            session.client.sendall(bad_req)
            head, body = session.client_reader.read_message()
            self.assertTrue(b"403" in head or b"400" in head, (bad_req, head))
            self.assertTrue(session.ide_is_silent(), bad_req)

        for good_req in (
            b"GET /stream HTTP/1.1\r\nHost: localhost\r\n\r\n",
            b"DELETE /stream HTTP/1.1\r\nHost: localhost\r\n\r\n",
            b'POST /message?sessionId=abc HTTP/1.1\r\nHost: localhost\r\nContent-Length: 45\r\n\r\n{"jsonrpc": "2.0", "id": 1, "method": "ping"}',
        ):
            session = self.session()
            session.client.sendall(good_req)
            self.assertEqual(session.forwarded(), good_req)

    def test_rpc_http_method_path_and_empty_body_rejected(self):
        for bad_req in (
            b"GET /rpc HTTP/1.1\r\nHost: localhost\r\n\r\n",
            b'POST /mcp HTTP/1.1\r\nHost: localhost\r\nContent-Length: 39\r\n\r\n{"jsonrpc":"2.0","id":1,"method":"ping"}',
            b'POST /other HTTP/1.1\r\nHost: localhost\r\nContent-Length: 39\r\n\r\n{"jsonrpc":"2.0","id":1,"method":"ping"}',
            b"POST /rpc HTTP/1.1\r\nHost: localhost\r\nContent-Length: 0\r\n\r\n",
        ):
            session = SpliceSession(None, "/project", methods=relayd.DEFAULT_ALLOW_RPC)
            self.addCleanup(session.close)
            session.client.sendall(bad_req)
            head, _ = session.client_reader.read_message()
            self.assertTrue(b"403" in head or b"400" in head, (bad_req, head))
            self.assertTrue(session.ide_is_silent(), bad_req)

    def test_serve_releases_connection_semaphore_on_success_and_error(self):
        self.assertGreater(relayd.MAX_CONNECTIONS, 0)
        sem = threading.BoundedSemaphore(1)
        a, b = socket.socketpair()
        self.addCleanup(b.close)
        a.sendall(b"JUNIE-RELAY 1 health\n")
        self.assertTrue(sem.acquire(blocking=False))
        relayd.serve(b, "", "", None, sem=sem)
        self.assertIn(b"JUNIE-RELAY 1 ok", a.recv(64))
        a.close()
        self.assertTrue(sem.acquire(blocking=False))
        sem.release()

        # Exception inside handle still releases sem.
        class BrokenConn:
            def settimeout(self, _):
                raise RuntimeError("boom")

            def close(self):
                pass

        self.assertTrue(sem.acquire(blocking=False))
        relayd.serve(BrokenConn(), "", "", None, sem=sem)
        self.assertTrue(sem.acquire(blocking=False))
        sem.release()


class SearchResponseFilterTest(unittest.TestCase):
    """Host-side filtering of search tool responses against workspace symlinks."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = pathlib.Path(self.tmp.name)
        self.project = base / "project"
        self.project.mkdir()
        (self.project / "src").mkdir()
        (self.project / "src" / "main.py").write_text("ok\n")
        self.outside = base / "outside"
        self.outside.mkdir()
        (self.outside / "secret.txt").write_text("secret\n")
        (self.project / "escape").symlink_to(self.outside)

    def _session(self):
        session = SpliceSession(relayd.DEFAULT_ALLOW_TOOLS, str(self.project))
        self.addCleanup(session.close)
        return session

    def test_search_text_regex_and_file_scrub_symlink_escapes(self):
        for tool in ("search_text", "search_regex", "search_file"):
            session = self._session()
            session.send(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": tool, "arguments": {"q": "secret"}},
            }).encode())
            session.forwarded()
            session.reply({
                "jsonrpc": "2.0", "id": 1,
                "result": {
                    "content": [{
                        "type": "text",
                        "text": json.dumps({
                            "items": [
                                {"filePath": "src/main.py", "startLine": 1},
                                {"filePath": "escape/secret.txt", "startLine": 1},
                            ],
                        }),
                    }],
                },
            })
            reply = session.reply_to_client()
            items = json.loads(reply["result"]["content"][0]["text"])["items"]
            self.assertEqual([{"filePath": "src/main.py", "startLine": 1}], items)

    def test_search_symbol_include_external_keeps_sdk_paths_but_scrubs_symlinks(self):
        session = self._session()
        session.send(json.dumps({
            "jsonrpc": "2.0", "id": 7, "method": "tools/call",
            "params": {
                "name": "search_symbol",
                "arguments": {"q": "Foo", "include_external": True},
            },
        }).encode())
        session.forwarded()
        session.reply({
            "jsonrpc": "2.0", "id": 7,
            "result": {
                "content": [{
                    "type": "text",
                    "text": json.dumps({
                        "items": [
                            {"filePath": "src/main.py"},
                            {"filePath": "/usr/lib/python3.14/json/__init__.py"},
                            {"filePath": str(self.project / "escape" / "secret.txt")},
                        ],
                    }),
                }],
            },
        })
        reply = session.reply_to_client()
        items = json.loads(reply["result"]["content"][0]["text"])["items"]
        self.assertEqual(
            [{"filePath": "src/main.py"}, {"filePath": "/usr/lib/python3.14/json/__init__.py"}],
            items,
        )

    def test_unparseable_search_response_fails_closed(self):
        session = self._session()
        session.send(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "search_text", "arguments": {"q": "secret"}},
        }).encode())
        session.forwarded()
        session.reply({
            "jsonrpc": "2.0", "id": 1,
            "result": {"content": [{"type": "text", "text": "unstructured output"}]},
        })
        with self.assertRaises(EOFError):
            session.reply_to_client()

    def test_is_error_search_response_passes_through(self):
        session = self._session()
        session.send(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "search_text", "arguments": {"q": "secret"}},
        }).encode())
        session.forwarded()
        session.reply({
            "jsonrpc": "2.0", "id": 1,
            "result": {"isError": True, "content": [{"type": "text", "text": "invalid regex"}]},
        })
        reply = session.reply_to_client()
        self.assertTrue(reply["result"]["isError"])

    def test_windows_ide_backslash_symlink_escape_is_scrubbed(self):
        self.assertTrue(relayd.search_item_escapes(
            {"filePath": "escape\\secret.txt"},
            str(self.project),
            ide_project_path="\\\\wsl.localhost\\Ubuntu\\project",
        ))
        self.assertFalse(relayd.search_item_escapes(
            {"filePath": "src\\main.py"},
            str(self.project),
            ide_project_path="\\\\wsl.localhost\\Ubuntu\\project",
        ))
