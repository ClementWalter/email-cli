"""Outlook backend: Microsoft sign-in and the Microsoft Graph mail calls behind `email`.

Covers personal (outlook.com, hotmail.com, live.com) and Microsoft 365 accounts through
the `common` endpoint. Sign-in is the installed-app loopback flow with PKCE against a
public client (no secret). Every Graph request asks for immutable ids, so a message
keeps its id when it moves between folders.
"""

from __future__ import annotations

import base64
import datetime as dt
import email.utils
import hashlib
import json
import logging
import mimetypes
import os
import pathlib
import re
import secrets
import select
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

import click

import email_auth_store as auth_store

log = logging.getLogger("email.outlook")

LOGIN = "https://login.microsoftonline.com/common/oauth2/v2.0"
GRAPH = os.environ.get("EMAIL_GRAPH_BASE", "https://graph.microsoft.com/v1.0")
# Chosen at sign-in, like Gmail: a read token is refused by Microsoft on send and draft writes.
ACCESS_SCOPES = {
    "read": ["offline_access", "User.Read", "Mail.Read"],
    "write": ["offline_access", "User.Read", "Mail.ReadWrite", "Mail.Send"],
}
CLIENT_ID_ENV = "MICROSOFT_CLIENT_ID"
CONFIG_DIR = pathlib.Path.home() / ".config" / "email-cli"
# A public client (no secret, ID meant to ship in apps): it lets anyone sign in without
# registering an app with Microsoft. MICROSOFT_CLIENT_ID or a config file overrides it.
DEFAULT_CLIENT_ID = "8d952379-27ee-4511-b3e2-2e8bfb481c09"
TIMEOUT_S = 30
# Exchange throttles with 429/503 and a Retry-After; past this wait the call fails.
MAX_RETRY_AFTER_S = 60
RETRIES = 3
# Graph's limit for an attachment sent inline in one request.
INLINE_ATTACHMENT_MAX = 3 * 1024 * 1024
SUMMARY_FIELDS = "id,conversationId,parentFolderId,receivedDateTime,from,toRecipients,subject,bodyPreview,isRead"
# Folder names a caller may use whatever the mailbox language; Graph knows them by these.
WELL_KNOWN = {"inbox": "inbox", "sent": "sentitems", "sentitems": "sentitems", "drafts": "drafts", "trash": "deleteditems",
              "deleteditems": "deleteditems", "junk": "junkemail", "spam": "junkemail", "junkemail": "junkemail",
              "archive": "archive", "outbox": "outbox"}


# --- client and tokens ------------------------------------------------------------

def client_id() -> str:
    """The public client ID: MICROSOFT_CLIENT_ID, then ~/.config/email-cli/microsoft_client.json, then the built-in one."""
    value = os.environ.get(CLIENT_ID_ENV, "").strip()
    if value:
        return value
    try:
        value = str(json.loads((CONFIG_DIR / "microsoft_client.json").read_text()).get("client_id", "")).strip()
    except (OSError, ValueError):
        value = ""
    return value or DEFAULT_CLIENT_ID


def token_path(account: str) -> pathlib.Path:
    if not account or account in (".", "..") or "/" in account or "\\" in account:
        raise click.ClickException("Invalid account name")
    return CONFIG_DIR / "accounts" / account / "outlook-token.json"


def vault_account(account: str) -> str:
    """Vault entry of the Outlook token, apart from the account's Gmail token."""
    return f"{account}-outlook"


def has_token(account: str) -> bool:
    path = token_path(account)
    if not path.exists():
        auth_store.restore(path, "email", vault_account(account))
    return path.exists()


def access(account: str) -> str | None:
    """`read` or `write` from the stored token; None without one."""
    path = token_path(account)
    return json.loads(path.read_text()).get("access") if path.exists() else None


def save_token(account: str, document: dict) -> None:
    auth_store.save(token_path(account), document, "email", vault_account(account))


