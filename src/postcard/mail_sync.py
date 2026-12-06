import locale
import logging
import re
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime
from email.utils import getaddresses, parseaddr, parsedate_to_datetime
from functools import lru_cache
from gettext import gettext as _

from .core.mime.message_parser import clock_format
from .core.models.account import Account
from .core.models.email import Email
from .core.models.folder import Folder, FolderRole

# Re-exported: callers reach MessageHeader through mail_sync, which is where it
# is built. It lives in core.models so core.store can accept one directly.
from .core.models.message_header import MessageHeader
from .core.net import MoveResult, graph_folders, graph_messages, graph_send
from .core.net.auth import Credential
from .core.net.graph_session import GraphSession
from .core.net.imap_session import (
    ATTR_NOSELECT,
    GMAIL_CAPABILITY,
    IDLE_CAPABILITY,
    FetchedHeader,
    ImapError,
    ImapSession,
    MailboxInfo,
    UidValidityError,
    decode_mailbox_name,
)
from .core.net.smtp_session import SmtpSession
from .core.store.database import Database
from .core.threader import NO_SUBJECT

logger = logging.getLogger(__name__)

# how many recent messages to pull per sync
RECENT_LIMIT = 50

# RFC 8058: the body is the whole request, and the server matches it verbatim.
ONE_CLICK_BODY = b"List-Unsubscribe=One-Click"

# Gmail nests its special folders under an unselectable "[Gmail]" container.
# It isn't a real mailbox, so it's hidden and its children sit at the top level.
NAMESPACE_ROOTS = ("[Gmail]", "[Google Mail]")


# How servers spell each role, in the order role_for_folder tries them: the
# first match wins, so "Sent/Drafts" is a sent mailbox rather than a drafts one.
# Word boundaries rather than a bare substring, so a mailbox the user named
# "Consent forms", "Presentations" or "Unsent Messages" isn't taken for Sent.
_ROLE_PATTERNS: tuple[tuple[re.Pattern[str], FolderRole], ...] = (
    (re.compile(r"^inbox$", re.IGNORECASE), FolderRole.INBOX),
    (re.compile(r"\bsent\b", re.IGNORECASE), FolderRole.SENT),
    (re.compile(r"\bdrafts?\b", re.IGNORECASE), FolderRole.DRAFTS),
    (re.compile(r"\b(trash|deleted|bin)\b", re.IGNORECASE), FolderRole.TRASH),
    (re.compile(r"\b(junk|spam)\b", re.IGNORECASE), FolderRole.JUNK),
    (re.compile(r"\b(archives?|all mail)\b", re.IGNORECASE), FolderRole.ARCHIVE),
    (re.compile(r"\b(starred|flagged)\b", re.IGNORECASE), FolderRole.STARRED),
)

# The canonical IMAP inbox name. Servers vary the casing, so this is the
# fallback rather than something to compare against -- see inbox_name.
INBOX_MAILBOX = "INBOX"

# Folders Postcard maintains itself rather than mirroring from the server.
# Outbox is local-only (prune_folders keeps it); Sent and Drafts are created on
# demand when the server has no folder of that role.
OUTBOX_FOLDER = "Outbox"
SENT_FOLDER = "Sent"
DRAFTS_FOLDER = "Drafts"


@dataclass
class SyncResult:
    folders: list[MailboxInfo] = field(default_factory=list)
    messages: list[MessageHeader] = field(default_factory=list)
    folder: str = INBOX_MAILBOX
    exists: int = 0  # total messages in the selected mailbox
    offset: int = 0  # how far back from the newest this fetch reached
    all_uids: set[str] | None = None  # authoritative UID snapshot for newest page
    unread_counts: dict[str, int] = field(default_factory=dict)  # by mailbox name
    uidvalidity: int | None = None  # what the UIDs above belong to; None on Graph


# How long a pooled connection may sit idle before it is probed with a NOOP.
# Back-to-back operations run on a socket the one before them just used, where
# the probe is pure latency; an idle connection may have been hung up on.
PROBE_IDLE_SECONDS = 10.0


@dataclass
class _Pooled:
    """One account's slot in the connection pool."""

    lock: threading.Lock = field(default_factory=threading.Lock)
    session: ImapSession | None = None
    used_at: float = 0.0
    # Bumped by close_sessions, so an operation still running against a dropped
    # account logs its connection out instead of storing it in a stale slot.
    generation: int = 0


_pool: dict[int, _Pooled] = {}
_pool_lock = threading.Lock()


