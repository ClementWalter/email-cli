---
name: email-cli
description: Read, search and send the user's email from the terminal via the bundled `email` command, the same commands on every machine. Three backends behind one CLI - the Gmail API with a per-account OAuth token (works from any machine, fast search with Gmail query syntax), Microsoft Graph for Outlook / Hotmail / Microsoft 365 accounts (any machine, one browser sign-in, nothing to configure) and macOS Mail.app over JavaScript for Automation (for the non-Google accounts Gmail cannot serve, e.g. iCloud; macOS only; launches Mail). Accounts are names mapped in ~/.config/email-cli/config.json and differ per machine, so run `email accounts` before passing `-a` and never guess a name; `--backend auto` picks Outlook for an account connected with `connect --outlook`, Gmail when a token exists, else Mail.app, and never falls back from Gmail or Outlook to Mail.app. Commands - `email accounts`, `email mailboxes`, `email list <mailbox>`, `email search "<query>"`, `email read <id>`, `email attachments <id> --out DIR`, `email send <to> --subject ... --yes` (`--draft` saves a new Gmail draft instead), `email reply <id> --yes` (threaded reply; `--draft` saves it as a Gmail draft in the thread instead), and Gmail drafts - `email drafts [-q QUERY]`, `email draft-show <draft_id>`, `email draft-update <draft_id> --file draft.md --yes` (keeps thread and reply headers), `email draft-delete <draft_id>... --yes`, `email draft-send <draft_id>... --yes` (sends drafts as stored, in their thread). `send`/`reply` take `--file <draft.md>` instead of `--body` to reflow a hard-wrapped Markdown draft into normal email paragraphs. Every read supports --json. Use when the user wants to read, find, or answer email, save an attachment, or a heartbeat needs a mailbox as data.
---

# email-cli

## How to invoke

`email` is on `$PATH`, linked into `~/.local/bin` by
`uv run claudine/scripts/link_clis.py`; otherwise run `<skill-dir>/bin/email`
from this repo. Every command has `-h` with examples.

## Authentication

Accounts live in `~/.config/email-cli/config.json`:

```json
{"default_account": "default",
 "accounts": {"default": {"address": "alice@example.com", "mailapp": "Google"}}}
```

`default_account` is used when `-a` is omitted; `mailapp` is the account's name
in Mail.app. Without that file no account is known and every command stops with
`unknown account`.

- **Gmail backend:** `email auth login -a <name>` once, in a browser. It asks
  for an access level (or takes `--access read|write`): `read` grants
  `gmail.readonly` only, so Google refuses any send or draft write and `send`,
  `reply` and `draft-update`/`draft-delete`/`draft-send` stop with a "read-only" error;
  `write` grants `gmail.modify` and `gmail.compose`. `email accounts` shows each
  token's level. The token is saved under
  `~/.config/email-cli/accounts/<name>/token.json` and reuses gdrive-cli's OAuth
  client (`client_secret.json`).
- **Vault:** the token is a working copy of the `claudine-secret` broker's
  credential (1Password vault), so a box restores it without a browser.
  `email auth-status -a <name> --json` reports source and pending sync without
  secrets; `email auth-sync -a <name> --json` imports a local token or retries a
  pending sync (exit 3 while still pending). Both also exist as `auth status` /
  `auth sync`. Source `local` means the token exists but its vault sync is
  unverified.
- **Outlook backend:** `email connect --outlook -a <name> [--access read|write]`
  (detached, like Google's) or `email auth login --outlook -a <name>`
  (foreground). Microsoft's page opens; the user signs in and clicks Accept.
  Nothing to set up first: a public Microsoft client ID is built in
  (`MICROSOFT_CLIENT_ID` or `~/.config/email-cli/microsoft_client.json`
  `{"client_id": ...}` override it). `read` grants `Mail.Read`; `write` adds
  `Mail.ReadWrite` and `Mail.Send`. The token is saved under
  `~/.config/email-cli/accounts/<name>/outlook-token.json` (vault account
  `<name>-outlook`), refreshed on use; the account gets `"provider": "outlook"`
  in config.json. A work or school account whose IT only allows approved apps
  fails with an "administrator" error: that is the user's IT to unblock.
- **Mail.app backend:** no auth of its own; it uses the accounts Mail.app has.
- **Without a terminal (Claude Desktop extension):** `email google-setup` prints
  the one-time Google Cloud steps (own project, Gmail API, consent screen,
  Desktop app OAuth client) for Claude to walk the user through in Chrome, plus
  what is configured here. The OAuth client comes from `GOOGLE_CLIENT_ID`
  + `GOOGLE_CLIENT_SECRET` or `GOOGLE_CLIENT_FILE` (the extension's
  settings), `--client-file`, `~/.config/email-cli/client_secret.json`,
  gdrive-cli's, or the newest `client_secret_*.json` in Downloads (copied
  privately on `connect`). `email connect [-a NAME] [--access read|write]`
  opens Google's sign-in page from a detached helper and returns at once (the
  page waits 10 minutes); `email connect-status` tells waiting / done / failed.
  It saves the token like `auth login` and adds the account (with its address)
  to config.json, the first one becoming the default. `email connect -a icloud
  --mailapp iCloud` registers a Mail.app account instead (macOS).