def post_form(url: str, form: dict) -> dict:
    """A token endpoint call; Microsoft's error description replaces the HTTP error."""
    request = urllib.request.Request(url, data=urllib.parse.urlencode(form).encode(),
                                     headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_S) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as exc:
        try:
            err = json.loads(exc.read())
        except ValueError:
            err = {}
        raise click.ClickException(f"Microsoft sign-in: {err.get('error_description', '').splitlines()[0] if err.get('error_description') else exc}")


def token_document(response: dict, access_level: str, cid: str) -> dict:
    return {"access_token": response["access_token"], "refresh_token": response.get("refresh_token"),
            "expires_at": int(time.time()) + int(response.get("expires_in", 3600)), "scope": response.get("scope", ""),
            "access": access_level, "client_id": cid}


def access_token(account: str) -> str:
    """A valid access token, refreshed (and its rotated refresh token saved) when near expiry."""
    if not has_token(account):
        raise click.ClickException(f"account {account!r} is not signed in to Outlook; run `email connect --outlook -a {account}`")
    doc = json.loads(token_path(account).read_text())
    if doc.get("expires_at", 0) - 60 > time.time():
        return doc["access_token"]
    if not doc.get("refresh_token"):
        raise click.ClickException(f"the Outlook sign-in of {account!r} expired; run `email connect --outlook -a {account}`")
    cid = doc.get("client_id") or client_id()
    response = post_form(f"{LOGIN}/token", {"client_id": cid, "grant_type": "refresh_token", "refresh_token": doc["refresh_token"],
                                            "scope": " ".join(ACCESS_SCOPES[doc.get("access", "read")])})
    fresh = token_document(response, doc.get("access", "read"), cid)
    # Microsoft may omit a rotated refresh token; the previous one then stays valid.
    fresh["refresh_token"] = fresh["refresh_token"] or doc["refresh_token"]
    save_token(account, fresh)
    return fresh["access_token"]


def require_write(account: str) -> None:
    """Refuse before any request: Microsoft would reject it with a bare 403."""
    if access(account) == "read":
        raise click.ClickException(f"account {account!r} is read-only in Outlook: it cannot send or change drafts "
                                   f"(`email connect --outlook -a {account} --access write` grants write access)")


# --- sign-in -------------------------------------------------------------------------

def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def authorization_url(cid: str, redirect: str, scopes: list[str], state: str, verifier: str, login_hint: str | None) -> str:
    params = {"client_id": cid, "redirect_uri": redirect, "response_type": "code", "response_mode": "query",
              "scope": " ".join(scopes), "prompt": "select_account", "state": state,
              "code_challenge": b64url(hashlib.sha256(verifier.encode()).digest()), "code_challenge_method": "S256"}
    if login_hint:
        params["login_hint"] = login_hint
    return f"{LOGIN}/authorize?{urllib.parse.urlencode(params)}"


CONNECTED_PAGE = (b"<!doctype html><meta charset=utf-8><title>Email connected</title>"
                  b"<body style='font-family:system-ui;margin:3em'><h1>Done</h1><p>You can close this tab and go back to Claude.</p>")


def loopback_servers(received: dict) -> list[HTTPServer]:
    """One port on 127.0.0.1 and, where it is free, ::1: `localhost` may resolve to either."""

    class Redirect(BaseHTTPRequestHandler):
        def do_GET(self):
            query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if "code" not in query and "error" not in query:
                self.send_error(404)
                return
            received.update({k: v[0] for k, v in query.items()})
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(CONNECTED_PAGE)

        def log_message(self, *args):
            pass

    servers = [HTTPServer(("127.0.0.1", 0), Redirect)]

    class V6(HTTPServer):
        address_family = socket.AF_INET6

    try:
        servers.append(V6(("::1", servers[0].server_port), Redirect))
    except OSError:
        pass
    return servers