@dataclass
class _GraphState:
    """What a Graph account keeps between operations, in place of a connection.

    Graph is stateless HTTP, so there is nothing to pool -- but a well-known
    folder's id never changes once it exists, and a delta link turns the next
    UID snapshot of a folder into a request for what changed instead of a walk
    over all of it. Which folders exist can still change, so well_known is
    only kept for good once graph_folders.is_complete accepts it.
    """

    lock: threading.Lock = field(default_factory=threading.Lock)
    well_known: dict[str, str] | None = None
    deltas: dict[str, graph_messages.DeltaState] = field(default_factory=dict)


# Guarded by _pool_lock, like the IMAP pool it sits beside.
_graph_states: dict[int, _GraphState] = {}


def _graph_state(account_id: int) -> _GraphState:
    with _pool_lock:
        return _graph_states.setdefault(account_id, _GraphState())


# RFC 2177 lets a server drop an IDLE left running for 30 minutes, so it is
# renewed well before that. A renewal is two short lines.
IDLE_RENEW_SECONDS = 20 * 60

# How often an account with no push -- Graph, or a server without IDLE -- is
# asked for its inbox instead.
PUSHLESS_POLL_SECONDS = 60

# The wait before reconnecting a watcher whose connection failed. It doubles
# per failure up to the cap, and resets once a connection is watching again.
WATCH_RETRY_SECONDS = 15
WATCH_RETRY_MAX_SECONDS = 15 * 60


class _InboxWatcher:
    """Calls on_change(account id), from its own thread, when an inbox changes.

    An IMAP account gets a connection of its own held in IDLE on the inbox:
    IDLE blocks the connection it runs on, so it can't be the pooled one. A
    Graph account, or a server without IDLE, offers no push a desktop client
    can receive, so it is polled instead. on_change also fires every time a
    connection starts watching, for whatever arrived while none was.

    The account is a snapshot and the thread touches neither the database nor
    GTK; credential_for is called on the thread, like every worker's.
    """

    def __init__(
        self,
        account: Account,
        credential_for: Callable[[Account], Credential | None],
        on_change: Callable[[int], object],
    ) -> None:
        self._account = account
        self._credential_for = credential_for
        self._on_change = on_change
        self._stop = threading.Event()
        self._session: ImapSession | None = None
        self._retry = WATCH_RETRY_SECONDS

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def stop(self) -> None:
        """Returns at once: the thread notices and exits on its own."""
        self._stop.set()
        session = self._session
        if session is not None:
            session.interrupt()

    def _changed(self) -> None:
        if not self._stop.is_set():
            self._on_change(self._account.id)

    def _run(self) -> None:
        if not self._account.is_graph:
            self._watch_idle()
        while not self._stop.wait(PUSHLESS_POLL_SECONDS):
            self._changed()

    def _watch_idle(self) -> None:
        """Returns once stopped, or once the server turns out to have no IDLE."""
        while not self._stop.is_set():
            try:
                if not self._idle_on_inbox():
                    return
            except Exception:
                if self._stop.is_set():
                    return
                logger.warning(
                    "lost the IDLE connection to %s (account %s); retrying in %d s",
                    self._account.imap_host,
                    self._account.email,
                    self._retry,
                    exc_info=True,
                )
            self._stop.wait(self._retry)
            self._retry = min(self._retry * 2, WATCH_RETRY_MAX_SECONDS)

    def _idle_on_inbox(self) -> bool:
        """Watch over one connection until stopped. False: the server has no
        IDLE. Raises when the connection fails."""
        account = self._account
        credential = self._credential_for(account)
        if credential is None:
            raise ImapError(f"no credential for {account.email}")
        session = ImapSession(
            account.imap_host, account.imap_port, account.imap_security
        )
        self._session = session
        try:
            session.connect()
            # stop() may have come before there was a socket to interrupt.
            if self._stop.is_set():
                return True
            session.sign_in(credential)
            session.refresh_capabilities()
            if not session.has_capability(IDLE_CAPABILITY):
                logger.info(
                    "%s has no IDLE; polling the inbox of %s instead",
                    account.imap_host,
                    account.email,
                )
                return False
            session.select(inbox_name(session.list_folders()))
            self._retry = WATCH_RETRY_SECONDS
            self._changed()
            while not self._stop.is_set():
                if session.idle(IDLE_RENEW_SECONDS):
                    self._changed()
        finally:
            self._session = None
            session.logout()
        return True


# One watcher per account, guarded by _pool_lock like the pool beside it.
_watchers: dict[int, _InboxWatcher] = {}