## Output conventions

Reads print compact text, one line per message, by default; `--json` gives
structured records for scripts. Diagnostics and warnings go
to stderr (`-v` for INFO logs), so `email … --json | jq` always parses. `send`,
`reply`, `draft-update`, `draft-delete` and `draft-send` are dry runs that print what would be
sent unless `--yes`.

Ids: Gmail ids are Gmail's message ids. Outlook ids are Graph's immutable ids
(they survive a move between folders); an Outlook draft id is its message id.
Mail.app ids are
`<account>:<mailbox path>:<id>` and `read` / `attachments` infer the backend
from that shape. Both are stable for a caller's own state. Draft ids are Gmail's
draft ids (`r-...`), not message ids.

## Commands

```bash
# Read
email accounts                                        # names, addresses, which backend each gets here
email mailboxes -a default                            # Gmail labels, or Mail.app mailboxes (recursive, with counts)
email list "Projects/House" -a default --since 2026-04-01 --limit 20
email list sent -a <account> --since 2026-10-01       # the account's own sent folder, whatever its locale name
email search "from:alice newer_than:90d" -a default   # Gmail query syntax
email search "invoice" -a default --since 2026-01-01  # Gmail full-text search
email search "invoice" -a icloud --mailbox INBOX --in body --since 2026-09-01   # Mail.app-only account
email read 18f3a2b9c0d1e2f3 -a default                # Gmail id
email read "Google:Projects/House:1234" -a default    # Mail.app id, backend inferred from the shape
email attachments 18f3a2b9c0d1e2f3 -a default --out ~/Downloads/quotes
email drafts -a default                               # Gmail drafts: date, draft id, thread, To, subject, attachments
email drafts -a default -q "to:alice" --json          # filter with Gmail query syntax
email draft-show r-1234567890 -a default              # headers, body, attachments of one draft

# Write (dry run unless --yes)
email send alice@example.com --subject "..." --body "..." -a default --yes
email send alice@example.com --subject "..." --file draft.md -a default --yes   # reflows a hard-wrapped Markdown draft
email reply 18f3a2b9c0d1e2f3 --file draft.md -a default --yes                   # threaded reply
email reply 18f3a2b9c0d1e2f3 --file draft.md --attach pv.pdf -a default --draft # saved as a Gmail draft in the thread
email send alice@example.com --subject "Devis" --file draft.md --attach devis.pdf -a default --draft # new Gmail draft, not sent
email draft-update r-1234567890 --file draft.md -a default --keep-attachments --yes   # new body, same thread
email draft-update r-1234567890 --subject "Re: quote v2" --attach pv.pdf -a default --yes
email draft-delete r-1234567890 r-0987654321 -a default --yes
email draft-send r-1234567890 r-0987654321 -a default --yes     # sends drafts as stored, same thread
email auth login -a default --access read

# Outlook / Hotmail / Microsoft 365 (same commands once connected)
email connect --outlook -a hotmail --access write     # browser sign-in, returns at once; then `email connect-status`
email list INBOX -a hotmail --since 2026-12-01
email search "from:alice newer_than:30d has:attachment" -a hotmail   # rewritten to Outlook's search syntax
email reply AAMkAD... --file draft.md -a hotmail --draft             # reply draft in the conversation
```

## Recipes

```bash
# What did Alice send me this quarter?
email search "from:alice after:2026/07/01" -a default --json | jq '.[] | {id, subject, ts}'

# Save the attachments of the latest matching quote
id=$(email search "subject:quote has:attachment" -a default --limit 1 --json | jq -r '.[0].id')
email attachments "$id" -a default --out ~/Downloads/quotes

# Answer a thread from a Markdown draft, reviewed in Gmail before it leaves
email reply "$id" --file draft.md -a default --draft

# What did I send from one account this week? (name from `email accounts`)
email list sent -a <account> --since 2026-10-20
```

## Gotchas

