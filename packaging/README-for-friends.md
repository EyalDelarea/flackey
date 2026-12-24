# Installing Flackey on a Mac

You paste a link, it finds the track properly, tags it, and files it where Rekordbox will see it.
The installer is not signed with an Apple Developer ID, so macOS will refuse to open it until you
tell it otherwise — the steps below are the whole of that. The same steps,
with the download button, are at [eyaldelarea.github.io/flackey](https://eyaldelarea.github.io/flackey/).
On Windows, read [README-windows.md](README-windows.md) instead.

## Before you start

**A Mac on macOS 12 or newer**, Apple Silicon or Intel. To tell which you have: Apple menu › About This Mac.
It lists a **Chip** (Apple M1 or later: Apple Silicon) or a **Processor** (Intel).

**Nothing else.** The audio tools Flackey uses (ffmpeg and chromaprint) are inside the app; their licences are in the bundle under `Contents/Frameworks/bin/licenses`.

## Installing it

1. Download `Flackey.pkg` (Apple Silicon) or `Flackey-Intel.pkg` (Intel) from the
   [releases page](https://github.com/EyalDelarea/flackey/releases) and open it.
2. Follow the macOS Installer steps. It puts `Flackey.app` in `/Applications`.
3. Open Flackey from Applications and connect Telegram, Soulseek, or both.

The installer is not signed or notarized with an Apple Developer account, so macOS blocks it the first
time you open it. What to do depends on your version of macOS:

- **macOS 15 or later.** The warning has two buttons. Click **Done**, not **Move to Trash**: that one is
  the blue default button, and it deletes the installer. Then open **System Settings › Privacy & Security**,
  scroll down and click **Open Anyway**. Confirm with Touch ID or your password, then click **Open Anyway**
  once more when the warning comes back. The button is there for about an hour; if it is gone, open the
  installer again, click **Done**, and go straight back.
- **macOS 12, 13 or 14.** In your Downloads folder, control-click the installer and choose **Open**, then
  click **Open** again.

Do this only for an installer you downloaded from the releases page above. To check you have the real file,
compare its checksum with the file next to it on the release: `Flackey.pkg.sha256`, or
`Flackey-Intel.pkg.sha256` on an Intel Mac.

```
shasum -a 256 Flackey.pkg        # Apple Silicon
shasum -a 256 Flackey-Intel.pkg  # Intel
```

## First run

The app opens on a setup screen, because it starts with nothing configured.

**Telegram.** One of the two ways Flackey finds audio is a Telegram bot. A build from Flackey's own
releases already carries the keys Telegram needs to know which app is talking. A build someone made
from a checkout without them asks for an API id and hash on the Telegram step, and that screen says
where to get them. You sign in with your own Telegram account by scanning a QR code, and that is all.
You can skip it and use Soulseek only.

**Soulseek.** The other source. The setup screen walks through it and downloads what it needs.

You can skip either one. With neither, the app runs but has nowhere to fetch from.

## Where things go

| | |
|---|---|
| Your music | `~/Music/DJ Library` — one folder per artist by default (Settings › Library › More library options › Folder layout), playlists in `Playlists/` |
| Settings and database | `~/Library/Application Support/Flackey` |
| The log | `~/Library/Application Support/Flackey/flackey.log` |

If something goes wrong, use **Report a bug** (in the sidebar, or Settings › Advanced). When you press
**Send**, your description and a zip of the log and system details, with personal information redacted, go
straight to the developer. If the server can't be reached, the app offers an email with the zip instead.
If the app will not start at all, send that log file instead — it is where any crash on
startup ends up, since the app has no console to print to.

## Updating

Flackey checks for new versions (you can turn the check off in Settings › Advanced). When one is out,
**Update** downloads it, checks its signature, and swaps it in; Flackey closes and reopens on the new
version.

## Sharing on Soulseek

Soulseek is give and take: your DJ Library is shared read-only, and many users refuse to send to
anyone who shares nothing. For people to reach you, one port has to be open on your router. Flackey
asks the router to open it every time it starts and then checks from outside whether that worked.
Settings › Advanced › Sharing shows the answer (the row is there once Soulseek is connected). If it says the port is closed, forward TCP 50300 to this Mac on
your router (the panel shows the addresses), or, if you are on a VPN, in the VPN's settings.
Downloading works either way; sharing back is what needs the port.

## Known rough edges

- Not signed with an Apple Developer ID or notarized, so macOS blocks the installer until you allow it, as above.
- Closing the window quits the app.