def watch_inboxes(
    accounts: Iterable[Account],
    credential_for: Callable[[Account], Credential | None],
    on_change: Callable[[int], object],
) -> None:
    """Keep one inbox watcher running per account in `accounts`, and no other.

    Idempotent, so it is safe to call whenever the accounts may have changed.
    on_change runs on a watcher thread with an account id; see _InboxWatcher.
    close_sessions stops watchers too, and the next call here restarts them.
    """
    wanted = {account.id: account for account in accounts}
    with _pool_lock:
        stale = [_watchers.pop(one) for one in list(_watchers) if one not in wanted]
        fresh = {
            one: _InboxWatcher(account, credential_for, on_change)
            for one, account in wanted.items()
            if one not in _watchers
        }
        _watchers.update(fresh)
    for watcher in stale:
        watcher.stop()
    for watcher in fresh.values():
        watcher.start()


def _signed_in(account: Account, credential: Credential) -> ImapSession:
    session = ImapSession(account.imap_host, account.imap_port, account.imap_security)
    session.connect()
    try:
        session.sign_in(credential)
    except Exception:
        # Connected but not authenticated: without this the server keeps the
        # half-open session until its own idle timeout.
        session.logout()
        raise
    return session


@contextmanager
def _pooled_session(account: Account, credential: Credential) -> Iterator[ImapSession]:
    """This account's IMAP connection, opened and signed in if it has none.

    A handshake plus a LOGIN per operation was most of the latency of a sync
    and nearly all of opening one message. imaplib is not re-entrant, so an
    operation holds the connection for its whole run; one that arrives while
    it is busy opens its own rather than queueing behind a sync.
    """
    with _pool_lock:
        entry = _pool.setdefault(account.id, _Pooled())
        generation = entry.generation

    is_pooled = entry.lock.acquire(blocking=False)
    session = None
    if is_pooled:
        with _pool_lock:
            session, entry.session = entry.session, None
            idle_seconds = time.monotonic() - entry.used_at
        if session is not None and idle_seconds > PROBE_IDLE_SECONDS:
            # Dropped rather than logged out: the LOGOUT would go to the very
            # socket that just failed to answer and block for the timeout again.
            session = session if session.is_alive() else None

    try:
        if session is None:
            session = _signed_in(account, credential)
            logger.debug("opened an IMAP connection for %s", account.email)
        else:
            logger.debug("reusing the IMAP connection for %s", account.email)

        try:
            yield session
        except Exception:
            # An interrupted command can leave a reply half-read on the socket.
            session.logout()
            raise

        is_kept = False
        with _pool_lock:
            if is_pooled and entry.generation == generation:
                entry.session = session
                entry.used_at = time.monotonic()
                is_kept = True
        if not is_kept:
            # A spare opened for a busy account, or one whose account went
            # while it worked. Logged out here, outside the pool lock.
            session.logout()
    finally:
        if is_pooled:
            entry.lock.release()


def close_sessions(account_id: int | None = None) -> None:
    """Drop pooled connections and stop inbox watchers -- one account's, or
    every one.

    Dropped rather than logged out: the caller is usually the main thread,
    where a LOGOUT to a server that stopped answering blocks for the socket
    timeout. The slot itself stays, so an operation already holding this
    account's connection keeps its lock and cannot open a second one beside it.
    """
    with _pool_lock:
        ids = list(_pool) if account_id is None else [account_id]
        watcher_ids = list(_watchers) if account_id is None else [account_id]
        watchers = [_watchers.pop(one) for one in watcher_ids if one in _watchers]
        if account_id is None:
            _graph_states.clear()
        else:
            _graph_states.pop(account_id, None)
        for one in ids:
            _discard_pooled(one)
    for watcher in watchers:
        watcher.stop()


def _discard_pooled(account_id: int) -> None:
    """Forget an account's pooled connection. Caller holds _pool_lock.

    Only the pool: the account's inbox watcher runs on a connection of its own,
    which a failure on the pooled one says nothing about.
    """
    entry = _pool.get(account_id)
    if entry is not None:
        entry.session = None
        entry.generation += 1


def inbox_name(mailboxes: list[MailboxInfo]) -> str:
    """The server's inbox mailbox. IMAP calls it INBOX but servers vary the
    casing (Yahoo lists it as "Inbox"), so match by role and fall back to the
    canonical name."""
    return mailbox_with_role(mailboxes, FolderRole.INBOX) or INBOX_MAILBOX