def consent(account: str, access_level: str, login_hint: str | None, on_url, timeout: float) -> dict:
    """Run the browser sign-in, store the token, and return the signed-in profile."""
    cid = client_id()
    received: dict = {}
    servers = loopback_servers(received)
    try:
        redirect = f"http://localhost:{servers[0].server_port}"
        state, verifier = secrets.token_urlsafe(16), secrets.token_urlsafe(48)
        on_url(authorization_url(cid, redirect, ACCESS_SCOPES[access_level], state, verifier, login_hint))
        deadline = time.monotonic() + timeout
        while not received and time.monotonic() < deadline:
            ready, _, _ = select.select(servers, [], [], 1)
            for server in ready:
                server.handle_request()
    finally:
        for server in servers:
            server.server_close()
    if not received:
        raise click.ClickException(f"no answer from Microsoft within {int(timeout)} s; call `connect` again")
    if received.get("state") != state:
        raise click.ClickException("the answer from Microsoft did not match this sign-in; call `connect` again")
    if "error" in received:
        raise click.ClickException(f"Microsoft refused: {received['error']}: {received.get('error_description', '')}".strip())
    response = post_form(f"{LOGIN}/token", {"client_id": cid, "grant_type": "authorization_code", "code": received["code"],
                                            "redirect_uri": redirect, "code_verifier": verifier,
                                            "scope": " ".join(ACCESS_SCOPES[access_level])})
    save_token(account, token_document(response, access_level, cid))
    return Graph(account).get("/me", params={"$select": "mail,userPrincipalName,displayName"})


def profile_address(me: dict) -> str:
    """`mail`, else the sign-in name: personal accounts often have no `mail`."""
    return (me.get("mail") or me.get("userPrincipalName") or "").strip()


# --- Graph -------------------------------------------------------------------------------

class Graph:
    """Microsoft Graph over urllib, with Retry-After honoured and errors as one line."""

    def __init__(self, account: str, base: str | None = None):
        self.account, self.base = account, base or GRAPH

    def call(self, method: str, path: str, params: dict | None = None, body=None, headers: dict | None = None, raw: bool = False):
        url = path if path.startswith("https://") or path.startswith("http://") else self.base + path
        if params:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params, quote_via=urllib.parse.quote)
        data = json.dumps(body).encode() if body is not None else None
        for attempt in range(RETRIES + 1):
            request = urllib.request.Request(url, data=data, method=method, headers={
                "Authorization": f"Bearer {access_token(self.account)}", "Prefer": 'IdType="ImmutableId"',
                **({"Content-Type": "application/json"} if data is not None else {}), **(headers or {})})
            try:
                with urllib.request.urlopen(request, timeout=TIMEOUT_S) as response:
                    payload = response.read()
                    if raw:
                        return payload
                    return json.loads(payload) if payload else {}
            except urllib.error.HTTPError as exc:
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                if exc.code in (429, 503) and attempt < RETRIES:
                    wait = min(float(retry_after or 2 ** attempt), MAX_RETRY_AFTER_S)
                    log.info("Outlook throttled (%s); retrying in %.0f s", exc.code, wait)
                    time.sleep(wait)
                    continue
                raise click.ClickException(f"Outlook: {graph_error(exc)}")
        raise click.ClickException("Outlook: still throttled after retries")

    def get(self, path: str, params: dict | None = None, headers: dict | None = None):
        return self.call("GET", path, params=params, headers=headers)

    def pages(self, path: str, params: dict | None, limit: int, headers: dict | None = None) -> list[dict]:
        """Follow @odata.nextLink until `limit` items."""
        out: list[dict] = []
        page = self.get(path, params, headers)
        while True:
            out.extend(page.get("value", []))
            nxt = page.get("@odata.nextLink")
            if len(out) >= limit or not nxt:
                return out[:limit]
            page = self.get(nxt, headers=headers)


