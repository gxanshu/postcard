import email
import logging
import shutil
import threading
import time
from collections.abc import Callable, Iterator
from datetime import datetime
from email import policy
from email.utils import parseaddr
from functools import partial
from gettext import gettext as _
from gettext import ngettext
from pathlib import Path
from typing import TYPE_CHECKING, cast
from urllib.parse import urlparse

from gi.repository import Adw, Gdk, Gio, GLib, GObject, Graphene, Gtk

from . import mail_sync, message_view
from .account_dialog import PostcardAccountDialog
from .accounts_dialog import PostcardAccountsDialog
from .avatar_loader import AvatarLoader
from .composer_window import (
    PostcardComposerWindow,
    composer_for_mailto,
    signature_html,
)
from .conversation_row import ConversationRow
from .core import avatars, compose, goa, secrets
from .core.mime.message_parser import ParsedMessage, Unsubscribe, parse_unsubscribe
from .core.models.account import Account
from .core.models.attachment import Attachment
from .core.models.conversation import Conversation
from .core.models.email import Email
from .core.models.folder import Folder
from .core.net import errors, imap_session
from .core.store.database import Database
from .folder_row import FolderRow
from .folders_dialog import PostcardFoldersDialog
from .message_view import LoadCallback, MessageView
from .online_accounts_dialog import PostcardOnlineAccountsDialog
from .window_types import (
    ALL_INBOXES_ID,
    FOLDER_SYNC_COOLDOWN_SECONDS,
    MAIL_ACTIONS,
    MOVE_UNDO_MS,
    PAGE_EMPTY,
    PAGE_LIST,
    PAGE_LOADING,
    PAGE_MAIL,
    PAGE_MESSAGE,
    PAGE_NO_ACCOUNT,
    PORTAL_NAME,
    PORTAL_PATH,
    REPLY_FORWARD_ACTIONS,
    SEARCH_DEBOUNCE_MS,
    SYNC_POLL_SECONDS,
    BodyRequest,
    FlagChange,
    OutboxResult,
    PendingMove,
)

if TYPE_CHECKING:
    from .application import PostcardApplication

logger = logging.getLogger(__name__)

SETTING_FOLDER_WIDTH = "folder-sidebar-width"
SETTING_CONVERSATION_WIDTH = "conversation-sidebar-width"
SETTING_ACCOUNT_DISPLAY_NAME = "show-account-display-name"

# The desktop's 12h/24h choice (GNOME Settings > Date & Time). The sandbox
# can't read the host's dconf, so it comes from the Settings portal.
SETTINGS_INTERFACE = "org.freedesktop.portal.Settings"
CLOCK_NAMESPACE = "org.gnome.desktop.interface"
CLOCK_KEY = "clock-format"

# xdg-desktop-portal's limit for a notification icon, which must also be square.
MAX_NOTIFY_ICON_PX = 512

# Move is the one action carrying a parameter (the destination folder name), so
# it is registered on its own wherever these are.
_MOVE_PARAM_TYPE = "s"


def _register(
    target: Gio.ActionMap,
    name: str,
    handler: Callable[..., None],
    param_type: str | None = None,
) -> None:
    """Add one activatable action to a window or a context menu's group."""
    action = Gio.SimpleAction.new(
        name, GLib.VariantType.new(param_type) if param_type else None
    )
    action.connect("activate", handler)
    target.add_action(action)


# What a keyboard user presses to open a row's context menu, on GNOME and the
# desktops around it. Shift+F10 is the fallback for keyboards without Menu.
def _is_context_menu_key(keyval: int, state: Gdk.ModifierType) -> bool:
    if keyval == Gdk.KEY_Menu:
        return True
    return keyval == Gdk.KEY_F10 and bool(state & Gdk.ModifierType.SHIFT_MASK)


# Long press is the touch route to a context menu. Mice and touchpads keep the
# secondary button, so holding a click doesn't pop a menu at random.
def _is_touch_press(gesture: Gtk.Gesture) -> bool:
    device = gesture.get_device()
    return device is not None and device.get_source() == Gdk.InputSource.TOUCHSCREEN


# Takes the count late: _start_move only knows how many conversations it could
# really move once it has bucketed them.
def _move_title(role: mail_sync.FolderRole, n: int) -> str:
    if role is mail_sync.FolderRole.ARCHIVE:
        return ngettext("Archived", "Archived {n} conversations", n).format(n=n)
    if role is mail_sync.FolderRole.INBOX:
        return ngettext("Unarchived", "Unarchived {n} conversations", n).format(n=n)
    return ngettext("Deleted", "Deleted {n} conversations", n).format(n=n)


# ponytail: quotes are flattened to text; inlining the original's real HTML
# would need a sanitizer, since the composer runs with JavaScript enabled.
def _original_text(parsed: ParsedMessage | None) -> str:
    if parsed is None:
        return ""
    return parsed.text_body or compose.html_to_text(parsed.html_body or "")