def fetch_mailbox(
    account: Account,
    credential: Credential,
    folder: str | None = None,
    limit: int = RECENT_LIMIT,
    offset: int = 0,
    should_count_unread: bool = True,
) -> SyncResult:
    """Return the folder list + recent headers, over this account's connection.

    `folder` selects which mailbox to pull headers from; None means the inbox.
    `offset` pages backwards: 0 is the newest `limit`, `limit` is the page
    before that (used to load older mail on scroll).
    `should_count_unread` refreshes the badges of the folders this sync isn't
    fetching, which costs a STATUS round trip each -- see _unread_counts.
    """
    if account.is_graph:
        return _fetch_graph_mailbox(
            account, credential, folder, limit, offset, should_count_unread
        )
    with _pooled_session(account, credential) as session:
        mailboxes = session.list_folders()
        target = folder or inbox_name(mailboxes)
        exists = session.select(target)
        uidvalidity = session.uidvalidity()
        all_uids = session.search_all_uids() if offset == 0 else None
        raw = session.fetch_recent_headers(exists, limit, offset)
        should_count = should_count_unread and offset == 0
        counts = _unread_counts(session, mailboxes, target) if should_count else {}

    messages = [_to_message_header(fetched) for fetched in raw]

    return SyncResult(
        folders=mailboxes,
        messages=messages,
        folder=target,
        exists=exists,
        offset=offset,
        all_uids=all_uids,
        unread_counts=counts,
        uidvalidity=uidvalidity,
    )


def _select(
    session: ImapSession, mailbox: str, uidvalidity: int | None, is_readonly: bool
) -> None:
    """Open a mailbox to act on UIDs that were cached under `uidvalidity`.

    If the server has renumbered it since, those UIDs now name other messages,
    so refuse rather than flag, move or download the wrong ones. None means
    they were cached before any value was recorded, which proves nothing, so
    that is refused too. The next sync records the value and clears the cache.
    Only a server that sends no UIDVALIDITY goes unchecked.
    """
    session.select(mailbox, is_readonly)
    current = session.uidvalidity()
    if current is not None and current != uidvalidity:
        raise UidValidityError(
            f"{mailbox} was renumbered (UIDVALIDITY {uidvalidity} -> {current})"
        )


def _unread_counts(
    session: ImapSession, mailboxes: list[MailboxInfo], target: str
) -> dict[str, int]:
    """Server unread counts for the role folders this sync didn't fetch.

    Only the target mailbox is fetched, so without this every other folder's
    badge stays at whatever the last visit left behind. A folder that won't
    answer is skipped rather than failing the sync -- the counts are a garnish.
    Only ImapError, though: a broken connection has to end the sync rather than
    be reported once per remaining folder and then handed back to the pool.
    """
    counts: dict[str, int] = {}
    for mailbox in mailboxes:
        if mailbox.name == target or ATTR_NOSELECT in mailbox.flags:
            continue
        if mailbox_role(mailbox) is FolderRole.OTHER:
            continue
        try:
            counts[mailbox.name] = session.unseen_count(mailbox.name)
        except ImapError:
            logger.warning(
                "could not read the unread count of %s", mailbox.name, exc_info=True
            )
    return counts


def _fetch_graph_mailbox(
    account: Account,
    credential: Credential,
    folder: str | None,
    limit: int,
    offset: int,
    should_count_unread: bool,
) -> SyncResult:
    """fetch_mailbox for a Graph account, where a folder's name is its id."""
    session = GraphSession(credential)
    state = _graph_state(account.id)
    well_known = state.well_known
    if well_known is None or not graph_folders.is_complete(well_known):
        well_known = state.well_known = graph_folders.well_known_ids(session)
    folders = graph_folders.list_folders(session, well_known)

    target = folder or well_known.get("inbox") or ""
    exists = next((f.total for f in folders if f.id == target), 0)
    messages = graph_messages.fetch_headers(session, target, limit, offset)

    all_uids = None
    if offset == 0:
        # Held across the requests: two syncs of one folder racing would each
        # apply the same changes to a stale copy and lose the other's link.
        with state.lock:
            delta = graph_messages.folder_ids(session, target, state.deltas.get(target))
            state.deltas[target] = delta
        all_uids = set(delta.ids)

    # Free here, unlike IMAP: every folder's count came with the listing.
    counts = {
        f.id: f.unread
        for f in folders
        if should_count_unread
        and offset == 0
        and f.id != target
        and f.role is not FolderRole.OTHER
    }
    return SyncResult(
        folders=[
            MailboxInfo(f.id, "/", "", label=f.label, role=f.role, parent=f.parent_id)
            for f in folders
        ],
        messages=messages,
        folder=target,
        exists=exists,
        offset=offset,
        all_uids=all_uids,
        unread_counts=counts,
    )


def _to_message_header(fetched: FetchedHeader) -> MessageHeader:
    """Turn raw wire headers into the display-ready form.

    This is where the two shapes differ: the sender becomes a display name,
    the date is normalized to a timestamp, and the server's \\Seen flag is
    inverted into `is_unread`, which is how the rest of the app thinks about it.
    """
    recipient_name, recipient_address = first_recipient(fetched.to_header)
    return MessageHeader(
        uid=fetched.uid,
        sender=_clean_sender(fetched.from_header),
        sender_address=_sender_address(fetched.from_header),
        recipient=recipient_name,
        recipient_address=recipient_address,
        subject=fetched.subject or NO_SUBJECT,
        date=_iso_date(fetched.date),
        is_unread=not fetched.seen,
        is_starred=fetched.flagged,
        message_id=fetched.message_id,
        in_reply_to=fetched.in_reply_to,
        references=fetched.references,
        addresses=getaddresses(
            [fetched.from_header, fetched.to_header, fetched.cc_header]
        ),
    )


