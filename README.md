# Gmailer (Omarchy shell plugin)

`shafayet.gmailer` is a personal Omarchy shell plugin that shows unread Gmail across multiple accounts in a keyboard-driven panel. It uses a Python stdlib helper for OAuth and Gmail API access; QML does no network calls.

## What it does

- Unread inbox mail only: `in:inbox is:unread -category:promotions -category:social`
- Multiple Gmail accounts
- Polls every 10 seconds (open or closed), uses Gmail History API (`history.list`) and falls back to full resync when history expires
- Shows up to 100 unread emails per account in the list/state (newest first). Stored ID history (`knownIds` and `notifiedIds`) and unread message state are capped at 100 entries per account. If an account has more than 100 unread, its count shows as `100+` and the `All` total stays consistent.
- `A` / `o` mark-all-read actions still cover **all** matching unread mail across accounts (not just the 100 shown).
- With >100 unread, older messages that slide into the capped list after you read one are not treated as new notifications; only messages newer than the last successful poll watermark notify.
- Keyboard-driven panel (no bar widget/icon)
- Gmail-style reading pane with auto-preview: switching emails immediately shows the subject, sender avatar/name/address, recipient, date, action buttons, and the full message body rendered as safe rich text — bold/italic/underline, headings and larger fonts, lists, quotes, code, and clickable `http(s)` links — while preserving the original line breaks and capping blank lines at two empty lines; fetched asynchronously, with untrusted HTML and unsafe links stripped. Remote/inline images are blocked by default (no image requests until you opt in); press `i` or “Load images (i)” to load them for that message only, with safe local-cache rendering
- Preview does **not** mark mail read
- `o` opens the selected message in Gmail (correct account) and then marks **all matching unread mail in all accounts** as read
- `m` marks only the selected message as read
- `A` marks all matching unread mail in all accounts as read
- `r` cancels the in-flight poll/fetches and refetches all accounts from scratch (also resets the preview)
- One desktop notification per genuinely new email (default sound), with a Gmail icon and a click action. No backlog notifications on first run or when adding an account, and no repeats after restart.
- Notification click actions (never change read state):
  - **One code found**: copies it with `wl-copy` and leaves read state unchanged
  - **No code found**: opens the panel focused on that email without marking anything read
  - **Several codes found**: opens the panel on that email with the code picker showing
  - If fetching the email or copying fails, nothing is marked read and an error notification is shown
  - The notification tells you what a click will do ("Click to copy code", "Click to choose a code", or "Click to open in Gmailer") and never displays the code
- Optional voice notifications (off by default) announce **sender only** (never subject/body/codes)
- `y` copies a detected verification code (digits only) to clipboard via `wl-copy`, using the same detector as notifications
- `i` loads blocked body images for the currently selected message (same as the “Load images” button); loading resets when you select another email

## Files

Plugin folder (`~/.config/omarchy/plugins/shafayet.gmailer/`):

- `manifest.json` – plugin manifest (`panel` + `service`)
- `Service.qml` – background polling/process bridge/notifications
- `Panel.qml` – keyboard-driven window
- `GmailerModel.js` – small UI/text-neutralization helpers
- `gmailer.py` – stdlib-only OAuth/Gmail helper (JSONL over stdin/stdout, plus `notify-click`)
- `gmail-icon.svg` – Gmail icon used for notifications
- `i18n/en.json` – UI strings
- `tests/test_gmailer.py`, `tests/test_images.py`, `tests/test_markdown.js` – unit tests
- `.gitignore` – keeps `__pycache__/` and Python bytecode out of git

Runtime state (outside plugin folder, never committed):

- `~/.ssh/omarchy/gmailer/` (directory `0700`, sensitive)
  - `config.json` (`0600`, OAuth client config + account list)
  - `tokens/<email>.json` (`0600`, OAuth tokens)
- `~/.local/state/omarchy/gmailer/` (directory `0700`, non-sensitive local runtime state)
  - `state.json` (`0600`, history IDs / seen IDs / notification suppression state)
- `~/.config/omarchy/shell.json` (shared Omarchy config)
  - `plugins[]` entry with `"id": "shafayet.gmailer"` for UI settings (sound/voice, selected account, font sizes, `notifyOnStartupUnread`)

## Install / dev

This plugin is already in place if you are reading this from:

```bash
~/.config/omarchy/plugins/shafayet.gmailer
```

Validate:

```bash
omarchy plugin validate ~/.config/omarchy/plugins/shafayet.gmailer
```

Run tests:

```bash
python3 -m unittest discover -s ~/.config/omarchy/plugins/shafayet.gmailer/tests -p 'test_*.py'
```

## Hyprland binding (documented only)