**`--file` vs `--body`.** A Markdown draft wrapped at ~78 chars for
readability, sent verbatim, lands with line breaks in the middle of sentences.
`--file` joins each paragraph back onto one line (headings/list items/
blockquotes keep their own line) before sending; `--body`/stdin are sent as-is,
so compose those already unwrapped.

**`reply` needs the original.** On Gmail it fetches the original's
Message-ID/References/threadId and sets them on the outgoing message; on
Mail.app it hands off to Mail's own `reply` command, so `--to`/`--subject` are
not accepted for that backend (Mail.app already sets them from the original).

**Drafts are Gmail and Outlook.** On Outlook a draft is a message of the Drafts
folder: `draft-update` patches only the fields given (attachments still
dropped unless `--keep-attachments`), `draft-delete` moves it to Deleted
Items, `draft-send` sends it. The rest of this paragraph is Gmail's behaviour. `drafts` lists, `draft-show` prints one,
`draft-update` rewrites one in place, `draft-delete` removes one or more
permanently (not via Trash), `draft-send` sends one or more exactly as stored
(recipients, thread, attachments, HTML) and Gmail then drops them from the
drafts; every id is read before anything is sent, so an unknown id sends nothing. Take draft ids from `email drafts` (or from
`email reply --draft`, which prints the id it creates). `draft-update` keeps
whatever it is not told to change: To/Cc/Subject/From/Bcc, the body (when
neither `--body` nor `--file` is given; stdin is never read), and the thread,
since the Gmail threadId and the In-Reply-To/References headers are copied
over, so a reply draft stays a reply. Attachments are the exception: the
existing ones are dropped unless `--keep-attachments` is passed; the dry run
lists kept, added and dropped files, so read it first. The body is rewritten as
plain text, so an HTML draft composed in Gmail loses its formatting once
updated. Mail.app accounts get a clear error: Mail.app has no scriptable draft
store.

**Backends.**

| backend | needs                                           | strengths                                    | limits                                                                                                                                                                                   |
| ------- | ----------------------------------------------- | -------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| gmail   | `email auth login -a <name>` once, in a browser | any machine, Gmail search, fast, attachments | Google accounts only                                                                                                                                                                     |
| outlook | `email connect --outlook -a <name>` once         | any machine, server-side search, attachments | search is Outlook's: `from:`, `to:`, `subject:`, words; `newer_than:`, `after:`, `before:`, `has:attachment`, `filename:` are rewritten; `is:`, `label:`, `in:`... are refused (use `--mailbox`, `--since`); attachments sent up to 3 MB each |
| mailapp | macOS with Mail.app and its accounts            | every account Mail.app has                   | Mac only; `--in body` reads each body (refused past 500 candidates, so bound it with `--since` and a mailbox); on an account with a Gmail token it runs through the Gmail API instead |

`auto` = outlook for an account with `"provider": "outlook"` (mailapp on a Mac
when its Outlook token is missing and it has a Mail.app account), gmail when
`~/.config/email-cli/accounts/<name>/token.json` exists, else mailapp on macOS. Mail.app is the
backend of last resort, used only when the account asked for has no other way
in: driving it launches Mail on the user's screen. A Gmail failure (timeout,
429/5xx, dead token) is reported as an error, never retried through Mail.app.
A Mail.app account syncing from `imap.gmail.com` is a Google account: `auto`
warns while it has no token, so connect it with `email auth login -a <name>`. The IMAP hosts are cached in
`~/.config/email-cli/mailapp-servers.json`, written by `connect --mailapp`;
`email accounts` reads the cache and never asks Mail.

**For a Google account, Gmail is the rule, not a preference**: it is about 30x
faster on searches and sees messages Mail.app has not synced. Do not force
`--backend mailapp` on a Google account; if one has no token yet, run
`email auth login -a <name>` once instead.

**Dead Gmail token in an unattended run.** `stored Gmail grant for <name> is
dead` means the token was revoked or expired; only `email auth login -a <name>`
(a browser consent) restores it, so a heartbeat cannot fix it. Report it to the
user as an action item with that exact command and move on without that
account. Do not hand-roll `osa run 'tell application "Mail" ...'` around the
CLI, and do not pass `--backend mailapp` to work around it.

**Sent mail.** `list sent` / `search --mailbox sent` resolve to each account's
real sent folder, whatever its locale name (`Messages envoyés`, `Sent Mail`,
`Éléments envoyés`...), so don't guess it. An account can also carry a legacy
`Sent Items` that is not the live one. An iCloud account that exposes no
mailboxes to Mail.app makes `sent` fail with the account's top-level list. On
Gmail `sent` is the `SENT` label.

## Not this tool

Deciding what an email means. It returns headers, bodies and files; the
judgement belongs to the caller.