def fetch_full_message(
    account: Account,
    credential: Credential,
    folder_name: str,
    uid: str,
    *,
    uidvalidity: int | None,
) -> bytes:
    """Open one folder and download a single full message."""
    if account.is_graph:
        return graph_messages.fetch_mime(GraphSession(credential), uid)
    with _pooled_session(account, credential) as session:
        _select(session, folder_name, uidvalidity, is_readonly=True)
        return session.fetch_message(uid)


def server_uids(mails: Iterable[Email]) -> list[str]:
    """The IMAP UIDs of these messages, skipping any without one.

    A locally saved copy (a Sent message, before the next sync confirms it)
    has no UID, and imaplib silently drops a None argument -- which would send
    a UID-less "UID STORE +FLAGS (...)" and get a BAD back. There is nothing
    on the server to act on yet, so leave those out.
    """
    return [mail.server_id for mail in mails if mail.server_id]


def set_flag(
    account: Account,
    credential: Credential,
    folder_name: str,
    uids: Sequence[str],
    flag: str,
    should_add: bool,
    *,
    uidvalidity: int | None,
) -> None:
    """Add or remove an IMAP flag on every message in a conversation.

    One STORE for the whole UID set rather than one per message, which made
    reading a long thread a round trip per message in it. An empty set is not
    an empty command but a malformed one, and a conversation can be entirely
    locally saved copies that have no UID yet -- see server_uids.
    """
    if not uids:
        return
    if account.is_graph:
        graph_messages.set_flags(GraphSession(credential), list(uids), flag, should_add)
        return
    with _pooled_session(account, credential) as session:
        _select(session, folder_name, uidvalidity, is_readonly=False)
        session.store_flags(",".join(uids), flag, should_add)


def move_messages(
    account: Account,
    credential: Credential,
    folder_name: str,
    uids: list[str],
    destination: str,
    *,
    uidvalidity: int | None,
) -> MoveResult:
    """Move every message in a conversation to another mailbox."""
    if account.is_graph:
        return graph_messages.move(GraphSession(credential), uids, destination)
    with _pooled_session(account, credential) as session:
        _select(session, folder_name, uidvalidity, is_readonly=False)
        destination_uids = []
        for index, uid in enumerate(uids):
            try:
                destination_uids.append(session.move(uid, destination))
            except Exception as error:
                # Swallowing it here hides the failure from the pool, which
                # would then hand on a connection that may have a half-read
                # reply on the socket. Drop it explicitly instead -- and only
                # it, so the inbox watcher keeps pushing new mail.
                with _pool_lock:
                    _discard_pooled(account.id)
                return MoveResult(destination_uids, index, error)
    return MoveResult(destination_uids)


def send_message(
    account: Account,
    credential: Credential,
    from_addr: str,
    recipients: list[str],
    raw: bytes,
) -> None:
    """Connect, log in, and hand a fully-built message to the server."""
    if account.is_graph:
        # Exchange files the Sent copy itself, so there is nothing to append.
        graph_send.send_mime(GraphSession(credential), raw, recipients)
        return
    session = SmtpSession(account.smtp_host, account.smtp_port, account.smtp_security)
    session.connect()

    try:
        session.sign_in(credential)
        session.send_raw(from_addr, recipients, raw)
    finally:
        session.quit()

    # SMTP only hands the message to the recipient's server; nothing puts a copy
    # in our own Sent mailbox, so without this the mail is missing from every
    # other client. Never fatal: it has already gone out, and failing here would
    # leave it in the Outbox to be sent a second time.
    try:
        _append_to_sent(account, credential, raw)
    except Exception:
        logger.warning(
            "could not save a copy of the sent message to Sent on %s (account %s)",
            account.imap_host,
            account.email,
            exc_info=True,
        )