Add this to `~/.config/hypr/bindings.lua` (**do not** let this plugin edit it automatically):

```lua
bindd = SUPER SHIFT, PERIOD, Gmailer, exec, omarchy-shell shell toggle shafayet.gmailer '{}'
```

Then reload/restart Hyprland config as you normally do.

## Google Cloud setup (required)

Each user creates their own Google OAuth Desktop app (no client secret/ID is shipped in this repo).

1. Go to [Google Cloud Console](https://console.cloud.google.com/).
2. Create a project (or select an existing one).
3. Enable the **Gmail API** for the project:
   - APIs & Services -> Library -> search for “Gmail API” -> Enable.
4. Configure OAuth consent screen:
   - APIs & Services -> OAuth consent screen.
   - User type: **External** (typical for personal Gmail accounts) unless you are using Workspace internal-only.
   - Fill required app info (app name, support email, developer contact).
   - Add scope: `https://www.googleapis.com/auth/gmail.modify`
   - Add your Gmail address as a test user while in Testing mode.
5. **Important: set publishing status to “In production”** (not Testing) for personal use.
   - Why: OAuth tokens for apps in **Testing** expire after 7 days, which breaks polling/auth repeatedly.
   - “In production” for a personal desktop OAuth app may show an unverified-app warning during consent; for your own app/account this is expected. You can proceed through the advanced/continue flow.
6. Create OAuth client credentials:
   - APIs & Services -> Credentials -> Create Credentials -> **OAuth client ID**
   - Application type: **Desktop app**
   - Download/copy the client ID and client secret.

## Configure auth in Gmailer

Save your Desktop OAuth client credentials locally (stored in `~/.ssh/omarchy/gmailer/config.json`, mode `0600`):

```bash
python3 ~/.config/omarchy/plugins/shafayet.gmailer/gmailer.py auth setup
```

Or non-interactively:

```bash
python3 ~/.config/omarchy/plugins/shafayet.gmailer/gmailer.py auth setup --client-id 'YOUR_CLIENT_ID' --client-secret 'YOUR_CLIENT_SECRET'
```

Add an account (opens browser for Google consent; uses loopback redirect on `127.0.0.1` with PKCE + state):

```bash
python3 ~/.config/omarchy/plugins/shafayet.gmailer/gmailer.py auth add
```

Add more accounts by running `auth add` again.

List configured accounts:

```bash
python3 ~/.config/omarchy/plugins/shafayet.gmailer/gmailer.py auth list
```

Remove an account:

```bash
python3 ~/.config/omarchy/plugins/shafayet.gmailer/gmailer.py auth remove you@gmail.com
```

## Usage (panel)

Toggle panel (bind this to `SUPER SHIFT .` as shown above):

```bash
omarchy-shell shell toggle shafayet.gmailer '{}'
```

Keys:

| Key | Action |
|---|---|
| `j` / `k` | next / previous email (auto-previews) |
| `Shift+J` / `Shift+K` | scroll the preview body down / up (links use `http://` or `https://` only) |
| `gg` / `G` | first / last |
| `Ctrl+H` / `Ctrl+L` | previous / next tab (cycles through "All" and all account tabs) |
| `o` | open selected email in Gmail (correct account), then mark **all** matching unread as read (all accounts) |
| `m` | mark selected email as read |
| `A` | mark all matching unread as read (all accounts); also available via the "Mark all read (A)" button at the top right |
| `y` | copy verification code (digits only) |
| `i` | load blocked body images for the selected message |
| `r` | cancel in-flight poll/fetches, refetch all accounts, and reload the preview |
| `Esc` | close |

Notes:
- Account tabs (`All` plus one per account) show full email addresses and wrap to additional rows if needed; clicking a tab shows that account separately.
- **Preview updates automatically on selection change; no `Enter` needed, and it never marks mail read.**
- “Mark all read” applies to the same unread query used by the panel (`in:inbox is:unread -category:promotions -category:social`), across all configured accounts, including unread mail beyond the currently visible list.
- If multiple code candidates are found, Gmailer asks you to choose.
- If no code is found, Gmailer shows a status message.

## Notifications / sound / voice

- Default: desktop notification (via `omarchy-notification-send`, Gmail icon) + sound for each newly detected unread email.
- Layout matches Gmail's notifications: the account email is the source, the headline is `sender - subject` (fetched from Gmail's `From` and `Subject` metadata headers), and the body shows the snippet plus the click hint.
- Clicking a notification runs `gmailer.py notify-click <account> <message-id> <action>` through the notification's `--exec` argv (no shell, no code or email content passed). For code actions it inspects the subject and the **full** message body (plain-text and HTML parts are converted to plain text; HTML is never rendered and remote content is never loaded) using the same code detector as the panel's `y` key; the `open` action simply focuses that email in the panel.
- `notify-click` never writes the helper's `state.json`; the background helper picks up any read changes on its next poll.
- No notifications for the initial backlog on first run or right after adding an account.
- No repeat notifications for already-seen messages after restart.
- Voice is **off by default** and announces sender only (never subject/body/codes).