def graph_error(exc: urllib.error.HTTPError) -> str:
    try:
        err = json.loads(exc.read()).get("error", {})
    except (ValueError, AttributeError):
        err = {}
    if exc.code == 403 and err.get("code") in ("ErrorAccessDenied", "Authorization_RequestDenied"):
        return f"{err.get('message', 'access denied')} (sign in again with `--access write` to send or change drafts)"
    return f"{err.get('code', exc.code)}: {err.get('message', exc.reason)}"


# --- folders -----------------------------------------------------------------------------

def folders(graph: Graph) -> list[dict]:
    """Every folder, depth first, with its slash-joined path."""
    out: list[dict] = []

    def walk(path: str, prefix: str) -> None:
        for f in graph.pages(path, {"$top": 100, "$select": "id,displayName,totalItemCount,unreadItemCount,childFolderCount"}, 10_000):
            name = prefix + f["displayName"]
            out.append({"path": name, "id": f["id"], "count": f.get("totalItemCount"), "unread": f.get("unreadItemCount")})
            if f.get("childFolderCount"):
                walk(f"/me/mailFolders/{f['id']}/childFolders", name + "/")

    walk("/me/mailFolders", "")
    return out


def folder_id(graph: Graph, mailbox: str) -> str:
    """A well-known name (INBOX, sent, drafts...) as is, else a folder path like "Projects/House"."""
    if mailbox.lower() in WELL_KNOWN:
        return WELL_KNOWN[mailbox.lower()]
    for f in folders(graph):
        if f["path"].lower() == mailbox.lower():
            return f["id"]
    raise click.ClickException(f"no Outlook folder {mailbox!r}; `email mailboxes` lists them")


# --- queries -----------------------------------------------------------------------------

def gmail_to_kql(query: str, now: dt.date | None = None) -> str:
    """Rewrite the Gmail operators Outlook spells differently; KQL's own (from:, to:, subject:) pass through."""
    today = now or dt.date.today()

    def days_ago(m: re.Match) -> str:
        n, unit = int(m.group(1)), m.group(2).lower()
        delta = {"d": n, "w": 7 * n, "m": 30 * n, "y": 365 * n}[unit]
        return f"received>={(today - dt.timedelta(days=delta)).isoformat()}"

    def date(op: str):
        return lambda m: f"received{op}{m.group(1).replace('/', '-')}"

    rules = [
        (r"\bnewer_than:(\d+)([dwmy])\b", days_ago),
        (r"\bafter:(\d{4}[/-]\d{1,2}[/-]\d{1,2})", date(">=")),
        (r"\bbefore:(\d{4}[/-]\d{1,2}[/-]\d{1,2})", date("<")),
        (r"\bhas:attachment\b", lambda m: "hasattachments:true"),
        (r"\bfilename:(\S+)", lambda m: f"attachment:{m.group(1)}"),
    ]
    for pattern, repl in rules:
        query = re.sub(pattern, repl, query, flags=re.IGNORECASE)
    return query


def unsupported_operator(query: str) -> str | None:
    """Gmail operators with no Outlook search equivalent; run as is they would match nothing."""
    m = re.search(r"(?<![\w.])-?(label|in|is|category|older_than|older|newer|larger|smaller|size|list|deliveredto|rfc822msgid):\S", query, re.IGNORECASE)
    return m.group(1) + ":" if m else None


# --- messages ----------------------------------------------------------------------------

def address(recipient: dict | None) -> str:
    ea = (recipient or {}).get("emailAddress") or {}
    name, mail = ea.get("name", ""), ea.get("address", "")
    return f"{name} <{mail}>" if name and mail and name != mail else mail or name


def addresses(recipients: list[dict] | None) -> str:
    return ", ".join(address(r) for r in recipients or [])


def recipients(value: str | None) -> list[dict]:
    """Graph recipients from a header-style list ("Ann <a@x.com>, b@y.com")."""
    return [{"emailAddress": {"address": mail, **({"name": name} if name else {})}}
            for name, mail in email.utils.getaddresses([value or ""]) if mail]


def timestamp(value: str | None) -> int | None:
    return int(dt.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()) if value else None