@Gtk.Template(resource_path="/in/gxanshu/postcard/ui/main-window.ui")
class PostcardMainWindow(Adw.ApplicationWindow):
    __gtype_name__ = "PostcardMainWindow"

    folder_list: Gtk.ListView = Gtk.Template.Child()
    conversation_list: Gtk.ListView = Gtk.Template.Child()
    conversation_scroller: Gtk.ScrolledWindow = Gtk.Template.Child()
    conversation_stack: Gtk.Stack = Gtk.Template.Child()
    reader_stack: Gtk.Stack = Gtk.Template.Child()
    reader_subject: Gtk.Label = Gtk.Template.Child()
    thread_box: Gtk.Box = Gtk.Template.Child()
    main_stack: Gtk.Stack = Gtk.Template.Child()
    add_account_button: Gtk.Button = Gtk.Template.Child()
    online_accounts_button: Gtk.Button = Gtk.Template.Child()
    refresh_button: Gtk.Button = Gtk.Template.Child()
    search_bar: Gtk.SearchBar = Gtk.Template.Child()
    search_entry: Gtk.SearchEntry = Gtk.Template.Child()
    unread_button: Gtk.ToggleButton = Gtk.Template.Child()
    compose_button: Gtk.Button = Gtk.Template.Child()
    reply_all_button: Gtk.Button = Gtk.Template.Child()
    reply_button: Gtk.Button = Gtk.Template.Child()
    forward_button: Gtk.Button = Gtk.Template.Child()
    mark_read_button: Gtk.Button = Gtk.Template.Child()
    star_button: Gtk.Button = Gtk.Template.Child()
    archive_button: Gtk.Button = Gtk.Template.Child()
    archive_button_content: Adw.ButtonContent = Gtk.Template.Child()
    move_button: Gtk.MenuButton = Gtk.Template.Child()
    toast_overlay: Adw.ToastOverlay = Gtk.Template.Child()
    connection_banner: Adw.Banner = Gtk.Template.Child()
    outer_split: Adw.NavigationSplitView = Gtk.Template.Child()
    inner_split: Adw.NavigationSplitView = Gtk.Template.Child()
    folder_resize_handle: Gtk.Box = Gtk.Template.Child()
    conversation_resize_handle: Gtk.Box = Gtk.Template.Child()

    def __init__(
        self, app: Gtk.Application, db: Database, settings: Gio.Settings
    ) -> None:
        super().__init__(application=app)

        self._db: Database = db
        self._settings: Gio.Settings = settings

        self.set_default_size(
            settings.get_int("window-width"), settings.get_int("window-height")
        )
        if settings.get_boolean("window-maximized"):
            self.maximize()

        # Drag limits mirror the <range> in the gschema: the schema stops a bad
        # stored value, these stop a drag from producing one.
        # ponytail: pointer-only resize, add a key-pressed controller on the
        # handles if keyboard resizing turns out to matter.
        self._setup_sidebar_resize(
            self.folder_resize_handle, self.outer_split, SETTING_FOLDER_WIDTH, 180, 500
        )
        self._setup_sidebar_resize(
            self.conversation_resize_handle,
            self.inner_split,
            SETTING_CONVERSATION_WIDTH,
            220,
            600,
        )

        # The account owning the selected folder, or the first one while All
        # Inboxes is selected -- it is what a new composer starts from, never
        # where a message is acted on. None until _load_mail_view runs, which
        # __init__ skips when there are no accounts yet, so read it through a
        # guard clause -- background callbacks can fire before then.
        self._account: Account | None = None
        self._accounts: dict[int, Account] = {}
        # Each account's last sync failure, so one account's success doesn't
        # hide another's error: (message, is it the password?).
        self._sync_failures: dict[int, tuple[str, bool]] = {}

        self._current_folder: Folder | None = None
        self._active_view: MessageView | None = None
        self._search_timeout: int = 0
        self._rendered_id: int | None = None
        self._suppress_folder_refresh: bool = False
        self._selection_update_in_progress: bool = False
        # The row widget currently showing each on-screen conversation, so a
        # flag change can repaint it without resplicing the whole list.
        self._bound_rows: dict[Conversation, ConversationRow] = {}
        # One entry per source mailbox of the same move, all committed (or
        # undone) together by the single timer below.
        self._pending_moves: list[PendingMove] = []
        self._pending_move_timeout: int = 0
        self._pending_toast: Adw.Toast | None = None
        # Source UIDs stay protected while an optimistic move is pending or
        # its worker is in flight.  Completed moves remain protected until a
        # newest-page sync confirms that the source UID is gone.  The two
        # counts keep overlapping moves from clearing one another's tombstones.
        self._move_tombstones: dict[tuple[int, str], dict[str, int]] = {}

        self._setup_actions()

        self._connect_widgets()

        self.connection_banner.connect("button-clicked", self._on_banner_retry)
        self._network = Gio.NetworkMonitor.get_default()
        self._is_online = self._network.get_network_available()
        self._network_handler = self._network.connect(
            "network-changed", self._on_network_changed
        )

        self._avatars = AvatarLoader(self._settings)
        self._avatar_handler = self._settings.connect(
            "changed::load-sender-avatars", lambda *_: self._refresh_conversations()
        )
        self._account_label_handler = self._settings.connect(
            f"changed::{SETTING_ACCOUNT_DISPLAY_NAME}",
            lambda *_: self._relabel_accounts(),
        )
        self._is_12_hour_clock = False
        self._clock_subscription = 0
        self._watch_clock_format()

        # Accounts with a sync in flight. A set, not a flag: every account syncs
        # on the same tick.
        self._syncing_account_ids: set[int] = set()
        # Accounts whose inbox changed while a sync was already running, which
        # may have read it before the change: synced again once it finishes.
        self._resync_account_ids: set[int] = set()
        # Same, for the Outbox: queued mail is only deleted once SMTP confirms
        # it, so a second drain over the same rows would send them twice.
        self._draining_account_ids: set[int] = set()
        self._sync_timer_id = 0

        self.connect("close-request", self._on_close_request)
        if not self._is_online:
            self._show_offline_banner()

        self._build_mail_models()

        # Gio.SimpleAction starts enabled, so the accelerators would stay live
        # on a window with nothing selected to act on.
        self._set_mail_actions_enabled(False)
        self._set_reply_forward_enabled(False)
        self._set_actions_enabled(("unsubscribe",), False)

        if not self._db.accounts():
            self.main_stack.set_visible_child_name(PAGE_NO_ACCOUNT)
            return

        self._load_mail_view()

    def _connect_widgets(self) -> None:
        self.add_account_button.connect("clicked", self._on_add_account_clicked)
        self.online_accounts_button.connect("clicked", self._on_online_accounts_clicked)
        self.refresh_button.connect("clicked", self._on_refresh_clicked)
        self.compose_button.connect("clicked", self._on_compose_clicked)
        self.reply_all_button.connect("clicked", self._on_reply_all_clicked)
        self.reply_button.connect("clicked", self._on_reply_clicked)
        self.forward_button.connect("clicked", self._on_forward_clicked)

        self.search_bar.set_key_capture_widget(self)
        self.search_entry.connect("search-changed", self._on_search_changed)
        self.search_bar.connect(
            "notify::search-mode-enabled", self._on_search_mode_changed
        )
        self.unread_button.connect("toggled", self._on_unread_toggled)

        self.conversation_scroller.connect("edge-reached", self._on_list_edge_reached)
        # Presenting the window again after _on_close_request released the
        # reading pane re-renders whatever is still selected.
        self.connect("map", self._on_map)

    # Everything the mail view runs on. Built once, before we know
    # whether there are any accounts to put in it.
    def _build_mail_models(self) -> None:
        # Load-on-scroll paging state, keyed by folder id: how many of the
        # newest messages we've paged through (also the next page's offset),
        # and whether older messages remain on the server.
        self._loaded_counts: dict[int, int] = {}
        self._folders_with_more_mail: dict[int, bool] = {}
        # When each folder was last synced, so revisiting one doesn't refetch.
        self._folder_sync_times: dict[int, float] = {}
        # Unread counts the server last reported for the folders we don't
        # fetch, keyed by folder id.
        self._remote_unread_counts: dict[int, int] = {}

        # Every folder in the sidebar, by id, so a message can be routed to
        # the account that owns it rather than to whichever folder is open.
        self._folders_by_id: dict[int, Folder] = {}

        # Boxes of the rows currently on screen, keyed by folder id, so
        # _reload_folders can refresh them without rebuilding the tree.
        self._folder_rows: dict[int, FolderRow] = {}
        # The same, for the account headings, so their sync spinners can start
        # and stop on their own.
        self._account_rows: dict[int, FolderRow] = {}
        # The account ids and (id, parent_id) folder pairs the tree was last
        # built from.
        self._folder_shape: tuple[list[int], list[tuple[int, int | None]]] = ([], [])
        # Top-level folders per account id, and child folders per parent id.
        self._account_roots: dict[int, list[Folder]] = {}
        self._folder_children: dict[int, list[Folder]] = {}

        # Built once, and never a database row: the sidebar keeps selecting
        # this object, and _is_unified compares against it by identity.
        self._all_inboxes_row: Folder = Folder(
            id=ALL_INBOXES_ID,
            account_id=0,
            name=_("All Inboxes"),
            icon_name="mail-inbox-symbolic",
        )

        # Accounts and the All Inboxes row share the top level of the tree.
        self._folder_root_store: Gio.ListStore = Gio.ListStore(item_type=GObject.Object)
        self._folder_tree_model: Gtk.TreeListModel = Gtk.TreeListModel.new(
            self._folder_root_store,
            False,
            True,
            self._folder_children_func,
            None,
            None,
        )
        self._folder_selection: Gtk.SingleSelection = Gtk.SingleSelection(
            model=self._folder_tree_model
        )
        self._folder_selection.connect("selection-changed", self._on_folder_selected)

        # One persistent store, mutated in place via splice() on every
        # refresh: swapping in a new Gio.ListStore each time (the previous
        # approach) makes GtkListView treat it as a brand new list and reset
        # scroll to the top, which fights load-on-scroll.
        self._conversation_store: Gio.ListStore = Gio.ListStore(item_type=Conversation)
        self._selection: Gtk.MultiSelection = Gtk.MultiSelection(
            model=self._conversation_store
        )

        self._setup_folder_sidebar()
        self._setup_conversation_list()

    # Show the mail view over every account at once. Runs once per window, or
    # again when the first account is added to an empty database.
    def _load_mail_view(self) -> None:
        self.reader_stack.set_visible_child_name(PAGE_EMPTY)
        self.main_stack.set_visible_child_name(PAGE_MAIL)

        # _reload_folders selects the inbox, which fetches it via
        # _on_folder_selected; the sync below covers the other accounts, and
        # bootstraps a fresh one whose folders aren't in the database yet.
        self._reload_folders()
        self._refresh_online_account_names()

        self._schedule_sync()
        if self._is_online:
            self._sync_all(in_background=True)

    def _setup_sidebar_resize(
        self,
        handle: Gtk.Box,
        split: Adw.NavigationSplitView,
        key: str,
        lower: int,
        upper: int,
    ) -> None:
        """Let `handle` drag `split`'s sidebar, remembering the width under `key`.

        libadwaita has no resizable split view, so the width is pinned by
        setting the sidebar's minimum and maximum to the same value.
        """
        self._pin_sidebar_width(
            split, min(max(self._settings.get_int(key), lower), upper)
        )
        handle.set_cursor(Gdk.Cursor.new_from_name("col-resize", None))
        # A collapsed sidebar fills the window, which would leave the handle
        # stranded over the middle of the content.
        split.bind_property(
            "collapsed",
            handle,
            "visible",
            GObject.BindingFlags.SYNC_CREATE | GObject.BindingFlags.INVERT_BOOLEAN,
        )

        start_width = 0.0
        start_x = 0.0
        gesture = Gtk.GestureDrag()

        def on_begin(gesture: Gtk.GestureDrag, _x: float, _y: float) -> None:
            nonlocal start_width, start_x
            start_width = split.get_min_sidebar_width()
            start_x = self._pointer_x(gesture)

        def on_update(gesture: Gtk.GestureDrag, _x: float, _y: float) -> None:
            width = start_width + self._pointer_x(gesture) - start_x
            self._pin_sidebar_width(split, min(max(int(width), lower), upper))

        gesture.connect("drag-begin", on_begin)
        gesture.connect("drag-update", on_update)
        handle.add_controller(gesture)

    @staticmethod
    def _pointer_x(gesture: Gtk.GestureDrag) -> float:
        """The pointer's x within the window, not within the handle.

        GestureDrag reports offsets in the handle's own coordinates, and the
        handle rides the trailing edge of the sidebar it resizes: widening
        moves it right, which shrinks the reported offset, which narrows the
        sidebar again. Surface coordinates don't move underneath the drag.
        """
        event = gesture.get_last_event(gesture.get_current_sequence())
        if event is None:
            return 0.0
        _found, x, _y = event.get_position()
        return x

    @staticmethod
    def _pin_sidebar_width(split: Adw.NavigationSplitView, width: int) -> None:
        split.set_max_sidebar_width(width)
        split.set_min_sidebar_width(width)

    def _on_close_request(self, _window: Gtk.Window) -> bool:
        width, height = self.get_default_size()
        self._settings.set_int("window-width", width)
        self._settings.set_int("window-height", height)
        self._settings.set_boolean("window-maximized", self.is_maximized())
        self._settings.set_int(
            SETTING_FOLDER_WIDTH, int(self.outer_split.get_min_sidebar_width())
        )
        self._settings.set_int(
            SETTING_CONVERSATION_WIDTH, int(self.inner_split.get_min_sidebar_width())
        )
        # Nothing on screen to render, so give the ~300 MB web process back.
        message_view.release_anchor()

        if self._settings.get_boolean("run-in-background"):
            # _on_map renders the reading pane again when the window returns.
            self._rendered_id = None
            self._active_view = None
            self._clear_thread()
            self.reader_stack.set_visible_child_name(PAGE_EMPTY)

            self.set_visible(False)
            self._notify_background()

            # Keep the app alive so the inbox watchers keep running.
            return True

        # Their callbacks would otherwise land on a window that is gone.
        mail_sync.close_sessions()
        self._network.disconnect(self._network_handler)
        self._settings.disconnect(self._avatar_handler)
        self._settings.disconnect(self._account_label_handler)
        if self._clock_subscription:
            Gio.bus_get_sync(Gio.BusType.SESSION).signal_unsubscribe(
                self._clock_subscription
            )
        self._avatars.shutdown()
        if self._sync_timer_id:
            GLib.source_remove(self._sync_timer_id)

        return False

    def _on_map(self, _window: Gtk.Window) -> None:
        # _update_reader guards on _account, so the first map of a window built
        # on an empty database does nothing.
        self._update_reader()

    # Open one message by IMAP UID (from a notification). Clearing _rendered_id
    # makes the reader rebuild even if the thread is already shown, so the usual
    # open path marks it read.
    def open_email(self, folder_id: int, uid: str) -> None:
        if self._account is None:
            return
        # All Inboxes already shows it; switching would drop the user out of
        # the unified view to open mail that was on screen either way.
        if all(folder.id != folder_id for folder in self._view_folders()):
            self._select_folder_by_id(folder_id)

        store = self._conversation_store
        for index in range(store.get_n_items()):
            conversation = store.get_item(index)
            if not isinstance(conversation, Conversation):
                continue
            if any(mail.server_id == uid for mail in conversation.emails):
                self._rendered_id = None
                # Gtk.MultiSelection has no set_selected -- that is
                # SingleSelection's API. Same idiom as _on_row_right_click.
                self._selection.unselect_all()
                self._selection.select_item(index, True)
                self._update_reader()
                return

    def _toast(self, text: str) -> None:
        self.toast_overlay.add_toast(Adw.Toast(title=text))

    # --- accounts, and opening the composer -------------------------------

    def _on_manage_accounts(self, *_args: object) -> None:
        dialog = PostcardAccountsDialog(self._db)
        dialog.connect("closed", lambda *_: self.reload_accounts())
        dialog.present(self)

    # Which folders the sidebar shows. The dialog writes each switch straight
    # to the database; the signal is what redraws the sidebar.
    def _on_manage_folders(self, *_args: object) -> None:
        if not self._accounts:
            return
        dialog = PostcardFoldersDialog(self._db, self._account_label)
        dialog.connect("folders-changed", lambda *_: self._reload_folders())
        dialog.present(self)

    # Re-read accounts after they change (add/remove). _reload_folders picks a
    # new folder if the open one went with a deleted account.
    def reload_accounts(self) -> None:
        if not self._db.accounts():
            self._accounts = {}
            self._account = None
            self._current_folder = None
            self.main_stack.set_visible_child_name(PAGE_NO_ACCOUNT)
            self._push_tray_unread([])
            self._watch_inboxes()
            return
        if self._account is None:
            self._load_mail_view()
            return
        self._reload_folders()

    # The description is renamed in Settings, not here, so an imported account
    # re-reads it rather than keeping the one it had when it was added.
    # ponytail: only at startup; watch GOA's PropertiesChanged if a rename
    # while Postcard is open ever needs to show up without a restart.
    def _refresh_online_account_names(self) -> None:
        if any(account.goa_id for account in self._accounts.values()):
            threading.Thread(target=self._online_names_worker, daemon=True).start()

    def _online_names_worker(self) -> None:
        names = {online.goa_id: online.display_name for online in goa.mail_accounts()}
        GLib.idle_add(self._on_online_names, names)

    def _on_online_names(self, names: dict[str, str]) -> bool:
        for account in self._accounts.values():
            name = names.get(account.goa_id) if account.goa_id else None
            if name and name != account.display_name:
                self._db.rename_account(account.id, name)
                account.display_name = name
        self._relabel_accounts()
        return False

    def _on_add_account_clicked(self, *_args: object) -> None:
        dialog = PostcardAccountDialog(self._db)
        dialog.connect("account-added", self._on_account_added)
        dialog.present(self)

    def _on_online_accounts_clicked(self, *_args: object) -> None:
        dialog = PostcardOnlineAccountsDialog(self._db)
        dialog.connect("account-added", self._on_account_added)
        dialog.present(self)

    def _on_account_added(self, _dialog: Adw.Dialog) -> None:
        # The first account has no mail view yet; a later one only adds a branch
        # to the sidebar, so the open folder is left alone.
        if self._current_folder is None:
            self._load_mail_view()
            return
        self._reload_folders()
        # Highest id sorts last, so this is the one just added.
        self._start_sync(self._db.accounts()[-1], in_background=True)

    def _on_compose_clicked(self, *_args: object) -> None:
        # The tray can reach this before any account exists.
        if self._account is None:
            return
        self._open_composer(body=signature_html(self._settings))

    def _on_reply_clicked(self, *_args: object) -> None:
        self._open_reply(should_reply_all=False)

    def _on_reply_all_clicked(self, *_args: object) -> None:
        self._open_reply(should_reply_all=True)

    def _open_reply(self, *, should_reply_all: bool) -> None:
        if (
            len(self._selected_conversations()) != 1
            or self._active_view is None
            or self._active_view.raw is None
        ):
            return
        account = self._account_for_reply()
        if account is None:
            return
        headers = email.message_from_bytes(self._active_view.raw, policy=policy.default)
        from_header = str(headers["From"] or "")
        # Reply-To wins over From: it is how a sender asks for replies elsewhere.
        to_addr = parseaddr(str(headers["Reply-To"] or "").strip() or from_header)[1]
        body = compose.quote_reply_body(
            from_header,
            str(headers["Date"] or ""),
            _original_text(self._active_view.parsed),
            signature_html=signature_html(self._settings),
        )
        self._open_composer(
            to=to_addr,
            cc=compose.reply_all_cc(headers, account.email, to_addr)
            if should_reply_all
            else "",
            subject=compose.reply_subject(str(headers["Subject"] or "")),
            body=body,
            account=account,
        )

    # Reply and forward go out from the account the message arrived on, not
    # from whichever folder happens to be open.
    def _account_for_reply(self) -> Account | None:
        conversation = self._selected_conversation()
        if conversation is None:
            return self._account
        account, _folder = self._origin(conversation.latest) or (None, None)
        return account or self._account

    def _on_forward_clicked(self, *_args: object) -> None:
        if (
            len(self._selected_conversations()) != 1
            or self._active_view is None
            or self._active_view.raw is None
        ):
            return
        headers = email.message_from_bytes(self._active_view.raw, policy=policy.default)
        subject = compose.forward_subject(str(headers["Subject"] or ""))
        parsed = self._active_view.parsed
        body = compose.forward_body(
            str(headers["From"] or ""),
            str(headers["Date"] or ""),
            str(headers["Subject"] or ""),
            _original_text(parsed),
            signature_html=signature_html(self._settings),
        )
        self._open_composer(
            subject=subject, body=body, account=self._account_for_reply()
        )

    def open_mailto(self, uri: str, account: Account | None = None) -> None:
        account = account or self._account
        if account is None:
            return
        composer = composer_for_mailto(
            self.get_application(), self._db, account, self._settings, uri
        )
        composer.connect("finished", self._on_composer_finished)
        composer.present()

    def _open_composer(
        self,
        to: str = "",
        subject: str = "",
        body: str = "",
        cc: str = "",
        account: Account | None = None,
    ) -> None:
        account = account or self._account
        if account is None:
            return
        composer = PostcardComposerWindow(
            self.get_application(),
            self._db,
            account,
            to=to,
            subject=subject,
            body=body,
            cc=cc,
        )
        composer.connect("finished", self._on_composer_finished)
        composer.present()

    def _on_composer_finished(
        self, _composer: PostcardComposerWindow, failure: str
    ) -> None:
        if failure:
            self._toast(failure)
        selected = self._selected_conversation()
        keep_id = selected.id if selected is not None else None
        self._reload_folders()
        self._refresh_conversations(keep_id=keep_id)
        # Any account can have queued mail: the composer picks its own.
        for account in self._accounts.values():
            self._drain_outbox(account)

    # --- read/unread, star, and the row context menu ----------------------

    def _setup_actions(self) -> None:
        for name, handler in (
            ("toggle-read", self._on_toggle_read),
            ("toggle-star", self._on_toggle_star),
            ("archive", self._on_archive),
            ("trash", self._on_trash),
            ("compose", self._on_compose_clicked),
            ("reply", self._on_reply_clicked),
            ("reply-all", self._on_reply_all_clicked),
            ("forward", self._on_forward_clicked),
            ("unsubscribe", self._on_unsubscribe),
            ("refresh", self._on_refresh_clicked),
            ("search", self._on_search_action),
            ("add-account", self._on_add_account_clicked),
            ("online-accounts", self._on_online_accounts_clicked),
            ("manage-accounts", self._on_manage_accounts),
            ("manage-folders", self._on_manage_folders),
        ):
            _register(self, name, handler)
        _register(self, "move", self._on_move, _MOVE_PARAM_TYPE)
        _register(self, "hide-folder", self._on_hide_folder, "i")

        # Flag actions are Ctrl-modified so they don't fire while typing in search.
        app = self.get_application()
        if app is not None:
            for name, accels in (
                ("win.toggle-read", ["<ctrl>i"]),
                ("win.toggle-star", ["<ctrl>s"]),
                ("win.archive", ["<ctrl>e"]),
                ("win.trash", ["<ctrl>Delete"]),
                ("win.compose", ["<ctrl>n"]),
                ("win.reply", ["<ctrl>r"]),
                ("win.reply-all", ["<ctrl><shift>r"]),
                ("win.forward", ["<ctrl><shift>f"]),
                ("win.refresh", ["F5"]),
                ("win.search", ["<ctrl>f"]),
            ):
                app.set_accels_for_action(name, accels)

    def _set_actions_enabled(self, names: tuple[str, ...], is_enabled: bool) -> None:
        # Only Gio.SimpleAction can be toggled; the plain Gio.Action interface
        # exposes no setter, so anything else is skipped rather than crashing.
        for name in names:
            action = self.lookup_action(name)
            if isinstance(action, Gio.SimpleAction):
                action.set_enabled(is_enabled)

    def _set_mail_actions_enabled(self, is_enabled: bool) -> None:
        self._set_actions_enabled(MAIL_ACTIONS, is_enabled)
        self.move_button.set_sensitive(is_enabled)

    def _set_reply_forward_enabled(self, is_enabled: bool) -> None:
        self._set_actions_enabled(REPLY_FORWARD_ACTIONS, is_enabled)
        for button in (self.reply_button, self.reply_all_button, self.forward_button):
            button.set_sensitive(is_enabled)

    def _selected_conversations(self) -> list[Conversation]:
        # The store is built by _load_mail_view, so before an account is open
        # there is nothing selected rather than an error. Every mail action
        # funnels through here, which is why the guard belongs here.
        if self._account is None:
            return []
        # Ask the selection which positions are set rather than asking every
        # position whether it is selected: this runs several times per
        # selection change and per sync, over the whole folder.
        positions = self._selection.get_selection()
        selected = []
        for index in range(positions.get_size()):
            conversation = self._conversation_store.get_item(positions.get_nth(index))
            if isinstance(conversation, Conversation):
                selected.append(conversation)
        return selected

    def _selected_conversation(self) -> Conversation | None:
        selected = self._selected_conversations()
        return selected[0] if len(selected) == 1 else None

    # Not necessarily the folder that happens to be open -- that is the point.
    def _origin(self, mail: Email) -> tuple[Account, Folder] | None:
        folder = self._folders_by_id.get(mail.folder_id)
        if folder is None:
            return None
        account = self._accounts.get(folder.account_id)
        return None if account is None else (account, folder)

    # One bucket per mailbox. The unified list mixes accounts, and a UID only
    # means something on its own server.
    def _mails_by_folder(
        self, conversations: list[Conversation]
    ) -> list[tuple[Account, Folder, list[Email]]]:
        buckets: dict[int, list[Email]] = {}
        for conversation in conversations:
            for mail in conversation.emails:
                buckets.setdefault(mail.folder_id, []).append(mail)

        groups: list[tuple[Account, Folder, list[Email]]] = []
        for mails in buckets.values():
            origin = self._origin(mails[0])
            if origin is None:
                continue
            account, folder = origin
            groups.append((account, folder, mails))
        return groups

    def _on_toggle_read(self, _action: Gio.SimpleAction, _param: object) -> None:
        conversations = self._selected_conversations()
        if conversations:
            self._toggle_read(conversations)

    def _on_toggle_star(self, _action: Gio.SimpleAction, _param: object) -> None:
        conversations = self._selected_conversations()
        if conversations:
            self._toggle_flag(
                conversations,
                "is_starred",
                self._db.set_email_starred,
                imap_session.FLAG_FLAGGED,
            )

    def _toggle_read(self, conversations: list[Conversation]) -> None:
        self._toggle_flag(
            conversations,
            "is_unread",
            self._db.set_email_unread,
            imap_session.FLAG_SEEN,
            is_flag_inverted=True,
        )

    def _toggle_flag(
        self,
        conversations: list[Conversation],
        field: str,
        save: Callable[[int, bool], None],
        flag: str,
        is_flag_inverted: bool = False,
    ) -> None:
        """Flip one boolean flag across a selection, locally and on the server.

        A mixed selection follows the aggregate command shown in the menu: if
        anything is unread, the whole selection is marked read. `field` names
        the Email attribute and `save` the Database setter that records it;
        is_flag_inverted covers \\Seen, which is the opposite of is_unread.
        """
        mails = [mail for conversation in conversations for mail in conversation.emails]
        value = not any(getattr(mail, field) for mail in mails)
        originals = {mail.id: getattr(mail, field) for mail in mails}

        def write(values: dict[int, bool]) -> None:
            for mail in mails:
                setattr(mail, field, values[mail.id])
                save(mail.id, values[mail.id])

        # One shared revert across the buckets, and only the first failure runs
        # it: it undoes the whole selection, so a second one would just reload
        # and toast again. Called from idle_add handlers, so main thread only.
        is_reverted = False

        def revert() -> None:
            nonlocal is_reverted
            if is_reverted:
                return
            is_reverted = True
            write(originals)
            # Keep a lone conversation selected so the reader doesn't reload. A
            # full refresh, since a sync may have replaced the store's objects.
            keep_id = conversations[0].id if len(conversations) == 1 else None
            self._reload_folders()
            self._refresh_conversations(keep_id=keep_id)

        # Repaint in place: a full refresh resplices every row, which flickers
        # the list each time opening a conversation marks it read.
        write(dict.fromkeys(originals, value))
        self._reload_folders()
        for conversation in conversations:
            row = self._bound_rows.get(conversation)
            if row is not None:
                self._bind_row(row, conversation)
        self._update_reader()

        # ponytail: one mailbox failing reverts the whole selection, as the
        # single-folder version always did; per-bucket revert if it matters.
        for account, folder, bucket in self._mails_by_folder(conversations):
            # Nothing on the server to flag (a locally saved copy with no UID
            # yet), and signing in to say so could fail and revert the rest.
            uids = tuple(mail_sync.server_uids(bucket))
            if not uids:
                continue
            change = FlagChange(
                folder_name=folder.name,
                uidvalidity=folder.uidvalidity,
                uids=uids,
                flag=flag,
                should_add=not value if is_flag_inverted else value,
            )
            threading.Thread(
                target=self._flag_worker,
                args=(account, change, revert),
                daemon=True,
            ).start()

    # Runs on the worker thread: network only, no Gtk/database access.
    def _flag_worker(
        self,
        account: Account,
        change: FlagChange,
        revert: Callable[[], None],
    ) -> None:
        credential = secrets.credential_for(account)
        if credential is None:
            logger.warning("could not sign in to account %s", account.email)
            GLib.idle_add(self._on_flag_sign_in_failed, revert)
            return

        try:
            mail_sync.set_flag(
                account,
                credential,
                change.folder_name,
                change.uids,
                change.flag,
                change.should_add,
                uidvalidity=change.uidvalidity,
            )
        except Exception as error:
            logger.exception(
                "could not set %s on %d message(s) in %s (account %s)",
                change.flag,
                len(change.uids),
                change.folder_name,
                account.email,
            )
            GLib.idle_add(self._on_action_failed, revert, account.imap_host, error)

    def _on_flag_sign_in_failed(self, revert: Callable[[], None]) -> bool:
        # The row was already updated optimistically, so leaving it would show a
        # read/starred state the server never got, until the next sync undid it.
        revert()
        self._toast(_("Could not sign in to this account."))
        return False

    def _on_action_failed(
        self, revert: Callable[[], None], host: str, error: Exception
    ) -> bool:
        revert()
        _is_auth_failure, message = errors.classify(error, host)
        self._toast(_("Action failed: {msg}").format(msg=message))
        return False

    # Select an unselected right-clicked row, then pop up its actions menu.
    def _on_row_right_click(
        self,
        gesture: Gtk.GestureClick,
        _n_press: int,
        x: float,
        y: float,
        item: Gtk.ListItem,
    ) -> None:
        position = item.get_position()
        if position == Gtk.INVALID_LIST_POSITION:
            return

        conversation = self._conversation_store.get_item(position)
        if not isinstance(conversation, Conversation):
            return

        # Take the click point while the row is still on screen: the store can
        # be respliced under it (a sync landing, a failed flag change
        # reverting), leaving the row widget unparented -- popping up over that
        # aborts in C.
        row_widget = gesture.get_widget()
        if row_widget is None:
            return
        point = self._menu_point(self.conversation_list, row_widget, x, y)
        if point is None:
            return

        self._select_only(position)
        self._popup_menu(
            self._conversation_menu(conversation), self.conversation_list, point
        )

    # Touch has no secondary button, so a long press opens the same menu, as
    # other GNOME lists do.
    def _on_row_long_pressed(
        self, gesture: Gtk.GestureLongPress, x: float, y: float, item: Gtk.ListItem
    ) -> None:
        if not _is_touch_press(gesture):
            return
        position = item.get_position()
        if position == Gtk.INVALID_LIST_POSITION:
            return
        conversation = self._conversation_store.get_item(position)
        if not isinstance(conversation, Conversation):
            return
        row_widget = gesture.get_widget()
        if row_widget is None:
            return
        point = self._menu_point(self.conversation_list, row_widget, x, y)
        if point is None:
            return
        self._select_only(position)
        self._popup_menu(
            self._conversation_menu(conversation), self.conversation_list, point
        )

    # Shift+F10 / Menu for the keyboard: the same menu, anchored to the
    # selected row instead of a pointer.
    def _on_conversation_key_pressed(
        self,
        _controller: Gtk.EventControllerKey,
        keyval: int,
        _keycode: int,
        state: Gdk.ModifierType,
    ) -> bool:
        if not _is_context_menu_key(keyval, state):
            return False
        # Any selection works: the menu acts on all of it, so it anchors to the
        # first selected row and lets the rest follow the same actions.
        selected = self._selected_conversations()
        conversation = selected[0] if selected else None
        row = self._bound_rows.get(conversation) if conversation is not None else None
        if conversation is None or row is None:
            return False
        point = self._menu_point(
            self.conversation_list, row, 16.0, row.get_height() / 2
        )
        if point is None:
            return False
        self._popup_menu(
            self._conversation_menu(conversation), self.conversation_list, point
        )
        return True

    # The row's actions, tied to the actions this window exposes for them.
    def _conversation_menu(self, conversation: Conversation) -> Gtk.PopoverMenu:
        popover = Gtk.PopoverMenu()
        popover.insert_action_group("context", self._context_actions())
        popover.set_menu_model(self._context_menu(conversation))
        return popover

    # Make one row the only selected one, without re-entering the selection
    # handler that would refresh the reader underneath the menu.
    def _select_only(self, position: int) -> None:
        if self._selection.is_selected(position):
            return
        self._selection_update_in_progress = True
        try:
            self._selection.unselect_all()
            self._selection.select_item(position, True)
        finally:
            self._selection_update_in_progress = False
        self._update_reader()

    # A point in one of the lists, or None once the source row has been
    # recycled off screen. Every context menu is anchored to the list rather
    # than to the row, which is gone by the time the menu closes.
    def _menu_point(
        self, parent: Gtk.Widget, source: Gtk.Widget, x: float, y: float
    ) -> Graphene.Point | None:
        is_shown, point = source.compute_point(parent, Graphene.Point().init(x, y))
        return point if is_shown else None

    def _popup_menu(
        self, popover: Gtk.PopoverMenu, parent: Gtk.Widget, point: Graphene.Point
    ) -> None:
        popover.set_parent(parent)
        popover.set_has_arrow(False)
        # GtkModelButton activates its action after closing the popover, so keep
        # the action hierarchy alive until activation has finished.
        popover.connect("closed", lambda p: GLib.idle_add(p.unparent))
        rect = Gdk.Rectangle()
        rect.x, rect.y, rect.width, rect.height = int(point.x), int(point.y), 1, 1
        popover.set_pointing_to(rect)
        popover.popup()

    def _context_actions(self) -> Gio.SimpleActionGroup:
        """The subset of the window's actions the row context menu offers."""
        actions = Gio.SimpleActionGroup()
        for name, handler in (
            ("toggle-read", self._on_toggle_read),
            ("toggle-star", self._on_toggle_star),
            ("archive", self._on_archive),
            ("trash", self._on_trash),
            ("unsubscribe", self._on_unsubscribe),
        ):
            _register(actions, name, handler)
        _register(actions, "move", self._on_move, _MOVE_PARAM_TYPE)
        unsubscribe = actions.lookup_action("unsubscribe")
        if isinstance(unsubscribe, Gio.SimpleAction):
            unsubscribe.set_enabled(self._unsubscribe_target() is not None)
        return actions

    def _context_menu(self, conversation: Conversation) -> Gio.Menu:
        menu = Gio.Menu()

        selected = self._selected_conversations() or [conversation]

        flags = Gio.Menu()
        read = (
            _("Mark Read")
            if any(item.is_unread for item in selected)
            else _("Mark Unread")
        )
        star = _("Unstar") if any(item.is_starred for item in selected) else _("Star")
        flags.append(read, "context.toggle-read")
        flags.append(star, "context.toggle-star")
        menu.append_section(None, flags)

        actions = Gio.Menu()
        actions.append(self._archive_label(), "context.archive")
        actions.append(_("Delete"), "context.trash")
        source = self._move_source(selected)
        if source is not None:
            actions.append_submenu(
                _("Move to"), self._build_move_menu("context", *source)
            )
        menu.append_section(None, actions)

        lists = Gio.Menu()
        lists.append(_("Unsubscribe"), "context.unsubscribe")
        menu.append_section(None, lists)

        return menu

    # --- archive, trash and move, with an undo window ---------------------

    # Archive moves to the archive folder -- except while reading the archive
    # itself, where the same button/action/menu item unarchives to the inbox.
    def _archive_role(self) -> mail_sync.FolderRole:
        folder = self._current_folder
        if folder is not None and (
            mail_sync.folder_role(folder) is mail_sync.FolderRole.ARCHIVE
        ):
            return mail_sync.FolderRole.INBOX
        return mail_sync.FolderRole.ARCHIVE

    def _archive_label(self) -> str:
        if self._archive_role() is mail_sync.FolderRole.INBOX:
            return _("Unarchive")
        return _("Archive")

    def _update_archive_button(self) -> None:
        is_unarchive = self._archive_role() is mail_sync.FolderRole.INBOX
        label = self._archive_label()
        self.archive_button_content.set_label(label)
        self.archive_button_content.set_icon_name(
            "mail-inbox-symbolic" if is_unarchive else "mail-archive-symbolic"
        )
        self.archive_button.set_tooltip_text(label)

    def _on_archive(self, _action: Gio.SimpleAction, _param: object) -> None:
        self._start_move_by_role(self._archive_role())

    def _on_trash(self, _action: Gio.SimpleAction, _param: object) -> None:
        self._start_move_by_role(mail_sync.FolderRole.TRASH)

    def _on_move(self, _action: Gio.SimpleAction, param: GLib.Variant) -> None:
        conversations = self._selected_conversations()
        if not conversations:
            return
        source = self._move_source(conversations)
        if source is None:
            return
        account, _source_id = source
        dest = self._db.get_folder_by_name(account.id, param.get_string())
        if dest is None:
            return
        self._start_move(
            conversations,
            {account.id: dest},
            lambda n: ngettext(
                "Moved to {name}",
                "Moved {n} conversations to {name}",
                n,
            ).format(n=n, name=mail_sync.folder_label(dest)),
        )

    def _start_move_by_role(self, role: mail_sync.FolderRole) -> None:
        conversations = self._selected_conversations()
        if not conversations:
            return

        dests: dict[int, Folder] = {}
        missing: list[str] = []
        for account, source, _mails in self._mails_by_folder(conversations):
            if account.id in dests:
                continue
            dest = self._folder_with_role(role, account, source.id)
            if dest is None:
                missing.append(account.email)
            else:
                dests[account.id] = dest
        if missing:
            self._toast(
                _("No {role} folder for {account}.").format(
                    role=role, account=", ".join(missing)
                )
            )
        if not dests:
            return

        self._start_move(conversations, dests, partial(_move_title, role))

    def _folder_with_role(
        self, role: mail_sync.FolderRole, account: Account, exclude_id: int
    ) -> Folder | None:
        matches = sorted(
            (
                folder
                for folder in self._db.folders_for_account(account.id)
                if folder.id != exclude_id and mail_sync.folder_role(folder) == role
            ),
            key=lambda folder: not folder.role,  # a stated role beats a name match
        )
        if role == mail_sync.FolderRole.ARCHIVE:
            # role_for_folder maps both "Archive" and Gmail's "All Mail" to
            # ARCHIVE. When an account has both, a folder actually named
            # Archive is the one the user means -- All Mail is a view of
            # everything, so moving there wouldn't remove it from the inbox.
            for folder in matches:
                if mail_sync.FolderRole.ARCHIVE in folder.name.lower():
                    return folder
        return matches[0] if matches else None

    # Move conversations optimistically: update the DB and drop them from the
    # list now, then run the real IMAP MOVE ~5s later. An Undo toast cancels the
    # server move if clicked before then. dests names one destination per
    # account, since a folder id only means something on its own server.
    def _start_move(
        self,
        conversations: list[Conversation],
        dests: dict[int, Folder],
        verb: Callable[[int], str],
    ) -> None:
        moves: list[PendingMove] = []
        for account, source, mails in self._mails_by_folder(conversations):
            dest = dests.get(account.id)
            if dest is None or dest.id == source.id:
                continue
            # Pair each mail with its UID in one pass so the "has a UID"
            # narrowing survives into email_ids/uids/originals, which stay
            # index-aligned. A locally saved copy has no UID yet -- see
            # mail_sync.server_uids.
            mails_with_uids = [
                (mail, mail.server_id) for mail in mails if mail.server_id is not None
            ]
            if not mails_with_uids:
                continue
            uids = [uid for _, uid in mails_with_uids]
            moves.append(
                PendingMove(
                    account=account,
                    email_ids=[mail.id for mail, _ in mails_with_uids],
                    uids=uids,
                    originals=[
                        (mail.id, source.id, uid) for mail, uid in mails_with_uids
                    ],
                    source=source,
                    dest=dest,
                    tombstones=[(source.id, uid) for uid in uids],
                )
            )
        if not moves:
            return

        # Only now that this move is real: an action that moved nothing must
        # leave the previous move's undo window running.
        self._commit_pending_moves()

        for move in moves:
            self._db.move_emails(move.email_ids, move.dest.id)
            for tombstone in move.tombstones:
                state = self._move_tombstones.setdefault(
                    tombstone, {"active": 0, "awaiting": 0}
                )
                state["active"] += 1

        self._reload_folders()
        self._refresh_conversations()

        # Only the conversations a bucket actually took with it: a selection can
        # span an account whose destination folder is missing.
        moved_ids = {email_id for move in moves for email_id in move.email_ids}
        moved = sum(
            any(mail.id in moved_ids for mail in conversation.emails)
            for conversation in conversations
        )

        # High priority: a normal toast queues behind whatever is on screen (a
        # "no such folder" warning, say), and its 5s wait is the whole undo
        # window -- Undo would appear only once the move had already gone out.
        toast = Adw.Toast(title=verb(moved), button_label=_("Undo"))
        toast.set_priority(Adw.ToastPriority.HIGH)
        toast.connect("button-clicked", self._on_undo_move)
        self._pending_toast = toast
        self._pending_moves = moves
        self._pending_move_timeout = GLib.timeout_add(
            MOVE_UNDO_MS, self._on_move_timeout
        )
        self.toast_overlay.add_toast(toast)

    def _clear_pending_moves(self) -> list[PendingMove]:
        if self._pending_move_timeout:
            GLib.source_remove(self._pending_move_timeout)
            self._pending_move_timeout = 0
        moves, self._pending_moves = self._pending_moves, []
        self._pending_toast = None
        return moves

    def _on_undo_move(self, _toast: Adw.Toast) -> None:
        for pending in self._clear_pending_moves():
            self._restore_move(pending)

    # The undo window elapsed — actually send the moves to the server. The
    # timer id is cleared first: returning False already removed the source.
    def _on_move_timeout(self) -> bool:
        self._pending_move_timeout = 0
        self._commit_pending_moves()
        return False

    # The undo window is over, either by elapsing or because a newer action
    # closed it early.
    def _commit_pending_moves(self) -> None:
        if self._pending_toast is not None:
            self._pending_toast.dismiss()
        for pending in self._clear_pending_moves():
            threading.Thread(
                target=self._move_worker, args=(pending,), daemon=True
            ).start()

    def _restore_move(self, pending: PendingMove) -> None:
        self._restore_originals(pending)
        self._clear_move_tombstones(pending)
        self._reload_folders()
        self._refresh_conversations()

    def _restore_originals(self, pending: PendingMove, start: int = 0) -> None:
        """Put moved mail back at its source UIDs, from `start` on.

        Unless the source got a new UIDVALIDITY since the move was made: those
        UIDs now name other messages, so only the placeholders are dropped. The
        sync that recorded the new value has already refilled the source.
        """
        originals = pending.originals[start:]
        source = self._folders_by_id.get(pending.source.id)
        if source is None or source.uidvalidity != pending.source.uidvalidity:
            originals = [
                (email_id, folder_id, None) for email_id, folder_id, _ in originals
            ]
        self._db.reconcile_moved_emails(originals)

    def _clear_move_tombstones(self, pending: PendingMove, start: int = 0) -> None:
        for tombstone in pending.tombstones[start:]:
            state = self._move_tombstones.get(tombstone)
            if state is None:
                continue
            state["active"] -= 1
            if state["active"] <= 0 and state["awaiting"] <= 0:
                self._move_tombstones.pop(tombstone, None)

    def _await_move_tombstones(self, pending: PendingMove, completed: int) -> None:
        for tombstone in pending.tombstones[:completed]:
            state = self._move_tombstones.get(tombstone)
            if state is None:
                continue
            state["active"] -= 1
            state["awaiting"] += 1

    def _confirm_move_tombstones(self, folder_id: int, all_uids: set[str]) -> None:
        for (tombstone_folder_id, uid), state in list(self._move_tombstones.items()):
            if tombstone_folder_id != folder_id or uid in all_uids:
                continue
            state["awaiting"] = 0
            if state["active"] <= 0:
                self._move_tombstones.pop((tombstone_folder_id, uid), None)

    # Runs on the worker thread: network only, no Gtk/database access.
    def _move_worker(self, pending: PendingMove) -> None:
        account = pending.account
        credential = secrets.credential_for(account)
        if credential is None:
            logger.warning("could not sign in to account %s", account.email)
            GLib.idle_add(self._on_move_sign_in_failed, pending)
            return

        try:
            result = mail_sync.move_messages(
                account,
                credential,
                pending.source.name,
                pending.uids,
                pending.dest.name,
                uidvalidity=pending.source.uidvalidity,
            )
            GLib.idle_add(self._on_move_result, pending, result)
        except Exception as error:
            logger.exception(
                "could not move %d message(s) from %s to %s (account %s)",
                len(pending.uids),
                pending.source.name,
                pending.dest.name,
                account.email,
            )
            GLib.idle_add(self._on_move_failed, pending, account.imap_host, error)

    def _on_move_result(
        self, pending: PendingMove, result: mail_sync.MoveResult
    ) -> bool:
        completed = len(result.destination_uids)
        self._await_move_tombstones(pending, completed)
        completed_moves = list(
            zip(
                pending.email_ids[:completed],
                [pending.dest.id] * completed,
                result.destination_uids,
                strict=True,
            )
        )
        if completed_moves:
            self._db.reconcile_moved_emails(completed_moves)
        failed_index = result.failed_index
        if failed_index is None and completed < len(pending.uids):
            failed_index = completed
        if failed_index is not None:
            self._restore_originals(pending, failed_index)
            self._clear_move_tombstones(pending, failed_index)
        self._reload_folders()
        self._refresh_conversations()
        if result.error is not None:
            logger.warning(
                "move stopped after %d of %d message(s) from %s to %s: %s",
                completed,
                len(pending.uids),
                pending.source.name,
                pending.dest.name,
                result.error,
            )
            _is_auth_failure, message = errors.classify(
                result.error, pending.account.imap_host
            )
            self._toast(_("Move failed: {msg}").format(msg=message))
        return False

    def _on_move_sign_in_failed(self, pending: PendingMove) -> bool:
        # The messages were already moved locally, so they have to come back.
        self._restore_move(pending)
        self._toast(_("Could not sign in to this account."))
        return False

    def _on_move_failed(
        self, pending: PendingMove, host: str, error: Exception
    ) -> bool:
        self._restore_move(pending)
        _is_auth_failure, message = errors.classify(error, host)
        self._toast(_("Move failed: {msg}").format(msg=message))
        return False

    # None when the selection spans accounts: folder names differ per server,
    # so a cross-account Move to... menu would be guesswork.
    def _move_source(
        self, conversations: list[Conversation]
    ) -> tuple[Account, int] | None:
        # Keyed by folder, not by account: the menu excludes the folder being
        # moved out of, and _start_move skips any bucket already sitting in the
        # destination, so two source folders would silently move only one.
        buckets = self._mails_by_folder(conversations)
        if len({folder.id for _account, folder, _mails in buckets}) != 1:
            return None
        account, folder, _mails = buckets[0]
        return account, folder.id

    # A menu of every folder of `account` except the one being moved out of,
    # each targeting the given action prefix (the toolbar uses win.move and
    # context menus use context.move).
    def _build_move_menu(
        self, action_prefix: str, account: Account, source_id: int
    ) -> Gio.Menu:
        menu = Gio.Menu()
        folders = self._db.folders_for_account(account.id)
        for folder in sorted(folders, key=mail_sync.sidebar_key):
            if folder.id == source_id:
                continue
            item = Gio.MenuItem.new(mail_sync.folder_label(folder), None)
            item.set_action_and_target_value(
                f"{action_prefix}.move", GLib.Variant.new_string(folder.name)
            )
            menu.append_item(item)
        return menu

    # --- the folder sidebar -----------------------------------------------

    # Two kinds of branch: an account row holds its top-level mailboxes, a
    # folder row holds its subfolders.
    def _folder_children_func(
        self, item: GObject.Object, *_args: object
    ) -> Gio.ListStore | None:
        if isinstance(item, Account):
            children = self._account_roots.get(item.id)
        else:
            assert isinstance(item, Folder)
            children = self._folder_children.get(item.id)
        if not children:
            return None
        store = Gio.ListStore(item_type=Folder)
        for child in children:
            store.append(child)
        return store

    def _setup_folder_sidebar(self) -> None:
        self.folder_list.set_model(self._folder_selection)
        factory = Gtk.SignalListItemFactory()
        factory.connect("setup", self._on_folder_row_setup)
        factory.connect("bind", self._on_folder_row_bind)
        factory.connect("unbind", self._on_folder_row_unbind)
        self.folder_list.set_factory(factory)

        # Shift+F10 / Menu opens the selected folder's menu, as in any list.
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._on_folder_list_key_pressed)
        self.folder_list.add_controller(keys)

    # setup: build one empty widget, reused for many folders as the list
    # scrolls. The expander draws the indent and the expand/collapse arrow.
    def _on_folder_row_setup(
        self, _factory: Gtk.SignalListItemFactory, item: Gtk.ListItem
    ) -> None:
        expander = Gtk.TreeExpander()
        expander.set_child(FolderRow())
        # The row's own click toggles an account open; the secondary button
        # opens the folder's own menu instead, and a long press does the same
        # on a touch screen.
        click = Gtk.GestureClick(button=Gdk.BUTTON_SECONDARY)
        click.connect("pressed", self._on_folder_row_right_click, item)
        expander.add_controller(click)
        long_press = Gtk.GestureLongPress()
        long_press.connect("pressed", self._on_folder_row_long_pressed, item)
        expander.add_controller(long_press)
        item.set_child(expander)

    # bind: fill an existing widget from its item. Runs on every scroll, so it
    # only copies fields across.
    def _on_folder_row_bind(
        self, _factory: Gtk.SignalListItemFactory, item: Gtk.ListItem
    ) -> None:
        expander = item.get_child()
        assert isinstance(expander, Gtk.TreeExpander)

        tree_list_row = item.get_item()
        assert isinstance(tree_list_row, Gtk.TreeListRow)
        expander.set_list_row(tree_list_row)

        row = expander.get_child()
        assert isinstance(row, FolderRow)

        entry = tree_list_row.get_item()
        # An account row is a heading over its folders, not somewhere to click.
        item.set_selectable(isinstance(entry, Folder))
        if isinstance(entry, Account):
            self._account_rows[entry.id] = row
            is_syncing = entry.id in self._syncing_account_ids
            row.bind_account(self._account_label(entry), tree_list_row, is_syncing)
            return

        assert isinstance(entry, Folder)
        self._folder_rows[entry.id] = row
        row.bind(entry, self._unread_badge(entry))

    # The folder under the pointer gets a menu of its own: hiding is a local
    # view choice, so it belongs beside the folder rather than only in a
    # settings page. Same anchoring as the conversation rows.
    def _on_folder_row_right_click(
        self,
        gesture: Gtk.GestureClick,
        _n_press: int,
        x: float,
        y: float,
        item: Gtk.ListItem,
    ) -> None:
        folder = self._folder_at(item)
        row_widget = gesture.get_widget()
        if folder is None or row_widget is None:
            return
        self._open_folder_menu(folder, row_widget, x, y)

    def _on_folder_row_long_pressed(
        self, gesture: Gtk.GestureLongPress, x: float, y: float, item: Gtk.ListItem
    ) -> None:
        if not _is_touch_press(gesture):
            return
        folder = self._folder_at(item)
        row_widget = gesture.get_widget()
        if folder is None or row_widget is None:
            return
        self._open_folder_menu(folder, row_widget, x, y)

    # Shift+F10 / Menu for the keyboard, anchored to the selected row.
    def _on_folder_list_key_pressed(
        self,
        _controller: Gtk.EventControllerKey,
        keyval: int,
        _keycode: int,
        state: Gdk.ModifierType,
    ) -> bool:
        if not _is_context_menu_key(keyval, state):
            return False
        tree_row = self._folder_selection.get_selected_item()
        if not isinstance(tree_row, Gtk.TreeListRow):
            return False
        folder = self._menu_folder(tree_row.get_item())
        row = self._folder_rows.get(folder.id) if folder is not None else None
        if folder is None or row is None:
            return False
        return self._open_folder_menu(folder, row, 16.0, row.get_height() / 2)

    # The folder a list item stands for, when it has a menu to offer.
    def _folder_at(self, item: Gtk.ListItem) -> Folder | None:
        position = item.get_position()
        if position == Gtk.INVALID_LIST_POSITION:
            return None
        tree_row = self._folder_tree_model.get_item(position)
        if not isinstance(tree_row, Gtk.TreeListRow):
            return None
        return self._menu_folder(tree_row.get_item())

    # Account headings offer no menu, and neither do the rows that aren't
    # database folders: the synthetic All Inboxes row, the Inbox and the
    # Outbox. Their "Hide Folder" target would be missing or refused, so the
    # item would look enabled and do nothing.
    def _menu_folder(self, entry: object) -> Folder | None:
        if not isinstance(entry, Folder):
            return None
        if entry.id == ALL_INBOXES_ID or not mail_sync.can_hide_folder(entry):
            return None
        return entry

    def _open_folder_menu(
        self, folder: Folder, source: Gtk.Widget, x: float, y: float
    ) -> bool:
        point = self._menu_point(self.folder_list, source, x, y)
        if point is None:
            return False
        menu = Gio.Menu()
        hide_item = Gio.MenuItem.new(_("Hide Folder"), None)
        hide_item.set_action_and_target_value(
            "win.hide-folder", GLib.Variant.new_int32(folder.id)
        )
        menu.append_item(hide_item)
        menu.append(_("Manage Folders"), "win.manage-folders")
        self._popup_menu(Gtk.PopoverMenu.new_from_model(menu), self.folder_list, point)
        return True

    # Hiding from the row's menu only touches the sidebar, so a toast that
    # offers to put it back is the whole confirmation.
    def _on_hide_folder(self, _action: Gio.SimpleAction, param: GLib.Variant) -> None:
        folder = self._folders_by_id.get(param.get_int32())
        if folder is None or not mail_sync.can_hide_folder(folder):
            return
        self._db.set_folder_hidden(folder.id, True)
        self._reload_folders()
        toast = Adw.Toast(
            title=_("{folder} hidden").format(folder=mail_sync.folder_label(folder)),
            button_label=_("Undo"),
        )
        toast.connect("button-clicked", self._on_show_folder, folder.id)
        self.toast_overlay.add_toast(toast)

    def _on_show_folder(self, _toast: Adw.Toast, folder_id: int) -> None:
        self._db.set_folder_hidden(folder_id, False)
        self._reload_folders()

    def _account_label(self, account: Account) -> str:
        if not self._settings.get_boolean(SETTING_ACCOUNT_DISPLAY_NAME):
            return account.email
        return account.display_name.strip() or account.email

    def _relabel_accounts(self) -> None:
        # Only the rows on screen; the rest pick the new label up when bound.
        for account_id, row in self._account_rows.items():
            account = self._accounts.get(account_id)
            if account is not None:
                row.set_account_label(self._account_label(account))

    def _inbox_folders(self) -> list[Folder]:
        return [
            folder
            for folder in self._folders_by_id.values()
            if mail_sync.folder_role(folder) is mail_sync.FolderRole.INBOX
        ]

    def _view_folders(self) -> list[Folder]:
        if self._is_unified():
            return self._inbox_folders()
        return [] if self._current_folder is None else [self._current_folder]

    def _is_unified(self) -> bool:
        return self._current_folder is self._all_inboxes_row

    def _unread_badge(self, folder: Folder) -> int:
        """What the sidebar shows next to a folder.

        Only the folders on screen are synced, so their local count is the
        accurate one -- and it drops the moment a message is read. Every other
        folder shows what the server last reported, since local rows there are
        whatever an earlier visit happened to leave behind.
        """
        if folder.id == ALL_INBOXES_ID:
            return sum(self._unread_badge(inbox) for inbox in self._inbox_folders())
        if any(shown.id == folder.id for shown in self._view_folders()):
            return self._db.unread_count_in_folder(folder.id)
        remote = self._remote_unread_counts.get(folder.id)
        if remote is None:
            return self._db.unread_count_in_folder(folder.id)
        return remote

    def _on_folder_row_unbind(
        self, _factory: Gtk.SignalListItemFactory, item: Gtk.ListItem
    ) -> None:
        tree_list_row = item.get_item()
        if isinstance(tree_list_row, Gtk.TreeListRow):
            entry = tree_list_row.get_item()
            if isinstance(entry, Folder):
                self._folder_rows.pop(entry.id, None)
            elif isinstance(entry, Account):
                self._account_rows.pop(entry.id, None)

        expander = item.get_child()
        if isinstance(expander, Gtk.TreeExpander):
            expander.set_list_row(None)

    # Select All Inboxes, else the first account's inbox, else its first folder.
    def _select_inbox_row(self) -> None:
        target = -1
        for position, folder in self._folder_positions():
            if target < 0:
                target = position
            if (
                folder.id == ALL_INBOXES_ID
                or mail_sync.folder_role(folder) == mail_sync.FolderRole.INBOX
            ):
                target = position
                break
        if target < 0:
            return

        # Row 0 is autoselected when the tree is built, so set_selected() may
        # emit nothing. Load the folder directly instead.
        self._suppress_folder_refresh = True
        self._folder_selection.set_selected(target)
        self._suppress_folder_refresh = False
        self._current_folder = None
        self._on_folder_selected(self._folder_selection, target, 1)

    # Every folder row in the flattened tree, with its position. Account rows
    # sit in the same model, so they are skipped here rather than at each caller.
    def _folder_positions(self) -> Iterator[tuple[int, Folder]]:
        for position in range(self._folder_tree_model.get_n_items()):
            tree_row = self._folder_tree_model.get_item(position)
            if isinstance(tree_row, Gtk.TreeListRow):
                folder = tree_row.get_item()
                if isinstance(folder, Folder):
                    yield position, folder

    def _on_folder_selected(
        self,
        selection: Gtk.SingleSelection,
        _position: int,
        _n_items: int,
    ) -> None:
        tree_list_row = selection.get_selected_item()
        if not isinstance(tree_list_row, Gtk.TreeListRow):
            return

        folder = tree_list_row.get_item()
        # Account headings sit in the same model and aren't somewhere to click.
        if not isinstance(folder, Folder):
            return
        previous = self._current_folder
        self._current_folder = folder
        # All Inboxes belongs to no account, so Compose falls back to the first.
        self._account = self._accounts.get(folder.account_id) or next(
            iter(self._accounts.values()), None
        )
        self._update_archive_button()
        if self._suppress_folder_refresh:
            return
        self._refresh_conversations()
        # Only sync on a real folder change — rebuilding the sidebar re-emits
        # selection-changed for the same folder, which would loop. A folder
        # synced moments ago is left alone: clicking back and forth between two
        # of them otherwise refetches both every time.
        if (previous is not None and previous.id == folder.id) or not self._is_online:
            return
        for shown in self._view_folders():
            age = time.monotonic() - self._folder_sync_times.get(shown.id, 0.0)
            if age >= FOLDER_SYNC_COOLDOWN_SECONDS:
                self._start_sync(
                    self._accounts[shown.account_id],
                    in_background=True,
                    folder_name=shown.name,
                    # Every other folder's badge is a STATUS round trip, and
                    # switching folders shouldn't wait on them; the poll timer
                    # and a manual refresh still bring them up to date.
                    should_count_unread=False,
                )

    # Rebuilding the tree destroys every row, which resets the user's
    # expand/collapse state, so only rebuild when the accounts, the folders or
    # their nesting actually changed. A plain badge/icon update refreshes the
    # rows in place.
    def _reload_folders(self) -> None:
        accounts = self._db.accounts()
        self._accounts = {account.id: account for account in accounts}
        folders = [
            folder
            for account in accounts
            for folder in sorted(
                self._db.folders_for_account(account.id), key=mail_sync.sidebar_key
            )
        ]
        self._folders_by_id = {folder.id: folder for folder in folders}
        # A hidden folder is still synced and addressable; it only leaves the
        # tree. _folders_by_id keeps every folder so mail can still be moved
        # into one, and showing it again needs no re-sync.
        visible = mail_sync.visible_folders(folders)
        # Two kinds of branch: top-level folders hang off their account, the
        # rest off their parent folder.
        self._account_roots = {}
        self._folder_children = {}
        for folder in visible:
            if folder.parent_id is None:
                self._account_roots.setdefault(folder.account_id, []).append(folder)
            else:
                self._folder_children.setdefault(folder.parent_id, []).append(folder)

        shape = (
            [account.id for account in accounts],
            [(folder.id, folder.parent_id) for folder in visible],
        )
        if shape != self._folder_shape:
            self._folder_shape = shape
            self._rebuild_folder_tree(accounts)

        # SQLite reuses the rowid of a deleted folder, so anything keyed by
        # folder id has to go when the folder does -- otherwise a new account
        # inherits the old one's badge, cooldown and paging state.
        live_ids = {folder.id for folder in folders} | {ALL_INBOXES_ID}
        for cache in (
            self._loaded_counts,
            self._folders_with_more_mail,
            self._folder_sync_times,
            self._remote_unread_counts,
        ):
            for folder_id in set(cache) - live_ids:
                del cache[folder_id]

        # Nothing is selected on a first run, after the open folder was pruned
        # along with its account, or after it was hidden. An account row can't
        # stand in: it is only a heading, so the list would sit empty with no
        # way back. All Inboxes is in shown_ids because it is not a database
        # row -- it leaves the sidebar in _rebuild_folder_tree instead, with
        # the second account.
        shown_ids = {folder.id for folder in visible} | {ALL_INBOXES_ID}
        if (
            self._current_folder is not None
            and self._current_folder.id not in shown_ids
        ):
            self._current_folder = None
        if self._current_folder is None:
            self._select_inbox_row()

        # All Inboxes rides along; _folder_rows only holds it while it is shown.
        for folder in (*visible, self._all_inboxes_row):
            row = self._folder_rows.get(folder.id)
            if row is not None:
                row.bind(folder, self._unread_badge(folder))

        self._push_tray_unread(folders)
        # Every path that adds or removes an account ends up here.
        self._watch_inboxes()

    def _push_tray_unread(self, folders: list[Folder]) -> None:
        app = cast("PostcardApplication | None", self.get_application())
        if app is None:
            return
        app.tray.set_unread(
            sum(
                self._unread_badge(folder)
                for folder in folders
                if mail_sync.folder_role(folder) is mail_sync.FolderRole.INBOX
            )
        )

    def _rebuild_folder_tree(self, accounts: list[Account]) -> None:
        # Preserve the selection by folder id, not row index — pruning stale
        # folders shifts the indices. Re-selecting is suppressed so it doesn't
        # rebuild the conversation list; callers refresh that explicitly.
        keep = self._current_folder

        self._suppress_folder_refresh = True

        self._folder_rows.clear()
        self._account_rows.clear()
        self._folder_root_store.remove_all()
        # With a single account it would just be that account's Inbox again.
        if len(accounts) > 1:
            self._folder_root_store.append(self._all_inboxes_row)
        elif keep is self._all_inboxes_row:
            keep = None
        for account in accounts:
            self._folder_root_store.append(account)

        # Row 0 can now be the All Inboxes row rather than an ignored account
        # heading, so filling the store has already moved _current_folder.
        self._current_folder = keep
        if keep is not None:
            self._select_folder_by_id(keep.id)

        self._suppress_folder_refresh = False

    def _select_folder_by_id(self, folder_id: int) -> None:
        for position, folder in self._folder_positions():
            if folder.id == folder_id:
                self._folder_selection.set_selected(position)
                return

    # --- the conversation list: contents, search, and paging --------------

    # Rebuild the conversation list from the folders on screen, applying the
    # search query if one is typed. Called on folder change and search change.
    # keep_id re-selects that conversation if it's still in the list, so a mail
    # action can refresh without reloading the reader.
    def _refresh_conversations(self, keep_id: int | None = None) -> None:
        if self._current_folder is None:
            return

        vadjustment = self.conversation_scroller.get_vadjustment()
        scroll_position = vadjustment.get_value() if vadjustment else 0.0

        matches = self._matching_conversations(keep_id)
        self._replace_conversations(matches, keep_id)
        self._show_list_or_placeholder()
        self._update_reader()
        self._restore_scroll(vadjustment, scroll_position)

    def _matching_conversations(self, keep_id: int | None) -> list[Conversation]:
        """The conversations on screen, narrowed by the search box and filter."""
        folder_ids = [folder.id for folder in self._view_folders()]
        query = self.search_entry.get_text().strip()
        matches = (
            self._db.search_conversations(folder_ids, query)
            if query
            else self._db.conversations_in_folders(folder_ids)
        )

        if not self.unread_button.get_active():
            return matches
        # Keep the conversation being read (keep_id) even once it's marked read,
        # so opening a mail here doesn't make it vanish under you; it drops out
        # on the next refresh when you move to another.
        return [item for item in matches if item.is_unread or item.id == keep_id]

    def _replace_conversations(
        self, matches: list[Conversation], keep_id: int | None
    ) -> None:
        """Swap in the new list, keeping keep_id selected if it survived.

        MultiSelection tracks positions while keep_id tracks the conversation
        itself, so the selection is cleared before the store is spliced and
        restored by identity afterwards. _selection_update_in_progress holds off
        the reader until both halves are done.
        """
        target = -1
        if keep_id is not None:
            target = next(
                (i for i, item in enumerate(matches) if item.id == keep_id), -1
            )

        # Read before the splice: it recycles the row widgets, so afterwards
        # the keyboard focus has already left the list.
        focus = self.get_focus()
        has_focused_row = focus is not None and focus.is_ancestor(
            self.conversation_list
        )

        store = self._conversation_store
        self._selection_update_in_progress = True
        try:
            self._selection.unselect_all()
            store.splice(0, store.get_n_items(), matches)
            if target >= 0:
                self._selection.select_item(target, True)
                # Clicking a row focuses it, and the splice above drops that
                # widget; GtkListView then focuses its first row, dragging the
                # list back to the top. Put the focus back on the row being
                # read. Only while the list had it, so a background refresh
                # can't steal it from the search entry or the reader.
                if has_focused_row:
                    self.conversation_list.scroll_to(
                        target, Gtk.ListScrollFlags.FOCUS, None
                    )
        finally:
            self._selection_update_in_progress = False

    def _show_list_or_placeholder(self) -> None:
        if self._conversation_store.get_n_items() > 0:
            page = PAGE_LIST
        elif self._is_view_syncing():
            page = PAGE_LOADING
        else:
            page = PAGE_EMPTY
        self.conversation_stack.set_visible_child_name(page)

    @staticmethod
    def _restore_scroll(vadjustment: Gtk.Adjustment | None, position: float) -> None:
        """Put the scroll position back after the store was replaced.

        Deferred to an idle callback because the new contents have not been
        laid out yet, so get_upper() is still the old value.
        """
        if vadjustment is None or position <= 0:
            return

        def apply() -> bool:
            highest = vadjustment.get_upper() - vadjustment.get_page_size()
            vadjustment.set_value(min(position, highest))
            return False

        GLib.idle_add(apply)

    # Debounce keystrokes: query the database ~200ms after typing stops instead
    # of on every letter.
    def _on_search_changed(self, _entry: Gtk.SearchEntry) -> None:
        if self._search_timeout:
            GLib.source_remove(self._search_timeout)
        self._search_timeout = GLib.timeout_add(
            SEARCH_DEBOUNCE_MS, self._on_search_timeout
        )

    def _on_search_timeout(self) -> bool:
        self._search_timeout = 0
        self._refresh_conversations()
        return False

    # Closing the search bar clears the query so the full list comes back.
    def _on_search_mode_changed(
        self, search_bar: Gtk.SearchBar, _param: GObject.ParamSpec
    ) -> None:
        if not search_bar.get_search_mode():
            self.search_entry.set_text("")

    def _on_unread_toggled(self, _button: Gtk.ToggleButton) -> None:
        self._refresh_conversations()

    # Potentially thousands of rows, so this uses the scalable GTK4 pattern: a
    # GListStore of data, a MultiSelection wrapper, and a factory that recycles
    # a handful of ConversationRow widgets as you scroll.
    def _setup_conversation_list(self) -> None:
        self._selection.connect("selection-changed", self._on_selection_changed)

        self.conversation_list.set_model(self._selection)
        self.conversation_list.set_factory(self._build_conversation_factory())

        # Shift+F10 / Menu opens the selected row's menu, as in any list.
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._on_conversation_key_pressed)
        self.conversation_list.add_controller(keys)

    # Scrolling to the bottom pulls the next-older page for every folder on
    # screen that the last sync said has more to fetch, each at its own offset.
    def _on_list_edge_reached(
        self, _scroller: Gtk.ScrolledWindow, pos: Gtk.PositionType
    ) -> None:
        if pos != Gtk.PositionType.BOTTOM or not self._is_online:
            return
        if self._is_view_syncing():
            return
        for folder in self._view_folders():
            if not self._folders_with_more_mail.get(folder.id, False):
                continue
            self._start_sync(
                self._accounts[folder.account_id],
                in_background=True,
                folder_name=folder.name,
                offset=self._loaded_counts.get(folder.id, 0),
            )

    def _on_selection_changed(
        self, _selection: Gtk.MultiSelection, _position: int, _n_items: int
    ) -> None:
        if self._selection_update_in_progress:
            return
        self._update_reader()

    def _build_conversation_factory(self) -> Gtk.SignalListItemFactory:
        factory = Gtk.SignalListItemFactory()

        # setup: build one empty widget. Runs rarely (only when GTK needs a new
        # reusable row), so it's fine to allocate here. A right-click gesture
        # opens the actions menu for that row; a long press does the same for
        # touch screens.
        def on_setup(_factory: Gtk.SignalListItemFactory, item: Gtk.ListItem) -> None:
            row = ConversationRow(self._avatars)
            gesture = Gtk.GestureClick(button=Gdk.BUTTON_SECONDARY)
            gesture.connect("pressed", self._on_row_right_click, item)
            row.add_controller(gesture)
            long_press = Gtk.GestureLongPress()
            long_press.connect("pressed", self._on_row_long_pressed, item)
            row.add_controller(long_press)
            item.set_child(row)

        # bind: fill an existing widget from its item. Runs often (every
        # scroll), so keep it cheap — just copy fields across.
        def on_bind(_factory: Gtk.SignalListItemFactory, item: Gtk.ListItem) -> None:
            row = item.get_child()
            conversation = item.get_item()
            assert isinstance(row, ConversationRow)
            assert isinstance(conversation, Conversation)
            self._bound_rows[conversation] = row
            self._bind_row(row, conversation)

        def on_unbind(_factory: Gtk.SignalListItemFactory, item: Gtk.ListItem) -> None:
            conversation = item.get_item()
            if not isinstance(conversation, Conversation):
                return
            if self._bound_rows.get(conversation) is item.get_child():
                del self._bound_rows[conversation]

        factory.connect("setup", on_setup)
        factory.connect("bind", on_bind)
        factory.connect("unbind", on_unbind)
        return factory

    def _bind_row(self, row: ConversationRow, conversation: Conversation) -> None:
        account, folder = self._origin(conversation.latest) or (None, None)
        row.bind(
            conversation,
            is_outgoing=folder is not None and mail_sync.is_outgoing(folder),
            account_label=account.short_label
            if account is not None and self._is_unified()
            else "",
            is_12_hour_clock=self._is_12_hour_clock,
        )

    # Read the clock format once, then follow it as the user changes it.
    # Without a portal (or an older one with no ReadOne) times stay 24-hour.
    def _watch_clock_format(self) -> None:
        try:
            bus = Gio.bus_get_sync(Gio.BusType.SESSION)
        except GLib.Error:
            logger.info("no session bus, showing 24-hour times")
            return
        self._clock_subscription = bus.signal_subscribe(
            PORTAL_NAME,
            SETTINGS_INTERFACE,
            "SettingChanged",
            PORTAL_PATH,
            CLOCK_NAMESPACE,
            Gio.DBusSignalFlags.NONE,
            self._on_clock_setting_changed,
            None,
        )
        bus.call(
            PORTAL_NAME,
            PORTAL_PATH,
            SETTINGS_INTERFACE,
            "ReadOne",
            GLib.Variant("(ss)", (CLOCK_NAMESPACE, CLOCK_KEY)),
            GLib.VariantType("(v)"),
            Gio.DBusCallFlags.NONE,
            -1,
            None,
            self._on_clock_format_read,
            None,
        )

    def _on_clock_format_read(
        self, bus: Gio.DBusConnection, result: Gio.AsyncResult, _data: object
    ) -> None:
        try:
            (value,) = bus.call_finish(result).unpack()
        except GLib.Error:
            logger.info("could not read the clock format, showing 24-hour times")
            return
        self._set_clock_format(value)

    def _on_clock_setting_changed(
        self,
        _bus: Gio.DBusConnection,
        _sender: str | None,
        _path: str,
        _interface: str,
        _signal: str,
        parameters: GLib.Variant,
        _data: object,
    ) -> None:
        _namespace, key, value = parameters.unpack()
        if key == CLOCK_KEY:
            self._set_clock_format(value)

    # Repaint every timestamp on screen in the new format. Rows off screen
    # pick it up when bound; the reader is rebuilt, as its times are baked
    # into its labels.
    def _set_clock_format(self, value: object) -> None:
        is_12_hour_clock = value == "12h"
        if is_12_hour_clock == self._is_12_hour_clock:
            return
        self._is_12_hour_clock = is_12_hour_clock
        for conversation, row in self._bound_rows.items():
            self._bind_row(row, conversation)
        self._rendered_id = None
        self._update_reader()

    def _on_search_action(self, _action: Gio.SimpleAction, _param: object) -> None:
        self.search_bar.set_search_mode(not self.search_bar.get_search_mode())

    def _on_refresh_clicked(self, *_args: object) -> None:
        # Not in the background, so this is also the way past the sync cooldown
        # on the open folder.
        self._sync_all()

    # --- the reading pane: thread, bodies, and attachments ----------------

    def _update_reader(self) -> None:
        # The conversation store only exists once a mail view is loaded, and
        # there is nothing to read before then.
        if self._account is None:
            return
        selected = self._selected_conversations()
        self._update_unsubscribe_action()
        if len(selected) != 1:
            self._rendered_id = None
            self._active_view = None
            self._set_reply_forward_enabled(False)
            self._set_mail_actions_enabled(bool(selected))
            if selected:
                self._update_action_buttons(selected)
            # Hiding the pane isn't enough: the views behind it keep their
            # WebViews, and each one holds a web process open.
            self._clear_thread()
            self.reader_stack.set_visible_child_name(PAGE_EMPTY)
            return

        conversation = selected[0]
        self._update_action_buttons(selected)
        self._set_reply_forward_enabled(False)

        # Already showing this thread (e.g. after a flag change) — don't rebuild.
        if conversation.id == self._rendered_id:
            view = self._active_view
            self._set_reply_forward_enabled(view is not None and view.raw is not None)
            self.reader_stack.set_visible_child_name(PAGE_MESSAGE)
            return

        self._rendered_id = conversation.id
        self._active_view = None
        self._render_thread(conversation)
        # Guarded: _toggle_flag on an already-read thread would flip it unread.
        if conversation.is_unread:
            self._toggle_read([conversation])

    def _update_action_buttons(self, selected: list[Conversation]) -> None:
        self._set_mail_actions_enabled(True)

        # Built per selection rather than per folder change: the menu lists one
        # account's folders, and a selection spanning accounts gets no menu.
        source = self._move_source(selected)
        self.move_button.set_sensitive(source is not None)
        if source is not None:
            self.move_button.set_menu_model(self._build_move_menu("win", *source))

        if any(conversation.is_unread for conversation in selected):
            self.mark_read_button.set_icon_name("mail-read-symbolic")
            self.mark_read_button.set_tooltip_text(_("Mark Read"))
        else:
            self.mark_read_button.set_icon_name("mail-unread-symbolic")
            self.mark_read_button.set_tooltip_text(_("Mark Unread"))

        if any(conversation.is_starred for conversation in selected):
            self.star_button.set_icon_name("starred-symbolic")
            self.star_button.set_tooltip_text(_("Unstar"))
        else:
            self.star_button.set_icon_name("non-starred-symbolic")
            self.star_button.set_tooltip_text(_("Star"))

    # Empty the reading pane, releasing each view's WebView as it goes.
    def _clear_thread(self) -> None:
        child = self.thread_box.get_first_child()
        while child is not None:
            next_child = child.get_next_sibling()
            self.thread_box.remove(child)
            if isinstance(child, MessageView):
                child.release()
            child = next_child

    # Build one MessageView per email, newest first. The newest starts expanded
    # (which loads its body); older ones load lazily when the user expands them.
    def _render_thread(self, conversation: Conversation) -> None:
        self.reader_subject.set_label(conversation.subject)
        self._clear_thread()

        should_load_remote_images = self._settings.get_boolean("load-remote-images")
        # A conversation never spans folders, so one lookup covers the thread.
        account, folder = self._origin(conversation.latest) or (None, None)
        # Which of my accounts got this -- the reader's version of the list
        # row's account label, so it appears where that does: only while
        # several inboxes are merged, and never in an outgoing folder, where
        # the account is the sender and the real recipient is under Details.
        is_outgoing = folder is not None and mail_sync.is_outgoing(folder)
        delivered_to = (
            account.email
            if account is not None and self._is_unified() and not is_outgoing
            else ""
        )
        emails = list(reversed(conversation.emails))
        for index, mail in enumerate(emails):
            is_newest = index == 0
            view = MessageView(
                mail,
                on_load=self._load_body,
                on_save_attachment=self._save_attachment,
                on_open_attachment=self._open_attachment,
                on_rendered=self._on_newest_rendered if is_newest else None,
                is_expanded=is_newest,
                should_load_remote_images=should_load_remote_images,
                is_12_hour_clock=self._is_12_hour_clock,
                delivered_to=delivered_to,
                avatars=self._avatars,
            )
            self.thread_box.append(view)

        self.reader_stack.set_visible_child_name(PAGE_MESSAGE)

    def _on_newest_rendered(self, view: MessageView) -> None:
        if len(self._selected_conversations()) != 1:
            return
        self._active_view = view
        self._set_reply_forward_enabled(True)
        # The newest body may only just have arrived over the network.
        self._update_unsubscribe_action()

    # Fetch one message's raw bytes for a MessageView: serve the cached copy if
    # we have it, else pull it over IMAP on a worker thread. (Marking read is
    # handled once per conversation in _update_reader.)
    def _load_body(self, mail: Email, callback: LoadCallback) -> None:
        cached = self._db.get_raw_message(mail.id)
        if cached is not None:
            callback(cached, None)
            return

        if not mail.server_id:
            # No UID and no cached copy: nothing to fetch until the next sync.
            callback(None, _("This message hasn't finished syncing yet."))
            return

        origin = self._origin(mail)
        if origin is None:
            callback(None, _("This message's mailbox is no longer available."))
            return
        account, folder = origin

        request = BodyRequest(
            email_id=mail.id,
            uid=mail.server_id,
            folder_name=folder.name,
            uidvalidity=folder.uidvalidity,
        )
        thread = threading.Thread(
            target=self._body_worker,
            args=(account, request, callback),
            daemon=True,
        )
        thread.start()

    # Runs on the worker thread: network only, no Gtk/database access. Takes a
    # snapshot rather than the Email, which the main thread may mutate.
    def _body_worker(
        self,
        account: Account,
        request: BodyRequest,
        callback: LoadCallback,
    ) -> None:
        credential = secrets.credential_for(account)
        if credential is None:
            logger.warning("could not sign in to account %s", account.email)
            GLib.idle_add(
                self._deliver_body,
                callback,
                request.email_id,
                None,
                _("Could not sign in to this account."),
            )
            return

        try:
            raw = mail_sync.fetch_full_message(
                account,
                credential,
                request.folder_name,
                request.uid,
                uidvalidity=request.uidvalidity,
            )
        except Exception as error:
            logger.exception(
                "could not fetch message uid %s from %s (account %s)",
                request.uid,
                request.folder_name,
                account.email,
            )
            _is_auth_failure, message = errors.classify(error, account.imap_host)
            GLib.idle_add(self._deliver_body, callback, request.email_id, None, message)
            return
        GLib.idle_add(self._deliver_body, callback, request.email_id, raw, None)

    def _deliver_body(
        self,
        callback: LoadCallback,
        email_id: int,
        raw: bytes | None,
        error: str | None,
    ) -> bool:
        if raw is not None:
            self._db.save_raw_message(email_id, raw)
        callback(raw, error)
        return False

    def _save_attachment(self, attachment: Attachment) -> None:
        dialog = Gtk.FileDialog(initial_name=attachment.filename)
        dialog.save(self, None, self._on_save_dialog_done, attachment)

    def _on_save_dialog_done(
        self,
        dialog: Gtk.FileDialog,
        result: Gio.AsyncResult,
        attachment: Attachment,
    ) -> None:
        try:
            file = dialog.save_finish(result)
        except GLib.Error as error:
            if not error.matches(Gtk.dialog_error_quark(), Gtk.DialogError.DISMISSED):
                logger.warning(
                    "could not choose where to save %s: %s",
                    attachment.filename,
                    error.message,
                )
                self._toast(_("Couldn't save {name}.").format(name=attachment.filename))
            return

        # A full disk or a read-only target fails here, not in save_finish. Left
        # unhandled the exception is swallowed by PyGObject and the user sees
        # neither the "Saved" toast nor any reason why.
        try:
            file.replace_contents(
                attachment.content, None, False, Gio.FileCreateFlags.NONE, None
            )
        except GLib.Error as error:
            logger.exception("could not save attachment to %s", file.get_path())
            self._toast(
                _("Couldn't save {name}: {msg}").format(
                    name=attachment.filename, msg=error.message
                )
            )
            return

        self._toast(_("Saved {name}.").format(name=attachment.filename))

    # Not /tmp: Flatpak gives the instance a private one, and the document
    # portal can't hand a file from there to another app -- the launch fails.
    def _open_attachment(self, attachment: Attachment) -> None:
        # Server-supplied name; "../../.bashrc" would otherwise escape the dir.
        name = Path(attachment.filename).name or "attachment"
        directory = Path(GLib.get_user_cache_dir()) / "attachments"
        shutil.rmtree(directory, ignore_errors=True)  # keep only the newest copy
        path = directory / name
        try:
            directory.mkdir(parents=True, exist_ok=True)
            path.write_bytes(attachment.content)
        except OSError:
            logger.exception("could not write attachment %s to %s", name, path)
            self._toast(_("Couldn't open {name}.").format(name=attachment.filename))
            return

        launcher = Gtk.FileLauncher(file=Gio.File.new_for_path(str(path)))
        # Server-supplied bytes: make the portal ask which app, so one click
        # can't hand an arbitrary file straight to its default handler.
        launcher.set_always_ask(True)
        launcher.launch(self, None, self._on_launch_done, attachment.filename)

    def _on_launch_done(
        self,
        launcher: Gtk.FileLauncher,
        result: Gio.AsyncResult,
        filename: str,
    ) -> None:
        try:
            launcher.launch_finish(result)
        except GLib.Error as error:
            if error.matches(Gio.io_error_quark(), Gio.IOErrorEnum.CANCELLED):
                return
            logger.warning("could not open attachment %s: %s", filename, error.message)
            self._toast(_("Couldn't open {name}.").format(name=filename))

    # The newest message speaks for the list: an older one may carry a token
    # the sender has since rotated. Read from the cached body, so a message
    # not downloaded yet has no target until its view renders.
    def _unsubscribe_target(self) -> Unsubscribe | None:
        conversation = self._selected_conversation()
        if conversation is None:
            return None
        raw = self._db.get_raw_message(conversation.latest.id)
        return None if raw is None else parse_unsubscribe(raw)

    def _update_unsubscribe_action(self) -> None:
        is_enabled = self._unsubscribe_target() is not None
        self._set_actions_enabled(("unsubscribe",), is_enabled)

    def _on_unsubscribe(self, _action: Gio.SimpleAction, _param: object) -> None:
        target = self._unsubscribe_target()
        if target is None:
            return
        # Without a One-Click header the list wants a human at the other end,
        # and nothing is sent from here: hand it to the browser, or to the
        # composer if all the list published was a mailto.
        if not target.is_one_click:
            if target.url:
                Gtk.UriLauncher(uri=target.url).launch(self, None, None)
            else:
                self.open_mailto(target.mailto, self._account_for_reply())
            return

        # A one-click POST cannot be taken back, and its address comes out of a
        # stranger's header, so name where the request is going before making
        # it. Cancel stays the default: a stray Enter must not unsubscribe.
        dialog = Adw.AlertDialog(
            heading=_("Unsubscribe from this list?"),
            body=_("A request will be sent to {destination}.").format(
                destination=urlparse(target.url).hostname or target.url
            ),
        )
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("unsubscribe", _("Unsubscribe"))
        dialog.set_response_appearance("unsubscribe", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("cancel")
        dialog.connect("response", self._on_unsubscribe_response, target.url)
        dialog.present(self)

    def _on_unsubscribe_response(
        self,
        _dialog: Adw.AlertDialog,
        response: str,
        url: str,
    ) -> None:
        if response != "unsubscribe":
            return
        thread = threading.Thread(
            target=self._unsubscribe_worker, args=(url,), daemon=True
        )
        thread.start()

    # Runs on the worker thread: network only, no Gtk/database access. Takes the
    # url as a plain string, and needs no credentials -- the list authenticates
    # the request by the opaque token already in the URL.
    def _unsubscribe_worker(self, url: str) -> None:
        try:
            mail_sync.post_unsubscribe(url)
        except Exception:
            logger.exception(
                "could not unsubscribe via %s", urlparse(url).hostname or url
            )
            GLib.idle_add(self._on_unsubscribed, False)
            return
        GLib.idle_add(self._on_unsubscribed, True)

    # Not errors.classify(): it is for IMAP/SMTP and HTTPError
    # subclasses OSError, so it would answer "couldn't reach the mail server".
    def _on_unsubscribed(self, is_done: bool) -> bool:
        if not is_done:
            self._toast(_("Couldn't unsubscribe. The list didn't accept the request."))
            return False
        self._toast(_("Unsubscribed. It can take a few days to take effect."))
        return False

    # --- syncing, the Outbox, and the connection banner -------------------

    def _drain_outbox(self, account: Account) -> None:
        if account.id in self._draining_account_ids:
            return

        outbox = self._db.get_folder_by_name(account.id, mail_sync.OUTBOX_FOLDER)
        if outbox is None:
            return

        pending = self._db.emails_in_folder(outbox.id)
        if not pending:
            return

        jobs = []
        for mail in pending:
            raw = self._db.get_raw_message(mail.id)
            if raw is None:
                continue
            jobs.append((mail.id, mail.subject, compose.extract_recipients(raw), raw))
        if not jobs:
            return

        self._draining_account_ids.add(account.id)
        thread = threading.Thread(
            target=self._outbox_worker,
            args=(account, jobs),
            daemon=True,
        )
        thread.start()

    # Runs on the worker thread: network only, no Gtk/database access. Failures
    # travel back as the exception itself -- the mail stays in the Outbox, so
    # the user has to be told why rather than left believing it was sent.
    def _outbox_worker(
        self,
        account: Account,
        jobs: list[tuple[int, str, list[str], bytes]],
    ) -> None:
        credential = secrets.credential_for(account)
        if credential is None:
            logger.warning(
                "could not sign in to %s; the Outbox stays queued", account.email
            )
            # Still report back, so the account isn't left marked as draining.
            GLib.idle_add(self._on_outbox_drained, account, [])
            return

        results: list[OutboxResult] = []
        for email_id, subject, recipients, raw in jobs:
            try:
                mail_sync.send_message(
                    account, credential, account.email, recipients, raw
                )
            except Exception as error:
                logger.exception(
                    "could not send queued message %d (%r) to %s via %s",
                    email_id,
                    subject,
                    ", ".join(recipients),
                    account.smtp_host,
                )
                results.append(OutboxResult(email_id, subject, raw, error))
            else:
                results.append(OutboxResult(email_id, subject, raw, None))
        GLib.idle_add(self._on_outbox_drained, account, results)

    # Files under the account that sent, not the open one; dropping a stale one would
    # leave the mail in the Outbox to go out twice.
    def _on_outbox_drained(self, account: Account, results: list[OutboxResult]) -> bool:
        self._draining_account_ids.discard(account.id)
        sent: Folder | None = None
        sent_count = 0
        for result in results:
            if result.error is not None:
                continue
            if sent is None:
                sent = mail_sync.sent_folder(self._db, account.id)
            # extract_recipients keeps only the addresses, so this row's initials
            # come from the address where a freshly composed one has a name.
            recipient = next(iter(compose.extract_recipients(result.raw)), "")
            row = self._db.save_email(
                sent.id,
                sender=account.email,
                sender_address=account.email,
                recipient=recipient,
                recipient_address=recipient,
                subject=result.subject,
                preview=result.subject,
                date=datetime.now().astimezone().isoformat(),
                is_unread=False,
            )
            self._db.save_raw_message(row.id, result.raw)
            self._db.delete_email(result.email_id)
            sent_count += 1

        if sent_count:
            self._reload_folders()
            self._refresh_conversations()
            self._toast(_("Sent {n} queued message(s).").format(n=sent_count))

        # Queued mail that could not be sent is still in the Outbox, so say so
        # -- silently leaving it there reads as "sent" to the user.
        send_errors = [result.error for result in results if result.error is not None]
        if send_errors:
            is_auth_failure, message = errors.classify(
                send_errors[0], account.smtp_host
            )
            self._show_connection_banner(
                ngettext(
                    "Couldn't send a queued message. {reason}",
                    "Couldn't send {n} queued messages. {reason}",
                    len(send_errors),
                ).format(n=len(send_errors), reason=message),
                self._retry_button_label(is_auth_failure),
            )
        return False

    def _start_sync(
        self,
        account: Account,
        in_background: bool = False,
        folder_name: str | None = None,
        offset: int = 0,
        should_count_unread: bool = True,
    ) -> None:
        # Don't pile background syncs (folder clicks, the poll timer) on top of
        # one already running for the same account.
        if in_background and account.id in self._syncing_account_ids:
            return

        self._set_syncing(account.id, True)
        if self.conversation_stack.get_visible_child_name() == PAGE_EMPTY:
            self.conversation_stack.set_visible_child_name(PAGE_LOADING)
        thread = threading.Thread(
            target=self._sync_worker,
            args=(account, folder_name, offset, should_count_unread),
            daemon=True,
        )
        thread.start()

    # Send and fetch for every account. The folders on screen are the ones
    # worth naming; the rest get their inbox.
    # ponytail: one thread per account at once, which is fine for a handful --
    # queue them if someone turns up with twenty.
    def _sync_all(self, in_background: bool = False) -> None:
        open_names = {folder.account_id: folder.name for folder in self._view_folders()}
        for account in self._accounts.values():
            self._drain_outbox(account)
            self._start_sync(
                account,
                in_background=in_background,
                folder_name=open_names.get(account.id),
            )

    # The safety net under the inbox watchers: it refreshes the open folder,
    # every badge and flags changed elsewhere, and catches a missed push.
    def _schedule_sync(self) -> None:
        if not self._sync_timer_id:
            self._sync_timer_id = GLib.timeout_add_seconds(
                SYNC_POLL_SECONDS, self._on_sync_tick
            )

    def _on_sync_tick(self) -> bool:
        if self._accounts and self._is_online:
            self._sync_all(in_background=True)
        return True

    # Offline, the watchers are stopped (close_sessions) and stay stopped until
    # the network returns, rather than retrying into nothing. The callback runs
    # on a watcher thread, so it only hands over to the main loop.
    def _watch_inboxes(self) -> None:
        if self._is_online:
            mail_sync.watch_inboxes(
                self._accounts.values(),
                secrets.credential_for,
                lambda account_id: GLib.idle_add(self._on_inbox_changed, account_id),
            )

    # Synced as the inbox whatever folder is open, since that is where the
    # change is; the list on screen refreshes from the database either way.
    def _on_inbox_changed(self, account_id: int) -> bool:
        account = self._accounts.get(account_id)
        if account is None or not self._is_online:
            return False
        if account_id in self._syncing_account_ids:
            self._resync_account_ids.add(account_id)
            return False
        self._start_sync(account, in_background=True)
        return False

    # Runs on the worker thread: network only, no Gtk/database access.
    def _sync_worker(
        self,
        account: Account,
        folder_name: str | None,
        offset: int,
        should_count_unread: bool,
    ) -> None:
        credential = secrets.credential_for(account)
        if credential is None:
            logger.warning("could not sign in to account %s", account.email)
            GLib.idle_add(
                self._on_sync_error,
                account,
                True,
                _("Could not sign in to this account."),
            )
            return

        try:
            result = mail_sync.fetch_mailbox(
                account,
                credential,
                folder_name,
                offset=offset,
                should_count_unread=should_count_unread,
            )
        except Exception as error:
            logger.exception(
                "sync failed for %s on %s (folder %s, offset %d)",
                account.email,
                account.imap_host,
                folder_name or "inbox",
                offset,
            )
            is_auth_failure, message = errors.classify(error, account.imap_host)
            GLib.idle_add(self._on_sync_error, account, is_auth_failure, message)
            return
        GLib.idle_add(self._on_sync_done, account, result)

    # A sync still in flight when its account was deleted: filing its mail
    # would recreate the folders that went with it.
    def _is_stale(self, account: Account) -> bool:
        return account.id not in self._accounts

    def _on_sync_done(self, account: Account, result: mail_sync.SyncResult) -> bool:
        # Before the staleness check: a dropped callback still has to release
        # the spinner and the Refresh button.
        self._set_syncing(account.id, False)
        if self._is_stale(account):
            return False

        # Remember the open conversation so a background poll doesn't yank it.
        selected = self._selected_conversation()
        keep_id = selected.id if selected is not None else None

        mailboxes = [
            mailbox
            for mailbox in result.folders
            if mailbox.name not in mail_sync.NAMESPACE_ROOTS
        ]

        self._store_mailboxes(account, mailboxes)

        if mailboxes:
            # Keeping only the local Outbox clears stale rows like a duplicate
            # "INBOX" from earlier versions.
            names = {box.name for box in mailboxes} | {mail_sync.OUTBOX_FOLDER}
            self._db.prune_folders(account.id, names)

        target = self._db.get_or_create_folder(
            account.id, result.folder, mail_sync.icon_for_folder(result.folder)
        )
        if self._db.set_folder_uidvalidity(target.id, result.uidvalidity):
            # The cache is gone: the paging depth and any pending-move
            # tombstones name old UIDs. A pending move's own placeholders are
            # handled by _restore_originals and _select.
            # ponytail: a change seen by an older-page fetch refills only that
            # page until the next poll brings the newest one back.
            logger.info(
                "%s on %s has a new UIDVALIDITY; dropped its cached mail",
                result.folder,
                account.email,
            )
            self._loaded_counts.pop(target.id, None)
            for key in [key for key in self._move_tombstones if key[0] == target.id]:
                del self._move_tombstones[key]
        new_messages: list[mail_sync.MessageHeader] = []
        for message in result.messages:
            if (target.id, message.uid) in self._move_tombstones:
                continue
            added = self._db.save_incoming_email(target.id, message)
            if added and message.is_unread:
                new_messages.append(message)
        if result.all_uids is not None:
            self._db.prune_stale_emails(target.id, result.all_uids)
            # Do this after filtering the fetched headers: an older snapshot
            # can still contain a UID that the authoritative set says has
            # already left the source folder.
            self._confirm_move_tombstones(target.id, result.all_uids)
        self._db.reassign_conversations(target.id)

        # From every fetched header, not just the newly added ones, so an
        # existing install fills its contacts on the next sync.
        self._db.save_contacts(
            [address for message in result.messages for address in message.addresses]
        )

        # Update paging state: track the deepest page loaded (max() so a
        # newest-page poll never forgets how far the user has scrolled back),
        # and offer "more" only while messages remain beyond it.
        reached = result.offset + len(result.messages)
        loaded = min(result.exists, max(self._loaded_counts.get(target.id, 0), reached))
        self._loaded_counts[target.id] = loaded
        self._folders_with_more_mail[target.id] = result.exists > loaded
        self._folder_sync_times[target.id] = time.monotonic()

        arrived_elsewhere = self._apply_unread_counts(account, result.unread_counts)

        self._reload_folders()
        self._refresh_conversations(keep_id=keep_id)
        self._sync_failures.pop(account.id, None)
        self._show_sync_failures()

        self._notify_arrivals(account.id, new_messages, target.id, arrived_elsewhere)

        if account.id in self._resync_account_ids:
            self._resync_account_ids.discard(account.id)
            self._start_sync(account, in_background=True)
        return False

    def _store_mailboxes(
        self, account: Account, mailboxes: list[mail_sync.MailboxInfo]
    ) -> None:
        """Create a row for every listed mailbox, then nest them.

        Two passes, because a Graph parent is named by id and need not come
        before its children the way an IMAP name prefix does.
        """
        stored = [
            (
                mailbox,
                self._db.get_or_create_folder(
                    account.id, mailbox.name, mail_sync.icon_for_mailbox(mailbox)
                ),
            )
            for mailbox in mail_sync.creation_order(mailboxes)
        ]
        for mailbox, folder in stored:
            parent = self._db.get_folder_by_name(
                account.id, mail_sync.parent_of(mailbox)
            )
            self._db.set_folder_parent(
                folder.id, parent.id if parent else None, mailbox.delimiter
            )
            self._db.set_folder_identity(
                folder.id,
                mailbox.role,
                mailbox.label,
                mail_sync.icon_for_mailbox(mailbox),
            )

    # Notification ids carry the account: every account syncs on the same tick,
    # and a repeated id replaces the notification already on screen.
    def _notify_arrivals(
        self,
        account_id: int,
        messages: list[mail_sync.MessageHeader],
        folder_id: int,
        arrived_elsewhere: dict[str, int],
    ) -> None:
        # Only nag about new mail when the user isn't already looking.
        if self.is_active():
            return
        if messages:
            self._notify_new_mail(account_id, messages, folder_id)
        if arrived_elsewhere:
            self._notify_unread_elsewhere(account_id, arrived_elsewhere)

    def _apply_unread_counts(
        self, account: Account, counts: dict[str, int]
    ) -> dict[str, int]:
        """Store the server's unread counts; return how many arrived per folder.

        A folder we have no earlier count for is only recorded -- on the first
        sync every count would otherwise read as new mail.
        """
        arrived: dict[str, int] = {}
        for name, count in counts.items():
            folder = self._db.get_folder_by_name(account.id, name)
            if folder is None:
                continue
            previous = self._remote_unread_counts.get(folder.id)
            if previous is not None and count > previous:
                arrived[mail_sync.folder_label(folder)] = count - previous
            self._remote_unread_counts[folder.id] = count
        return arrived

    def _notify_unread_elsewhere(
        self, account_id: int, arrived: dict[str, int]
    ) -> None:
        """New mail in a folder we didn't fetch, so there are no headers to
        name -- only the count and where it landed."""
        if not self._settings.get_boolean("notifications"):
            return
        app = self.get_application()
        if app is None:
            return

        total = sum(arrived.values())
        notification = Gio.Notification.new(
            ngettext("{n} new message", "{n} new messages", total).format(n=total)
        )
        notification.set_body(", ".join(arrived))
        notification.set_default_action("app.focus-mail")
        app.send_notification(f"new-mail-elsewhere-{account_id}", notification)

    def _notify_new_mail(
        self, account_id: int, messages: list[mail_sync.MessageHeader], folder_id: int
    ) -> None:
        if not self._settings.get_boolean("notifications"):
            return
        app = self.get_application()
        if app is None:
            return

        if len(messages) > 1:
            senders = ", ".join(dict.fromkeys(message.sender for message in messages))
            notification = Gio.Notification.new(
                _("{n} new messages").format(n=len(messages))
            )
            notification.set_body(senders)
            notification.set_default_action("app.focus-mail")
            app.send_notification(f"new-mail-{account_id}", notification)
            return

        message = messages[0]
        notification = Gio.Notification.new(message.sender)
        notification.set_body(message.subject)
        # Clicking it opens that thread, which is what marks it read.
        notification.set_default_action_and_target(
            "app.open-mail", GLib.Variant("(is)", (folder_id, message.uid))
        )

        # Held back until the sender's picture is in, since a notification
        # can't be updated in place without popping up again.
        def send_with_face(texture: Gdk.Texture | None) -> None:
            # The portal drops the whole notification, silently, over an icon
            # that isn't square or is past its size limit -- favicons can be.
            if (
                texture is not None
                and texture.get_width() == texture.get_height() <= MAX_NOTIFY_ICON_PX
            ):
                png = texture.save_to_png_bytes()
            else:
                png = GLib.Bytes.new(avatars.placeholder(message.sender))
            notification.set_icon(Gio.BytesIcon.new(png))
            app.send_notification(f"new-mail-{account_id}", notification)

        self._avatars.load(message.sender_address, send_with_face)

    def _on_sync_error(
        self, account: Account, is_auth_failure: bool, message: str
    ) -> bool:
        self._set_syncing(account.id, False)
        # Another account's failure can leave the open folder on the spinner,
        # because _start_sync flips the stack for whichever account syncs.
        self._show_list_or_placeholder()
        if self._is_stale(account):
            return False
        self._sync_failures[account.id] = (message, is_auth_failure)
        self._show_sync_failures()
        return False

    def _show_sync_failures(self) -> None:
        failures = [
            (self._accounts[account_id], failure)
            for account_id, failure in self._sync_failures.items()
            if account_id in self._accounts
        ]
        if not failures:
            self.connection_banner.set_revealed(False)
            return
        account, (message, is_auth_failure) = failures[-1]
        self._show_connection_banner(
            _("{account}: {reason}").format(account=account.email, reason=message),
            self._retry_button_label(is_auth_failure),
        )

    @staticmethod
    def _retry_button_label(is_auth_failure: bool) -> str:
        # Auth failures aren't worth a Retry button (same password); everything
        # else is a transient connection problem the user can retry.
        return "" if is_auth_failure else _("Retry")

    def _show_connection_banner(self, title: str, button_label: str = "") -> None:
        self.connection_banner.set_title(errors.linkify(title))
        self.connection_banner.set_button_label(button_label)
        self.connection_banner.set_revealed(True)

    def _show_offline_banner(self) -> None:
        self._show_connection_banner(
            _("You're offline. Postcard will reconnect when your connection returns.")
        )

    def _on_banner_retry(self, _banner: Adw.Banner) -> None:
        self.connection_banner.set_revealed(False)
        if self._accounts:
            self._sync_all()

    # network-changed fires on any change; act only on real online/offline flips.
    def _on_network_changed(
        self, _monitor: Gio.NetworkMonitor, is_available: bool
    ) -> None:
        if is_available == self._is_online:
            return
        self._is_online = is_available
        if not is_available:
            # The pooled connections are on sockets that are already gone, but
            # nothing says so until a command times out on one.
            mail_sync.close_sessions()
            self._show_offline_banner()
            return
        self.connection_banner.set_revealed(False)
        self._watch_inboxes()
        if self._accounts:
            self._sync_all()

    def _notify_background(self) -> None:
        # Once per install, not once per close: the notice explains why the app
        # is still around the first time it happens, and is noise after that.
        if self._settings.get_boolean("background-notice-shown"):
            return

        self._settings.set_boolean("background-notice-shown", True)

        app = self.get_application()
        if app is None:
            return

        notification = Gio.Notification.new(_("Postcard is running in the background"))
        notification.set_body(_("It will keep checking for new mail. Quit to stop."))
        notification.set_default_action("app.focus-mail")
        app.send_notification("running-background", notification)

    def _set_syncing(self, account_id: int, is_syncing: bool) -> None:
        if is_syncing:
            self._syncing_account_ids.add(account_id)
        else:
            self._syncing_account_ids.discard(account_id)

        account_row = self._account_rows.get(account_id)
        if account_row is not None:
            account_row.set_syncing(is_syncing)

        self.refresh_button.set_sensitive(not self._syncing_account_ids)

    # Each account row spins on its own, but the conversation list only waits
    # on the accounts behind the folders it is showing.
    def _is_view_syncing(self) -> bool:
        return any(
            folder.account_id in self._syncing_account_ids
            for folder in self._view_folders()
        )
