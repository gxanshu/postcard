import locale
from collections.abc import Callable
from gettext import gettext as _

from gi.repository import Adw, GObject, Gtk

from . import mail_sync
from .core.models.account import Account
from .core.models.folder import Folder
from .core.store.database import Database


# Every folder of every account, with the switch that puts it in the sidebar.
# Hiding is a local choice: the folder is still listed and synced, so its mail
# is there the moment it is shown again.
@Gtk.Template(resource_path="/in/gxanshu/postcard/ui/folders-dialog.ui")
class PostcardFoldersDialog(Adw.Dialog):
    __gtype_name__ = "PostcardFoldersDialog"
    __gsignals__ = {
        "folders-changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
    }

    page: Adw.PreferencesPage = Gtk.Template.Child()

    def __init__(self, db: Database, account_label: Callable[[Account], str]) -> None:
        super().__init__()
        self._db = db
        # The window's own rule for an account's name, so the dialog's groups
        # match the sidebar headings.
        self._account_label = account_label
        # One index per account, so ancestor rows can be found while a switch
        # changes a folder's own state.
        self._indexes: list[dict[int, Folder]] = []
        self._rows: dict[int, Adw.SwitchRow] = {}
        self._build()

    def _build(self) -> None:
        for account in self._db.accounts():
            by_id = {
                folder.id: folder for folder in self._db.folders_for_account(account.id)
            }
            if not by_id:
                continue
            self._indexes.append(by_id)

            group = Adw.PreferencesGroup(title=self._account_label(account))
            group.set_description(
                _(
                    "Hidden folders stay synced. Hiding a folder also hides "
                    "the folders inside it."
                )
            )
            for folder in sorted(
                by_id.values(), key=lambda folder: self._order_key(folder, by_id)
            ):
                group.add(self._build_row(folder, by_id))
            self.page.add(group)

    # The sidebar's order, flattened: role folders first, then a branch by its
    # root's path, with the root itself ahead of its children so the subtree
    # stays together as a list. strxfrm so accents order as the sidebar does.
    def _order_key(
        self, folder: Folder, by_id: dict[int, Folder]
    ) -> tuple[int, str, int, str]:
        root = mail_sync.folder_root(folder, by_id)
        return (
            mail_sync.sidebar_key(root)[0],
            locale.strxfrm(mail_sync.folder_path(root, by_id).casefold()),
            mail_sync.folder_depth(folder, by_id),
            locale.strxfrm(mail_sync.folder_path(folder, by_id).casefold()),
        )

    def _build_row(self, folder: Folder, by_id: dict[int, Folder]) -> Adw.SwitchRow:
        label = mail_sync.folder_label(folder)
        path = mail_sync.folder_path(folder, by_id)
        row = Adw.SwitchRow(title=label, subtitle=path if path != label else "")
        can_hide = mail_sync.can_hide_folder(folder)
        if can_hide:
            row.set_sensitive(self._is_shown_by_parent(folder, by_id))
        else:
            row.set_subtitle(_("Cannot be hidden"))
            row.set_sensitive(False)
        # Set before connecting: a switch built in its final position must not
        # read as a click. A folder that can't be hidden shows where the
        # sidebar actually puts it -- its own flag is ignored, its parent's is
        # not.
        row.set_active(
            not folder.is_hidden
            if can_hide
            else self._is_shown_by_parent(folder, by_id)
        )
        row.connect("notify::active", self._on_row_active, folder)

        icon = Gtk.Image.new_from_icon_name(folder.icon_name)
        row.add_prefix(icon)

        self._rows[folder.id] = row
        return row

    # A folder nested in a hidden one can't be shown on its own: the sidebar
    # has nowhere to put it without its parent.
    def _is_shown_by_parent(self, folder: Folder, by_id: dict[int, Folder]) -> bool:
        parent = by_id.get(folder.parent_id) if folder.parent_id is not None else None
        return parent is None or not mail_sync.is_hidden_with_parents(parent, by_id)

    def _on_row_active(
        self, row: Adw.SwitchRow, _param: object, folder: Folder
    ) -> None:
        is_hidden = not row.get_active()
        # A switch put back to where it already was isn't a choice; only a
        # real flip is written and announced.
        if is_hidden == folder.is_hidden:
            return
        folder.is_hidden = is_hidden
        self._db.set_folder_hidden(folder.id, is_hidden)
        self._refresh_sensitivity()
        self.emit("folders-changed")

    def _refresh_sensitivity(self) -> None:
        for by_id in self._indexes:
            for folder in by_id.values():
                row = self._rows.get(folder.id)
                if row is not None and mail_sync.can_hide_folder(folder):
                    row.set_sensitive(self._is_shown_by_parent(folder, by_id))