class _HttpsOnlyRedirect(urllib.request.HTTPRedirectHandler):
    """Refuses a redirect that would leave https.

    The token in an unsubscribe URL is the only thing authenticating the
    request, and a list is free to redirect us at any host it likes -- so a
    plain-http hop would put that token on the wire in the clear.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.lower().startswith("https:"):
            raise urllib.error.HTTPError(newurl, code, msg, headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


# Names the app rather than mimicking a browser: bot filters reject the default
# urllib agent, not an honest one. No version -- it would have to be threaded
# down from main() for nothing, since no list branches on it.
UNSUBSCRIBE_USER_AGENT = "Postcard (+https://postcard.gxanshu.in)"
UNSUBSCRIBE_TIMEOUT_SECONDS = 15

_unsubscribe_opener = urllib.request.build_opener(_HttpsOnlyRedirect())


def post_unsubscribe(url: str) -> None:
    """Send an RFC 8058 one-click unsubscribe. Raises unless the list accepts it.

    open() raises HTTPError for any 4xx/5xx, so a return means the list took the
    request. Nothing authenticates this beyond the token already in the URL: no
    cookies and no credentials -- but a User-Agent is not optional. Cloudflare
    403s urllib's default "Python-urllib/x.y" at the edge, so a plain request
    never reaches the list at all (Substack and mailersite.com both do this).
    """
    request = urllib.request.Request(
        url,
        data=ONE_CLICK_BODY,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": UNSUBSCRIBE_USER_AGENT,
        },
    )
    _unsubscribe_opener.open(request, timeout=UNSUBSCRIBE_TIMEOUT_SECONDS).close()


def _append_to_sent(account: Account, credential: Credential, raw: bytes) -> None:
    with _pooled_session(account, credential) as session:
        if session.has_capability(GMAIL_CAPABILITY):
            return
        sent = mailbox_with_role(session.list_folders(), FolderRole.SENT)
        if sent is None:
            logger.warning(
                "no Sent mailbox on %s (account %s)", account.imap_host, account.email
            )
            return
        session.append(sent, raw)


# Cached because the sidebar classifies every folder of every account several
# times per reload (badges, the unified inbox, the tray count), and a folder
# name is a stable key.
@lru_cache(maxsize=512)
def role_for_folder(name: str) -> FolderRole:
    """Classify a mailbox by name.

    Matched by regex and tolerant of casing, because servers name these
    differently ("Sent Items", "[Gmail]/Sent Mail", "Deleted Items").
    """
    for pattern, role in _ROLE_PATTERNS:
        if pattern.search(name):
            return role
    return FolderRole.OTHER


def folder_role(folder: Folder) -> FolderRole:
    """A folder's role: the one its server stated, else inferred from its name."""
    try:
        return FolderRole(folder.role)
    except ValueError:
        return role_for_folder(folder.name)


def mailbox_role(mailbox: MailboxInfo) -> FolderRole:
    """A listed mailbox's role: the one its server stated, else from its name."""
    return FolderRole(mailbox.role) if mailbox.role else role_for_folder(mailbox.name)


def folder_label(folder: Folder) -> str:
    """What the sidebar and menus call a folder."""
    return folder.label or display_name_for_folder(
        folder.name, folder.display_delimiter
    )


# The sidebar order of the role folders, as Thunderbird and Outlook have it.
_SIDEBAR_ROLES = (
    FolderRole.INBOX,
    FolderRole.DRAFTS,
    FolderRole.SENT,
    FolderRole.ARCHIVE,
    FolderRole.JUNK,
    FolderRole.TRASH,
    FolderRole.STARRED,
)


def sidebar_key(folder: Folder) -> tuple[int, str]:
    """Sort key among siblings: role folders first, then the rest by name."""
    role = folder_role(folder)
    rank = _SIDEBAR_ROLES.index(role) if role in _SIDEBAR_ROLES else len(_SIDEBAR_ROLES)
    return rank, locale.strxfrm(folder_label(folder).casefold())


def can_hide_folder(folder: Folder) -> bool:
    """Whether the user may hide this folder from the sidebar.

    The inbox is where a new window opens, what the unified inbox and the tray
    count, and where the watcher listens, so hiding it would leave the sidebar
    with no sensible place to land. The Outbox is local-only and the one place
    a message stuck behind a failed send shows up, so it has to stay visible.
    """
    return folder.name != OUTBOX_FOLDER and folder_role(folder) is not FolderRole.INBOX


def is_hidden_with_parents(folder: Folder, by_id: Mapping[int, Folder]) -> bool:
    """Whether the sidebar leaves this folder out: hidden itself or by a parent.

    ``by_id`` indexes the account's folders so the parent chain can be walked.
    The walk is guarded against parent_id cycles: the tree comes from the
    server, and a bad delimiter shouldn't hang a sidebar reload.
    """
    seen: set[int] = set()
    current: Folder | None = folder
    while current is not None and current.id not in seen:
        if current.is_hidden:
            return True
        seen.add(current.id)
        parent_id = current.parent_id
        current = by_id.get(parent_id) if parent_id is not None else None
    return False


