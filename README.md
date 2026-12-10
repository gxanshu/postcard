> When I started working on this project, there wasn't really a native email client for GNOME. Today, however, the landscape has changed, and there are plenty of better alternatives available. I feel there's no longer much of a reason for me to continue maintaining this app.
> 
> Although the project was vibe-coded, every decision behind it was thoughtfully crafted. The code is right here, ready for anyone who wants to fork it, continue its development, or simply explore GNOME app development.

<div align="center">
<img src="data/icons/hicolor/128x128/apps/in.gxanshu.postcard.png" width="96" alt="Postcard icon">

# Postcard

**An email client for GNOME, written in Python with GTK 4 and libadwaita.**

[![Version](https://img.shields.io/badge/version-1.15.0-3584e4?style=flat-square)](#installing)
[![Tests](https://img.shields.io/github/actions/workflow/status/gxanshu/postcard/tests.yml?style=flat-square&label=tests)](https://github.com/gxanshu/postcard/actions/workflows/tests.yml)
[![License](https://img.shields.io/badge/license-GPL--3.0--or--later-3584e4?style=flat-square)](COPYING)
[![Flatpak](https://img.shields.io/badge/install-Flatpak-4a86cf?style=flat-square&logo=flatpak&logoColor=white)](#installation)

[**Install**](#installation) · [**Providers**](#supported-providers) · [**Features**](#features) · [**Build**](#building-from-source)
</div>

Postcard has the classic three panel layout. folders on the left, conversations in the middle and the reading panel. Nothing fancy, just how an email client should look. It ships as a Flatpak and the whole codebase is small enough to read in an evening.

**There are no accounts, no telemetry, and no cloud**. Your mail is stored in a SQLite file on your machine and your passwords go into the system keyring. Postcard only talks to your mail server, nothing else.

<div align="center">
<img src="data/screenshots/main-window.png" alt="Postcard showing the three-pane layout with folders, conversations, and reader">
</div>

<table>
<tr>
<td width="50%"><img src="data/screenshots/preferences.png" alt="Preferences showing notification, remote image, avatar, background and signature settings"></td>
<td width="50%"><img src="data/screenshots/about.png" alt="The About dialog showing Postcard version 1.6.0"></td>
</tr>
<tr>
<td align="center"><sub><b>Preferences</b></sub></td>
<td align="center"><sub><b>About</b></sub></td>
</tr>
</table>

<table>
<tr>
<td width="50%"><img src="data/screenshots/online-accounts.png" alt="The Online Accounts dialog listing a Google account from GNOME Settings, ready to add"></td>
<td width="50%"><img src="data/screenshots/mailing-list-unsubscribe.png" alt="The reader showing a mailing list banner with an Unsubscribe button and the confirmation dialog naming the host the request goes to"></td>
</tr>
<tr>
<td align="center"><sub><b>Gnome Online Accounts Sync</b></sub></td>
<td align="center"><sub><b>One click unsubscribe from a mailing list</b></sub></td>
</tr>
</table>

<div align="center">
<img src="data/screenshots/mail-compose.png" width="340" alt="The composer at a narrow window size, with To/Cc/Bcc fields and a rich-text toolbar">

<sub><b>Composer</b></sub>
</div>

> **Postcard is in heavy development.** You will probably hit bugs. Please
> [report them](https://github.com/gxanshu/postcard/issues), it helps me a lot.

## Features

### 📬 Mail

- **Google in one click.** If you already added your Google account in GNOME Settings under Online Accounts, just pick it in Postcard. It uses OAuth, so Postcard never sees your password.
- **Any IMAP/SMTP account**, as many as you want. Passwords are stored in the system keyring. You can choose TLS or STARTTLS for each server, so Proton Mail Bridge also works.
- **A separate username** when the server's login is not your email address, or the mailbox is reached through a preferred alias.
- **Server settings are filled in automatically** from your email address for Gmail, Yahoo, iCloud, Outlook, Fastmail, Zoho, AOL and Yandex. If you type something by hand, Postcard does not touch it.
- **One unified inbox.** An *All Inboxes* row at the top of the sidebar shows mail from every account in a single list, and archive, trash, star and reply all still act on the right account.
- **Threaded conversations** and nested folders shown as a tree.
- **Full-text search** across all your mail.
- **Works offline** from the local cache, and keeps syncing after you close the window (optional)

### ✍️ Composing

- **Rich text**: bold, italic, underline, strikethrough, bulleted and numbered lists, links. Mail is sent as HTML with a plain-text version included.
- **Reply, reply-all and forward**, with Cc/Bcc, a signature, and a Drafts/Outbox that does not lose your message.
- **Recipient autocomplete** from the addresses already in your mail.
- **Theme-aware editor** that follows light and dark mode without resetting your draft, selection or undo history.

### 🖥️ Desktop

- **HTML and plain-text mail.** Remote images are blocked until you allow them, and links open in your browser.
- **One click unsubscribe** from a mailing list. If the list supports it (RFC 8058), Postcard sends the request itself after telling you where it goes; otherwise it opens the list's page in your browser or a pre-filled email.
- **Archive, trash, move, undo**, on one conversation or a whole selection.
- **Attachments** open in their default app with one click.
- **Relative dates** ("2h ago", "Yesterday"), with the exact time shown on hover.
- **Desktop notifications** when new mail arrives.
- **Tray icon with an unread badge**, on desktops that show one (KDE, Xfce, and friends). GNOME ships no tray, so there it stays a Background App.
- **Sender avatars** from Gravatar, or the icon from the sender's website if there is no Gravatar. You can turn this off.
- **Default mail client**: `mailto:` links open the composer with the fields already filled.
- **Name accounts your way**: show each account's display name in the sidebar instead of its address.

More are coming.

## Supported providers

Postcard speaks plain IMAP and SMTP, so anything that supports those should work, plus Microsoft Graph for Microsoft accounts. "Works" means the protocol is supported. "Tested" means I actually ran it against a real account.

| Provider | Works | Tested | Notes |
|---|:---:|:---:|---|
| **Gmail** | ✅ | ✅ | The easiest way: add your Google account in GNOME Settings → Online Accounts, then pick it in Postcard. Adding it by hand also works, but you need 2-Step Verification and an [app password](https://myaccount.google.com/apppasswords) |
| **Yahoo Mail** | ✅ | ✅ | Needs an app password from Account Security |
| **Proton Mail** | ✅ | ✅ | Through [Proton Mail Bridge](https://proton.me/mail/bridge) (paid plans). Use the Bridge's local host, port and password with STARTTLS |
| **Any IMAP/SMTP server** | ✅ | ❌ | Fastmail, Zoho, Mailbox.org, Migadu (✅), self-hosted Dovecot/Postfix. Enter host, port and TLS mode by hand |
| **Microsoft 365 / Outlook.com** | ✅ | ✅ | Add the account in GNOME Settings → Online Accounts ("Microsoft 365", which also takes personal Outlook.com and Hotmail accounts), then pick it in Postcard. Mail goes over the Microsoft Graph API, since Microsoft no longer allows password sign-in and GNOME's token has no IMAP access. Some organizations have to allow GNOME Online Accounts first |

TIP: most providers with 2FA will reject your normal account password over IMAP. You need to generate an
app specific password instead. For Google, you can use Gnome Online Accounts but for password based login
you need app password.

Only OAuth accounts are imported from Online Accounts: Google (over IMAP) and Microsoft 365 (over Microsoft Graph). A GOA "Email Server" account is plain IMAP/SMTP which is already handled by Postcard. A GOA "Exchange" account signs in to Exchange Web Services, which Postcard does not speak.

# Installation

You need `flatpak`. Most GNOME distros already have it, otherwise see [flatpak.org/setup](https://flatpak.org/setup/).

then run

```bash
flatpak install --from https://github.com/gxanshu/postcard/releases/latest/download/postcard.flatpakref
flatpak run in.gxanshu.postcard
```

If you prefer GUI for installation then download [`postcard.flatpakref`](https://github.com/gxanshu/postcard/releases/latest/download/postcard.flatpakref) and open it with your software centre.

After that Postcard shows up in your app launcher like any other app, and `flatpak update` keeps it current.

## Starting hidden at login

Turn on **Keep running in the background** and **Start at Login** in Preferences.
Postcard asks the desktop portal to create the autostart entry, so there is no
file to write by hand.

Postcard starts with no window, gets new mail the moment it lands, and notifies you when something arrives. Click the notification to open it.

## Building from source

Postcard builds and runs entirely as a Flatpak, the same way it ships. There is no host-level `python app.py`. Everything goes through [`just`](https://github.com/casey/just)

```bash
just init # one-time: add Flathub, install the GNOME runtime + SDK
just build # build from the working tree, install for --user
just run # build, then launch (the normal dev loop)
```

You only need `flatpak` and `flatpak-builder` on the host. Python, GTK and everything else come from the GNOME SDK.

For the curious: the UI is GTK 4 and libadwaita with Blueprint (`.blp`) files, HTML mail is rendered with WebKitGTK, search uses SQLite FTS5, networking is done with the Python standard library (`imaplib` and `smtplib`), and credentials go through libsecret.

## AI Notice

I write Postcard with the help of AI tools. The AI does the typing, but the architecture, the review and the responsibility are mine. I read every line before it ships.

The beauty of Linux is that everyone is free. A big part of the Flathub and GNOME community is wary of AI, and I respect that. Flathub declined to list Postcard for this reason, so it ships from its own repository instead. I simply see it differently, AI is a tool like fire. Used well, it is a wonderful thing.

I am not interested in spending hours typing out code that is already fully formed in my head, so I let the AI type it. But I would never recommend running it on autopilot. You have to stay in control of what it produces.

If this still feels as "AI slop" to you, that is fair, and you are welcome to use whatever client suits you. But if you do install Postcard, I hope you will trust it. It is built with the same care as anything written by hand.

## Contributing

Contributions are welcome, bug reports especially, because Postcard is young and every real inbox is different. Code should pass `just check` and `just test`. AI-assisted work is fine, as long as you understand every line you submit.

New here? [CONTRIBUTING.md](CONTRIBUTING.md) explains the dev environment. Either open the folder in [GNOME Builder](https://flathub.org/en/apps/org.gnome.Builder) and let it install the SDK it suggests, or run `just init` and `just run`.

If Postcard is useful to you, a ⭐ helps other people find it.

## License

[GPL-3.0-or-later](COPYING).
