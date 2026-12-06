import gettext
import locale
import logging
import os
import sys

from .application import PostcardApplication

# Our runtime's log, not GLib's: errors that reach the user as a toast or banner
# are also logged here, because a toast is gone the moment it fades and there is
# otherwise nothing to look at after the fact.
#
# NEVER log a worker thread's `args` tuple: the account password is a
# positional item in it. See CLAUDE.md.
_LOG_FORMAT = "%(asctime)s %(levelname)-8s %(name)s: %(message)s"


def _configure_gettext() -> None:
    """Point gettext at the catalogs the build installed.

    Nothing binds a domain otherwise: Python's gettext falls back to
    `<sys.prefix>/share/locale` and the `messages` domain, so every `_()` in the
    code would return English while the strings GTK translates from the .ui
    templates came out translated. In the Flatpak the catalogs live in
    /app/share/locale, which XDG_DATA_DIRS names first; a system install
    resolves through /usr/share/locale.
    """
    localedir = "/usr/share/locale"
    for data_dir in os.environ.get(
        "XDG_DATA_DIRS", "/usr/local/share:/usr/share"
    ).split(":"):
        candidate = os.path.join(data_dir, "locale")
        if data_dir and os.path.isdir(candidate):
            localedir = candidate
            break
    gettext.bindtextdomain("postcard", localedir)
    gettext.textdomain("postcard")
    # libc's binding is the one GLib and GTK read for `translatable="yes"`.
    locale.bindtextdomain("postcard", localedir)


def _configure_logging() -> None:
    """Log to stderr, which journald captures for the Flatpak.

    WARNING by default so a normal run stays quiet; POSTCARD_LOG=debug (or any
    level name) turns it up without a rebuild. G_MESSAGES_DEBUG only affects
    GLib's own logging, not this.
    """
    # getLevelNamesMapping, not getattr(logging, ...): the latter resolves any
    # attribute on the module, so POSTCARD_LOG=root would hand basicConfig a
    # Logger object and crash on startup.
    requested = os.environ.get("POSTCARD_LOG", "warning").upper()
    level = logging.getLevelNamesMapping().get(requested, logging.WARNING)
    logging.basicConfig(level=level, format=_LOG_FORMAT, stream=sys.stderr)


def main(version: str) -> int:
    _configure_gettext()
    _configure_logging()
    app = PostcardApplication(version)
    return app.run(sys.argv)