def summary(msg: dict, account: str, mailbox: str = "") -> dict:
    """The CLI's listing shape (email_cli.item) for one Graph message."""
    return {"id": msg["id"], "backend": "outlook", "account": account, "mailbox": mailbox, "ts": timestamp(msg.get("receivedDateTime")),
            "from": address(msg.get("from")), "to": addresses(msg.get("toRecipients")), "subject": msg.get("subject") or "",
            "snippet": " ".join((msg.get("bodyPreview") or "").split()), "unread": not msg.get("isRead", True)}


def items(graph: Graph, account: str, mailbox: str | None, limit: int, since: dt.datetime | None = None, query: str | None = None) -> list[dict]:
    """Newest first. Graph refuses $orderby next to $search, which already ranks by date."""
    base = f"/me/mailFolders/{folder_id(graph, mailbox)}/messages" if mailbox else "/me/messages"
    params: dict = {"$top": min(limit, 100), "$select": SUMMARY_FIELDS}
    if query:
        kql = gmail_to_kql(query)
        if since:
            kql += f" received>={since.date().isoformat()}"
        params["$search"] = f'"{kql.replace(chr(34), chr(39))}"'
    else:
        params["$orderby"] = "receivedDateTime desc"
        if since:
            params["$filter"] = f"receivedDateTime ge {since.astimezone(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}"
    found = graph.pages(base, params, limit)
    if query and found:
        # $search answers with mutable REST ids whatever the Prefer header; listings give immutable ones.
        ids = immutable_ids(graph, [m["id"] for m in found])
        found = [{**m, "id": ids.get(m["id"], m["id"])} for m in found]
    return [summary(m, account, mailbox or "") for m in found]


def immutable_ids(graph: Graph, rest_ids: list[str]) -> dict[str, str]:
    """REST id -> immutable id, so a message keeps one id whichever command found it."""
    out: dict[str, str] = {}
    for start in range(0, len(rest_ids), 1000):
        answer = graph.call("POST", "/me/translateExchangeIds", body={
            "inputIds": rest_ids[start:start + 1000], "sourceIdType": "restId", "targetIdType": "restImmutableEntryId"})
        out.update({r["sourceId"]: r["targetId"] for r in answer.get("value", []) if r.get("targetId")})
    return out


def attachment_list(graph: Graph, msg_id: str) -> list[dict]:
    rows = graph.pages(f"/me/messages/{msg_id}/attachments", {"$select": "id,name,contentType,size,isInline"}, 1000)
    return [{"filename": a.get("name"), "mimeType": a.get("contentType"), "size": a.get("size"), "attachmentId": a["id"]}
            for a in rows if a.get("@odata.type", "#microsoft.graph.fileAttachment") == "#microsoft.graph.fileAttachment"]


def read(graph: Graph, account: str, msg_id: str) -> dict:
    """One message with its plain-text body (Graph converts HTML) and attachment names."""
    msg = graph.get(f"/me/messages/{msg_id}", {"$select": SUMMARY_FIELDS + ",ccRecipients,bccRecipients,body,internetMessageId,hasAttachments"},
                    headers={"Prefer": 'IdType="ImmutableId", outlook.body-content-type="text"'})
    out = summary(msg, account)
    out.update(cc=addresses(msg.get("ccRecipients")), bcc=addresses(msg.get("bccRecipients")), thread_id=msg.get("conversationId"),
               body=((msg.get("body") or {}).get("content") or "").strip(), message_id=msg.get("internetMessageId", ""),
               attachments=attachment_list(graph, msg_id) if msg.get("hasAttachments") else [])
    return out