def _has_hidden_ancestor(folder: Folder, by_id: Mapping[int, Folder]) -> bool:
    """Whether one of this folder's parents is hidden, ignoring its own flag."""
    parent_id = folder.parent_id
    parent = by_id.get(parent_id) if parent_id is not None else None
    return parent is not None and is_hidden_with_parents(parent, by_id)


def visible_folders(folders: Iterable[Folder]) -> list[Folder]:
    """The folders to put in the sidebar, in the order they were given.

    Hiding a folder hides everything nested under it rather than promoting its
    children: a promoted child would show only its leaf name, without the
    parent that tells it apart from another folder of the same name.
    """
    # Materialised: the iterable is walked twice, and a generator would be
    # empty by the time the comprehension runs.
    folders = list(folders)
    by_id = {folder.id: folder for folder in folders}
    return [
        folder
        for folder in folders
        # The Inbox and the Outbox ignore their own flag -- a folder that can't
        # be shown again must not be able to disappear. A hidden parent still
        # takes them with it, or they would be counted as visible yet have no
        # branch to hang from.
        if (not can_hide_folder(folder) and not _has_hidden_ancestor(folder, by_id))
        or not is_hidden_with_parents(folder, by_id)
    ]


def _ancestor_chain(folder: Folder, by_id: Mapping[int, Folder]) -> list[Folder]:
    """A folder's parents, nearest first. Guarded against parent_id cycles."""
    chain: list[Folder] = []
    seen = {folder.id}
    parent = by_id.get(folder.parent_id) if folder.parent_id is not None else None
    while parent is not None and parent.id not in seen:
        chain.append(parent)
        seen.add(parent.id)
        parent = by_id.get(parent.parent_id) if parent.parent_id is not None else None
    return chain


def folder_path(folder: Folder, by_id: Mapping[int, Folder]) -> str:
    """A folder's full display path, such as "Archive/2023".

    The sidebar shows only the leaf name of a nested folder, which is why the
    folder list needs the whole chain to tell two folders of the same name
    apart.
    """
    chain = [folder, *_ancestor_chain(folder, by_id)]
    delimiter = folder.delimiter or "/"
    return delimiter.join(folder_label(item) for item in reversed(chain))


def folder_root(folder: Folder, by_id: Mapping[int, Folder]) -> Folder:
    """The topmost folder above this one, or the folder itself.

    A flat list sorts a nested subtree by its root, so the whole Archive branch
    stays together under Archive's place in the sidebar order.
    """
    chain = _ancestor_chain(folder, by_id)
    return chain[-1] if chain else folder


def folder_depth(folder: Folder, by_id: Mapping[int, Folder]) -> int:
    """How many folders sit above this one."""
    return len(_ancestor_chain(folder, by_id))


def is_outgoing(folder: Folder) -> bool:
    """Whether a folder holds mail this account sent.

    The sender of everything in one is the account itself, so the list shows
    the recipient instead. Outbox is local-only and role_for_folder, which
    classifies what the server offers, doesn't know it.
    """
    return folder.name == OUTBOX_FOLDER or folder_role(folder) in (
        FolderRole.SENT,
        FolderRole.DRAFTS,
    )


def first_recipient(to_header: str) -> tuple[str, str]:
    """A To header as (display name, address), both empty if it names nobody.

    parseaddr, which the sender helpers use, returns empty strings for a header
    listing more than one address -- and a sent message usually does.
    """
    name, address = next(iter(getaddresses([to_header])), ("", ""))
    address = address.strip().lower()
    return name or address, address


def mailbox_with_role(mailboxes: Iterable[MailboxInfo], role: FolderRole) -> str | None:
    """The mailbox this server uses for a role, or None when it lists none.

    Every provider spells these its own way -- sent mail lives in "Sent",
    "Sent Items", "Sent Messages", "[Gmail]/Sent Mail" or "INBOX.Sent" -- so
    the name has to come from the server's own list, never from a constant.
    """
    match = min(
        (box for box in mailboxes if mailbox_role(box) is role),
        key=lambda box: not box.role,  # a stated role beats a name match
        default=None,
    )
    return match.name if match else None


def sent_folder(db: Database, account_id: int) -> Folder:
    """The local folder that mirrors this account's sent mailbox on the server.

    Reads and writes the database, so main thread only. Saving the copy under a
    folder literally named "Sent" files it beside the server's own sent mailbox
    instead of in it, and the next sync's prune_folders then drops that folder
    and the copy with it -- the mail vanishes from the app. Falls back to
    creating "Sent" for an account whose folder list hasn't synced yet.
    """
    return _folder_for_role(db, account_id, FolderRole.SENT, SENT_FOLDER)