Settings are stored in the shared Omarchy shell config `~/.config/omarchy/shell.json` as this plugin's `plugins[]` entry (id `shafayet.gmailer`), matching other Omarchy plugins. Edit the entry and save; changes are picked up live (the service watches `shell.json`). Example:

```json
{
  "plugins": [
    {
      "id": "shafayet.gmailer",
      "soundEnabled": true,
      "voiceEnabled": false,
      "selectedAccount": "you@gmail.com",
      "previewFontSize": 15,
      "uiFontSize": 15,
      "notifyOnStartupUnread": true
    }
  ]
}
```

- `soundEnabled` (default `true`) plays a “new email” sound on notifications.
- `voiceEnabled` (default `false`) announces sender only (never subject/body/codes).
- `selectedAccount` selects which account is shown/focused in the panel (falls back to the first account).
- `notifyOnStartupUnread` (default `true`) sends a notification for up to 5 newest unread messages when the helper starts/restarts, so existing unread mail isn't silent until the next email arrives. Set to `false` to only notify about mail arriving while the helper is running.
- `previewFontSize` sets the preview body font size in pixels (default `15`, clamped to `10`–`30`).
- `uiFontSize` overrides the size of all non-preview UI text (message list, tabs, subject/sender row, buttons, status, attachments, code picker) in pixels (default `15`, clamped to `10`–`30`). It scales the theme's font tokens (`caption`, `body-small`, `body`, `subtitle`, `title`) relative to the theme's base `body` size, so theme font settings still shape the hierarchy.

## Privacy / safety

- OAuth client credentials and tokens are stored only in `~/.ssh/omarchy/gmailer/` (not in the plugin folder/repo).
- Non-sensitive runtime sync/seen state is stored in `~/.local/state/omarchy/gmailer/` (`state.json`). UI preferences live in `~/.config/omarchy/shell.json`.
- The helper never logs tokens, message bodies, or verification codes.
- Email content is treated as untrusted:
  - QML renders labels with `textFormat: Text.PlainText`; the preview body is sanitized into a safe Qt rich-text subset (never raw email HTML) in Python and re-checked in JS, preserving bold and relative font sizes while allowing only `http(s)` links
  - no raw HTML from email is rendered; remote and `cid:` body images are blocked by default and loaded only on explicit `i` / “Load images” for the selected message, via SSRF-checked HTTPS and validated local cache files (never remote URLs in QML), capped in size, count and dimensions, with no cookies or referrer
  - notification text is neutralized (markup-shaped content stripped) before sending
  - detected codes are never shown in the notification (the snippet is omitted and code-like digits in the subject are redacted when a code was detected)
- No email data is passed through a shell command. External commands use argument arrays (`wl-copy`, `xdg-open`, `spd-say`, `canberra-gtk-play`, `omarchy-notification-send`, `python3 … notify-click`).

## Troubleshooting

- **No accounts configured**: run `auth setup` then `auth add`.
- **Auth errors / 403**: confirm Gmail API is enabled, OAuth consent scope includes `gmail.modify`, and the account is authorized. If the app is in Testing, tokens may expire after 7 days (set to In production).
- **Rate limits / network errors**: the helper backs off and retries; other accounts continue syncing. Status shows `Rate limited (429)` when Gmail throttles sync; preview errors show the API error too.
- **Slow full-message detail**: polling, preview bodies, code lookups, image loads and attachments all run off the helper's stdin command loop, so a poll that exceeds the 10s interval can never leave the panel stuck on "Loading message…" or ignore `r`. Starting a refetch cancels every in-flight fetch (short socket timeouts + a generation check discard stale results) and starts a fresh full sync immediately; preview requests are debounced, deduplicated and cancelled on refetch. If a request is lost (e.g. helper restart), the panel retries once and then shows an error instead of staying on "Loading message…". Each Gmail API call still takes ~0.5–0.8s, so a cold preview is not instantaneous; subsequent selections are served from the in-memory cache.
- **No notifications**: check your desktop notification settings / Do Not Disturb; also Gmailer suppresses backlog on first seed.
- **No sound**: `canberra-gtk-play` may be missing or the sound theme may not provide `message-new-email`.
- **Voice not speaking**: install/configure `spd-say` (speech-dispatcher) and enable `voiceEnabled` in settings.