def save_attachments(graph: Graph, msg_id: str, out_dir: pathlib.Path) -> list[pathlib.Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    saved = []
    for att in attachment_list(graph, msg_id):
        target = out_dir / pathlib.Path(att["filename"] or att["attachmentId"]).name
        target.write_bytes(graph.call("GET", f"/me/messages/{msg_id}/attachments/{att['attachmentId']}/$value", raw=True))
        saved.append(target)
    return saved


# --- writing -----------------------------------------------------------------------------

def attach(graph: Graph, msg_id: str, files: list[pathlib.Path]) -> None:
    """Inline file attachments; callers run check_sizes first."""
    for path in files:
        graph.call("POST", f"/me/messages/{msg_id}/attachments", body={
            "@odata.type": "#microsoft.graph.fileAttachment", "name": path.name,
            "contentType": mimetypes.guess_type(path.name)[0] or "application/octet-stream",
            "contentBytes": base64.b64encode(path.read_bytes()).decode()})


def check_sizes(files: list[pathlib.Path]) -> None:
    """Refuse oversized files before a draft exists, so nothing is left half-built."""
    for path in files:
        if path.stat().st_size > INLINE_ATTACHMENT_MAX:
            raise click.ClickException(f"{path.name} is {path.stat().st_size // 1024} KB; Outlook takes attachments up to "
                                       f"{INLINE_ATTACHMENT_MAX // 1024 // 1024} MB from email-cli")


def create_draft(graph: Graph, to: str, subject: str, body: str, cc: str | None, files: list[pathlib.Path]) -> str:
    """A new message in Drafts with its attachments; sending it is a separate call."""
    check_sizes(files)
    msg = graph.call("POST", "/me/messages", body={"subject": subject, "body": {"contentType": "Text", "content": body},
                                                    "toRecipients": recipients(to), "ccRecipients": recipients(cc)})
    attach(graph, msg["id"], files)
    return msg["id"]


def create_reply(graph: Graph, msg_id: str, body: str, to: str | None, cc: str | None, subject: str | None, files: list[pathlib.Path]) -> str:
    """A reply draft in the original's conversation (Outlook sets In-Reply-To and References)."""
    check_sizes(files)
    draft = graph.call("POST", f"/me/messages/{msg_id}/createReply", body={})
    patch: dict = {"body": {"contentType": "Text", "content": body}}
    if to:
        patch["toRecipients"] = recipients(to)
    if cc is not None:
        patch["ccRecipients"] = recipients(cc)
    if subject:
        patch["subject"] = subject
    graph.call("PATCH", f"/me/messages/{draft['id']}", body=patch)
    attach(graph, draft["id"], files)
    return draft["id"]


def send_draft(graph: Graph, draft_id: str) -> None:
    graph.call("POST", f"/me/messages/{draft_id}/send", body={})


def drafts(graph: Graph, account: str, query: str | None, limit: int) -> list[dict]:
    rows = items(graph, account, "drafts", limit, query=query)
    return [draft_read(graph, account, r["id"]) for r in rows]


def draft_read(graph: Graph, account: str, draft_id: str) -> dict:
    """A draft in the shape `draft-show` prints (draft id = message id on Outlook)."""
    msg = read(graph, account, draft_id)
    return {**msg, "draft_id": draft_id, "message_id": draft_id, "in_reply_to": "", "references": ""}


def update_draft(graph: Graph, draft_id: str, to: str | None, cc: str | None, subject: str | None, body: str | None,
                 drop: list[dict], files: list[pathlib.Path]) -> None:
    """Patch only what changed; the draft keeps its conversation and reply headers."""
    check_sizes(files)
    patch: dict = {}
    if to is not None:
        patch["toRecipients"] = recipients(to)
    if cc is not None:
        patch["ccRecipients"] = recipients(cc)
    if subject is not None:
        patch["subject"] = subject
    if body is not None:
        patch["body"] = {"contentType": "Text", "content": body}
    if patch:
        graph.call("PATCH", f"/me/messages/{draft_id}", body=patch)
    for att in drop:
        graph.call("DELETE", f"/me/messages/{draft_id}/attachments/{att['attachmentId']}")
    attach(graph, draft_id, files)


def delete_message(graph: Graph, msg_id: str) -> None:
    graph.call("DELETE", f"/me/messages/{msg_id}")
