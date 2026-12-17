#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "click==8.3.3",
#     "google-api-python-client==2.201.0",
#     "google-auth-httplib2==0.4.4",
#     "google-auth-oauthlib==1.5.0",
#     "pytest==9.1.1",
# ]
#
# [tool.uv]
# exclude-newer = "2026-10-27T00:00:00Z"
# ///
"""Outlook backend: query rewriting, tokens, sign-in and every command against a local Graph stub.

The stub is a real HTTP server on loopback, so requests go through the same urllib path
as against graph.microsoft.com and login.microsoftonline.com.

Run: uv run --script tests/test_outlook.py
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import click
import pytest
from click.testing import CliRunner

# The modules under test sit at the repo root, one level above tests/.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import email_cli as ec
import email_outlook as outlook

TODAY = dt.date(2026, 12, 17)


class GraphStub:
    """Graph and the Microsoft token endpoint: canned answers by (method, path), every request recorded."""

    def __init__(self):
        self.requests: list[dict] = []
        self.routes: dict[tuple[str, str], list] = {}
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def handle_any(self):
                parsed = urllib.parse.urlparse(self.path)
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                stub.requests.append({"method": self.command, "path": parsed.path, "query": urllib.parse.parse_qs(parsed.query),
                                      "headers": dict(self.headers), "body": raw.decode()})
                answers = stub.routes.get((self.command, parsed.path)) or [(200, {}, {})]
                status, payload, headers = answers.pop(0) if len(answers) > 1 else answers[0]
                data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PATCH = do_DELETE = handle_any

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        # A short poll keeps shutdown, run after every test, fast.
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def route(self, method: str, path: str, *answers):
        """Answers are payloads or (status, payload, headers); the last one repeats."""
        self.routes[(method, path)] = [a if isinstance(a, tuple) else (200, a, {}) for a in answers]

    def calls(self, method: str, path: str) -> list[dict]:
        return [r for r in self.requests if r["method"] == method and r["path"] == path]


MESSAGE = {"id": "AAMk-1", "conversationId": "conv-1", "receivedDateTime": "2026-12-16T09:30:00Z", "isRead": False,
           "from": {"emailAddress": {"name": "Ann", "address": "ann@example.com"}},
           "toRecipients": [{"emailAddress": {"name": "Me", "address": "me@hotmail.test"}}],
           "ccRecipients": [{"emailAddress": {"name": "", "address": "cc@example.com"}}],
           "subject": "Quote", "bodyPreview": "Here is the quote", "hasAttachments": True,
           "body": {"contentType": "text", "content": "Here is the quote.\n"}, "internetMessageId": "<m1@example.com>"}


@pytest.fixture
def graph(tmp_path, monkeypatch):
    stub = GraphStub()
    monkeypatch.setattr(outlook, "GRAPH", stub.base + "/v1.0")
    monkeypatch.setattr(outlook, "LOGIN", stub.base + "/login")
    monkeypatch.setattr(outlook, "CONFIG_DIR", tmp_path / "config")
    monkeypatch.setattr(ec, "CONFIG_DIR", tmp_path / "config")
    monkeypatch.setattr(ec, "CONFIG_PATH", tmp_path / "config" / "config.json")
    monkeypatch.setenv(outlook.CLIENT_ID_ENV, "client-123")
    yield stub
    stub.server.shutdown()


def signed_in(access: str = "write", expires_in: int = 3600) -> None:
    ec.register_account("hotmail", address="me@hotmail.test", provider="outlook")
    outlook.save_token("hotmail", {"access_token": "at-1", "refresh_token": "rt-1", "expires_at": int(time.time()) + expires_in,
                                   "scope": "", "access": access, "client_id": "client-123"})


@pytest.fixture
def account(graph):
    signed_in()
    return graph


@pytest.fixture
def read_only(graph):
    signed_in("read")
    return graph


def run(*args: str):
    return CliRunner().invoke(ec.cli, [*args, "-a", "hotmail"])


# --- query rewriting ------------------------------------------------------------------

@pytest.mark.parametrize(("query", "kql"), [
    ("newer_than:7d", "received>=2026-12-10"),
    ("newer_than:2w", "received>=2026-12-03"),
    ("after:2026/11/01", "received>=2026-11-01"),
    ("before:2026/11/01", "received<2026-11-01"),
    ("has:attachment", "hasattachments:true"),
    ("filename:quote.pdf", "attachment:quote.pdf"),
    ("from:ann subject:quote", "from:ann subject:quote"),
])
def test_gmail_to_kql(query, kql):
    assert outlook.gmail_to_kql(query, now=TODAY) == kql


@pytest.mark.parametrize(("query", "operator"), [("is:unread", "is:"), ("label:work x", "label:"), ("from:ann", None)])
def test_unsupported_operator(query, operator):
    assert outlook.unsupported_operator(query) == operator


# --- shapes --------------------------------------------------------------------------

def test_recipients_keep_display_names():
    assert outlook.recipients("Ann <a@x.test>, b@y.test") == [{"emailAddress": {"address": "a@x.test", "name": "Ann"}},
                                                             {"emailAddress": {"address": "b@y.test"}}]


def test_address_shows_name_and_mail():
    assert outlook.address(MESSAGE["from"]) == "Ann <ann@example.com>"


def test_summary_has_the_cli_item_shape():
    assert set(outlook.summary(MESSAGE, "hotmail")) == set(ec.item("gmail", "a", "i", 0, "", "", ""))


def test_summary_timestamp_is_utc():
    assert outlook.summary(MESSAGE, "hotmail")["ts"] == int(dt.datetime(2026, 12, 16, 9, 30, tzinfo=dt.timezone.utc).timestamp())


def test_authorization_url_carries_the_pkce_challenge():
    url = outlook.authorization_url("cid", "http://localhost:1", ["Mail.Read"], "st", "verifier", None)
    expected = base64.urlsafe_b64encode(hashlib.sha256(b"verifier").digest()).rstrip(b"=").decode()
    assert urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["code_challenge"] == [expected]


# --- client and tokens ----------------------------------------------------------------

def test_client_id_from_env(graph):
    assert outlook.client_id() == "client-123"


def test_client_id_from_config_file(graph, monkeypatch):
    monkeypatch.delenv(outlook.CLIENT_ID_ENV)
    outlook.CONFIG_DIR.mkdir(parents=True)
    (outlook.CONFIG_DIR / "microsoft_client.json").write_text('{"client_id": "own-id"}')
    assert outlook.client_id() == "own-id"


def test_client_id_defaults_to_the_built_in_one(graph, monkeypatch):
    monkeypatch.delenv(outlook.CLIENT_ID_ENV)
    assert outlook.client_id() == outlook.DEFAULT_CLIENT_ID


def test_valid_token_is_not_refreshed(account):
    outlook.access_token("hotmail")
    assert account.calls("POST", "/login/token") == []


def test_expired_token_is_refreshed(graph):
    signed_in(expires_in=-10)
    graph.route("POST", "/login/token", {"access_token": "at-2", "refresh_token": "rt-2", "expires_in": 3600})
    assert outlook.access_token("hotmail") == "at-2"


def test_rotated_refresh_token_is_saved(graph):
    signed_in(expires_in=-10)
    graph.route("POST", "/login/token", {"access_token": "at-2", "refresh_token": "rt-2", "expires_in": 3600})
    outlook.access_token("hotmail")
    assert json.loads(outlook.token_path("hotmail").read_text())["refresh_token"] == "rt-2"


def test_refresh_without_rotation_keeps_the_refresh_token(graph):
    signed_in(expires_in=-10)
    graph.route("POST", "/login/token", {"access_token": "at-2", "expires_in": 3600})
    outlook.access_token("hotmail")
    assert json.loads(outlook.token_path("hotmail").read_text())["refresh_token"] == "rt-1"


def test_refresh_asks_for_the_token_access_scopes(graph):
    signed_in("read", expires_in=-10)
    graph.route("POST", "/login/token", {"access_token": "at-2", "expires_in": 3600})
    outlook.access_token("hotmail")
    assert urllib.parse.parse_qs(graph.calls("POST", "/login/token")[0]["body"])["scope"] == ["offline_access User.Read Mail.Read"]


# --- backend choice ---------------------------------------------------------------------

def test_auto_picks_outlook_for_a_connected_account(account):
    assert ec.resolve_backend("auto", "hotmail", {"provider": "outlook"}, macos=False) == "outlook"


def test_auto_without_outlook_token_says_how_to_connect(graph):
    with pytest.raises(click.ClickException, match="connect --outlook"):
        ec.resolve_backend("auto", "hotmail", {"provider": "outlook"}, macos=False)


def test_auto_falls_back_to_mailapp_on_a_mac(graph):
    assert ec.resolve_backend("auto", "hotmail", {"provider": "outlook", "mailapp": "Outlook"}, macos=True) == "mailapp"


def test_accounts_lists_the_outlook_backend(account):
    assert "outlook (write)" in CliRunner().invoke(ec.cli, ["accounts"]).output


# --- sign-in ---------------------------------------------------------------------------

def browser(url: str) -> None:
    """The user consenting: Microsoft redirects to the loopback with a code and the same state."""
    query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    target = f"{query['redirect_uri'][0].replace('localhost', '127.0.0.1')}/?code=the-code&state={query['state'][0]}"
    threading.Thread(target=lambda: urllib.request.urlopen(target, timeout=5).read(), daemon=True).start()


@pytest.fixture
def consenting(graph):
    graph.route("POST", "/login/token", {"access_token": "at-1", "refresh_token": "rt-1", "expires_in": 3600, "scope": "Mail.Read"})
    graph.route("GET", "/v1.0/me", {"mail": None, "userPrincipalName": "me@hotmail.test"})
    return graph


def test_consent_returns_the_profile(consenting):
    assert outlook.profile_address(outlook.consent("hotmail", "read", None, browser, timeout=10)) == "me@hotmail.test"


def test_consent_sends_the_pkce_verifier(consenting):
    outlook.consent("hotmail", "read", None, browser, timeout=10)
    assert "code_verifier" in urllib.parse.parse_qs(consenting.calls("POST", "/login/token")[0]["body"])


def test_consent_stores_the_access_level(consenting):
    outlook.consent("hotmail", "read", None, browser, timeout=10)
    assert outlook.access("hotmail") == "read"


def test_consent_rejects_a_foreign_state(consenting):
    def forged(url: str) -> None:
        redirect = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["redirect_uri"][0].replace("localhost", "127.0.0.1")
        threading.Thread(target=lambda: urllib.request.urlopen(f"{redirect}/?code=x&state=forged", timeout=5).read(), daemon=True).start()

    with pytest.raises(click.ClickException, match="did not match"):
        outlook.consent("hotmail", "read", None, forged, timeout=10)


def test_connect_flow_registers_an_outlook_account(consenting):
    ec.outlook_connect_flow("hotmail", "read", timeout=10, open_browser=browser)
    assert ec.load_config()["accounts"]["hotmail"] == {"address": "me@hotmail.test", "provider": "outlook"}


def test_connect_flow_reports_done(consenting):
    ec.outlook_connect_flow("hotmail", "read", timeout=10, open_browser=browser)
    assert ec.read_connect_state()["step"] == "done"


# --- reading ---------------------------------------------------------------------------

def test_list_inbox_asks_graph_newest_first(account):
    account.route("GET", "/v1.0/me/mailFolders/inbox/messages", {"value": [MESSAGE]})
    run("list", "INBOX")
    assert account.calls("GET", "/v1.0/me/mailFolders/inbox/messages")[0]["query"]["$orderby"] == ["receivedDateTime desc"]


def test_list_prints_the_message(account):
    account.route("GET", "/v1.0/me/mailFolders/inbox/messages", {"value": [MESSAGE]})
    assert "Quote" in run("list", "INBOX").output


def test_requests_ask_for_immutable_ids(account):
    account.route("GET", "/v1.0/me/mailFolders/inbox/messages", {"value": []})
    run("list", "INBOX")
    assert account.requests[0]["headers"]["Prefer"] == 'IdType="ImmutableId"'


def test_list_since_filters_server_side(account):
    account.route("GET", "/v1.0/me/mailFolders/sentitems/messages", {"value": []})
    run("list", "sent", "--since", "2026-12-01T00:00:00+00:00")
    assert account.calls("GET", "/v1.0/me/mailFolders/sentitems/messages")[0]["query"]["$filter"] == ["receivedDateTime ge 2026-12-01T00:00:00Z"]


def test_list_follows_next_link(account):
    nxt = account.base + "/v1.0/me/mailFolders/inbox/messages/page2"
    account.route("GET", "/v1.0/me/mailFolders/inbox/messages", {"value": [MESSAGE], "@odata.nextLink": nxt})
    account.route("GET", "/v1.0/me/mailFolders/inbox/messages/page2", {"value": [{**MESSAGE, "id": "AAMk-2"}]})
    assert len(json.loads(run("list", "INBOX", "--json").output)) == 2


def test_list_resolves_a_folder_path(account):
    account.route("GET", "/v1.0/me/mailFolders", {"value": [{"id": "F1", "displayName": "Projects", "childFolderCount": 1}]})
    account.route("GET", "/v1.0/me/mailFolders/F1/childFolders", {"value": [{"id": "F2", "displayName": "House", "childFolderCount": 0}]})
    account.route("GET", "/v1.0/me/mailFolders/F2/messages", {"value": []})
    run("list", "Projects/House")
    assert account.calls("GET", "/v1.0/me/mailFolders/F2/messages") != []


def test_search_sends_kql(account):
    account.route("GET", "/v1.0/me/messages", {"value": []})
    run("search", "from:ann has:attachment")
    assert account.calls("GET", "/v1.0/me/messages")[0]["query"]["$search"] == ['"from:ann hasattachments:true"']


def test_search_results_carry_immutable_ids(account):
    account.route("GET", "/v1.0/me/messages", {"value": [{**MESSAGE, "id": "rest-1"}]})
    account.route("POST", "/v1.0/me/translateExchangeIds", {"value": [{"sourceId": "rest-1", "targetId": "AAkA-immutable"}]})
    assert json.loads(run("search", "quote", "--json").output)[0]["id"] == "AAkA-immutable"


def test_snippet_is_one_line():
    assert outlook.summary({**MESSAGE, "bodyPreview": "Hello\r\n\r\nWorld"}, "hotmail")["snippet"] == "Hello World"


def test_search_refuses_an_operator_outlook_lacks(account):
    assert "no equivalent" in run("search", "is:unread").output


def test_read_prints_the_plain_text_body(account):
    account.route("GET", "/v1.0/me/messages/AAMk-1", MESSAGE)
    account.route("GET", "/v1.0/me/messages/AAMk-1/attachments", {"value": []})
    assert "Here is the quote." in run("read", "AAMk-1").output


def test_read_asks_graph_for_text(account):
    account.route("GET", "/v1.0/me/messages/AAMk-1", MESSAGE)
    run("read", "AAMk-1")
    assert 'outlook.body-content-type="text"' in account.calls("GET", "/v1.0/me/messages/AAMk-1")[0]["headers"]["Prefer"]


def test_attachments_are_saved(account, tmp_path):
    account.route("GET", "/v1.0/me/messages/AAMk-1/attachments", {"value": [{"id": "att1", "name": "quote.pdf", "contentType": "application/pdf", "size": 3}]})
    account.route("GET", "/v1.0/me/messages/AAMk-1/attachments/att1/$value", (200, b"PDF", {}))
    run("attachments", "AAMk-1", "--out", str(tmp_path / "out"))
    assert (tmp_path / "out" / "quote.pdf").read_bytes() == b"PDF"


def test_mailboxes_lists_counts(account):
    account.route("GET", "/v1.0/me/mailFolders", {"value": [{"id": "F1", "displayName": "Inbox", "totalItemCount": 12, "unreadItemCount": 3}]})
    assert "Inbox  12 msgs, 3 unread" in run("mailboxes").output


def test_throttled_call_is_retried(account):
    account.route("GET", "/v1.0/me/mailFolders/inbox/messages", (429, {"error": {"code": "TooManyRequests"}}, {"Retry-After": "0"}), {"value": [MESSAGE]})
    assert "Quote" in run("list", "INBOX").output


def test_graph_error_is_one_line(account):
    account.route("GET", "/v1.0/me/messages/nope", (404, {"error": {"code": "ErrorItemNotFound", "message": "Not found."}}, {}))
    assert "ErrorItemNotFound: Not found." in run("read", "nope").output


# --- writing ---------------------------------------------------------------------------

def test_send_dry_run_calls_nothing(account):
    run("send", "bob@example.com", "--subject", "Hi", "--body", "Hello")
    assert account.requests == []


def test_send_creates_then_sends(account):
    account.route("POST", "/v1.0/me/messages", {"id": "D1"})
    run("send", "bob@example.com", "--subject", "Hi", "--body", "Hello", "--yes")
    assert [(r["method"], r["path"]) for r in account.requests] == [("POST", "/v1.0/me/messages"), ("POST", "/v1.0/me/messages/D1/send")]


def test_send_body_is_plain_text(account):
    account.route("POST", "/v1.0/me/messages", {"id": "D1"})
    run("send", "bob@example.com", "--subject", "Hi", "--body", "Hello", "--yes")
    assert json.loads(account.calls("POST", "/v1.0/me/messages")[0]["body"])["body"] == {"contentType": "Text", "content": "Hello"}


def test_send_attaches_files(account, tmp_path):
    account.route("POST", "/v1.0/me/messages", {"id": "D1"})
    (tmp_path / "q.pdf").write_bytes(b"PDF")
    run("send", "bob@example.com", "--subject", "Hi", "--body", "x", "--attach", str(tmp_path / "q.pdf"), "--yes")
    assert json.loads(account.calls("POST", "/v1.0/me/messages/D1/attachments")[0]["body"])["contentBytes"] == base64.b64encode(b"PDF").decode()


def test_send_refuses_an_oversized_file_before_any_call(account, tmp_path, monkeypatch):
    monkeypatch.setattr(outlook, "INLINE_ATTACHMENT_MAX", 2)
    (tmp_path / "big.bin").write_bytes(b"xyz")
    run("send", "bob@example.com", "--subject", "Hi", "--body", "x", "--attach", str(tmp_path / "big.bin"), "--yes")
    assert account.requests == []


def test_send_draft_does_not_send(account):
    account.route("POST", "/v1.0/me/messages", {"id": "D1"})
    run("send", "bob@example.com", "--subject", "Hi", "--body", "Hello", "--draft")
    assert account.calls("POST", "/v1.0/me/messages/D1/send") == []


def test_read_only_account_cannot_send(read_only):
    assert "read-only in Outlook" in run("send", "bob@example.com", "--subject", "Hi", "--body", "x", "--yes").output


def test_reply_builds_on_create_reply(account):
    account.route("GET", "/v1.0/me/messages/AAMk-1", MESSAGE)
    account.route("POST", "/v1.0/me/messages/AAMk-1/createReply", {"id": "R1"})
    run("reply", "AAMk-1", "--body", "Thanks", "--yes")
    assert [(r["method"], r["path"]) for r in account.requests[-3:]] == [
        ("POST", "/v1.0/me/messages/AAMk-1/createReply"), ("PATCH", "/v1.0/me/messages/R1"), ("POST", "/v1.0/me/messages/R1/send")]


def test_reply_keeps_the_original_cc(account):
    account.route("GET", "/v1.0/me/messages/AAMk-1", MESSAGE)
    account.route("POST", "/v1.0/me/messages/AAMk-1/createReply", {"id": "R1"})
    run("reply", "AAMk-1", "--body", "Thanks", "--yes")
    assert json.loads(account.calls("PATCH", "/v1.0/me/messages/R1")[0]["body"])["ccRecipients"] == [{"emailAddress": {"address": "cc@example.com"}}]


def test_reply_draft_is_not_sent(account):
    account.route("GET", "/v1.0/me/messages/AAMk-1", MESSAGE)
    account.route("POST", "/v1.0/me/messages/AAMk-1/createReply", {"id": "R1"})
    run("reply", "AAMk-1", "--body", "Thanks", "--draft")
    assert account.calls("POST", "/v1.0/me/messages/R1/send") == []


# --- drafts ---------------------------------------------------------------------------

DRAFT = {**MESSAGE, "id": "D1", "hasAttachments": False, "isRead": True}


def test_drafts_lists_the_drafts_folder(account):
    account.route("GET", "/v1.0/me/mailFolders/drafts/messages", {"value": [DRAFT]})
    account.route("GET", "/v1.0/me/messages/D1", DRAFT)
    assert json.loads(run("drafts", "--json").output)[0]["draft_id"] == "D1"


def test_draft_send_sends_it(account):
    account.route("GET", "/v1.0/me/messages/D1", DRAFT)
    run("draft-send", "D1", "--yes")
    assert account.calls("POST", "/v1.0/me/messages/D1/send") != []


def test_draft_update_patches_only_the_subject(account):
    account.route("GET", "/v1.0/me/messages/D1", DRAFT)
    run("draft-update", "D1", "--subject", "New", "--keep-attachments", "--yes")
    assert json.loads(account.calls("PATCH", "/v1.0/me/messages/D1")[0]["body"]) == {"subject": "New"}


def test_draft_update_drops_attachments_without_keep(account):
    account.route("GET", "/v1.0/me/messages/D1", {**DRAFT, "hasAttachments": True})
    account.route("GET", "/v1.0/me/messages/D1/attachments", {"value": [{"id": "att1", "name": "old.pdf"}]})
    run("draft-update", "D1", "--subject", "New", "--yes")
    assert account.calls("DELETE", "/v1.0/me/messages/D1/attachments/att1") != []


def test_draft_delete_deletes_it(account):
    account.route("GET", "/v1.0/me/messages/D1", DRAFT)
    run("draft-delete", "D1", "--yes")
    assert account.calls("DELETE", "/v1.0/me/messages/D1") != []


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, *sys.argv[1:]]))