def drafts_folder(db: Database, account_id: int) -> Folder:
    """The local folder that mirrors this account's drafts mailbox.

    Same reasoning as sent_folder: a draft saved under a folder named "Drafts"
    beside the server's "Entwürfe" is pruned, with the draft, by the next sync.
    Main thread only.
    """
    return _folder_for_role(db, account_id, FolderRole.DRAFTS, DRAFTS_FOLDER)


def _folder_for_role(
    db: Database, account_id: int, role: FolderRole, fallback_name: str
) -> Folder:
    folders = db.folders_for_account(account_id)
    match = min(
        (folder for folder in folders if folder_role(folder) is role),
        key=lambda folder: not folder.role,  # a stated role beats a name match
        default=None,
    )
    if match is not None:
        return match
    return db.get_or_create_folder(
        account_id, fallback_name, icon_for_folder(fallback_name)
    )


def parent_mailbox_name(name: str, delimiter: str) -> str:
    """The mailbox enclosing name, or "" when it sits at the top level."""
    parent = name.rpartition(delimiter)[0] if delimiter else ""
    return "" if parent in NAMESPACE_ROOTS else parent


def parent_of(mailbox: MailboxInfo) -> str:
    """The name of the mailbox enclosing this one, "" at the top level."""
    if mailbox.parent is not None:
        return mailbox.parent
    return parent_mailbox_name(mailbox.name, mailbox.delimiter)


def creation_order(mailboxes: list[MailboxInfo]) -> list[MailboxInfo]:
    """The order to first store mailboxes in (the sidebar re-sorts them by
    sidebar_key, so this only decides row ids).

    IMAP lists in whatever order the server likes, so shortest name first
    keeps a parent above its children. Graph mailboxes are kept as they came.
    """
    if any(mailbox.parent is not None for mailbox in mailboxes):
        return mailboxes
    return sorted(mailboxes, key=lambda mailbox: len(mailbox.name))


def icon_for_mailbox(mailbox: MailboxInfo) -> str:
    if ATTR_NOSELECT in mailbox.flags:
        return "folder-symbolic"
    return icon_for_role(mailbox_role(mailbox))


def display_name_for_folder(name: str, delimiter: str | None = None) -> str:
    name = decode_mailbox_name(name)
    for root in NAMESPACE_ROOTS:
        if name.startswith(root + "/"):
            name = name[len(root) + 1 :]
            break
    if delimiter:
        name = name.rsplit(delimiter, 1)[-1]
    return name


def icon_for_folder(name: str) -> str:
    """Pick a symbolic icon name for a mailbox (used in the sidebar)."""
    return icon_for_role(role_for_folder(name))


def icon_for_role(role: FolderRole) -> str:
    return {
        FolderRole.INBOX: "mail-inbox-symbolic",
        FolderRole.SENT: "mail-send-symbolic",
        FolderRole.DRAFTS: "document-edit-symbolic",
        FolderRole.ARCHIVE: "mail-archive-symbolic",
        FolderRole.TRASH: "user-trash-symbolic",
        FolderRole.JUNK: "mail-mark-junk-symbolic",
        FolderRole.STARRED: "starred-symbolic",
    }.get(role, "folder-symbolic")


def _clean_sender(value: str) -> str:
    # "Ada Lovelace <ada@example.com>" -> "Ada Lovelace"; a bare address stays.
    name, addr = parseaddr(value)
    return name or addr or value


def _sender_address(value: str) -> str:
    # "Ada Lovelace <ada@example.com>" -> "ada@example.com", "" if unparseable.
    return parseaddr(value)[1].strip().lower()


def _iso_date(value: str) -> str:
    # "Wed, 16 Jul 2026 10:00:00 +0000" -> "2026-07-16T10:00:00+00:00". Stored
    # as a timestamp rather than a label because format_date is relative to
    # today, and the column is written once at sync time and never revisited.
    try:
        return parsedate_to_datetime(value).isoformat()
    except (TypeError, ValueError):
        return value


def format_date(value: str, is_12_hour_clock: bool = False) -> str:
    """Render a stored timestamp as the short label the list and reader show.

    "Today 10:00" for today, "Yesterday", a weekday name within the last week,
    and "Jul 16" beyond it. Anything unparseable is passed through untouched,
    which covers both a message whose Date header we couldn't read and the
    pre-formatted dates rows carried before this column held a timestamp.
    """
    try:
        moment = datetime.fromisoformat(value).astimezone()
    except (TypeError, ValueError):
        return value

    days = (date.today() - moment.date()).days
    if days == 0:
        time = moment.strftime(clock_format(is_12_hour_clock)).strip()
        return _("Today {time}").format(time=time)
    if days == 1:
        return _("Yesterday")
    if 1 < days < 7:
        return moment.strftime("%a")
    return moment.strftime("%b %d")
