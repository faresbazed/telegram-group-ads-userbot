# Telegram group ads userbot

Schedule recurring text ads from your own Telegram account to groups you select. The userbot only posts to groups the account has joined; it does not join groups or send private messages.

**Only post where group administrators allow automated ads.** Follow the group rules and [Telegram's Terms of Service](https://telegram.org/tos). Repeated or unwanted messages can get your account restricted. Telegram may impose additional limits at any time.

## Install on a VPS

Use Ubuntu 22.04+, Debian 12+, or another version with Python 3.10 or newer. Connect with a non-root SSH user that has `sudo` access:

```sh
ssh ubuntu@YOUR_VPS_IP
sudo apt-get update
sudo apt-get install -y git
git clone https://github.com/faresbazed/telegram-group-ads-userbot.git
cd telegram-group-ads-userbot
./install.sh
```

The installer asks for everything up front: your API ID and hash ([my.telegram.org](https://my.telegram.org) → **API development tools**), your phone number with country code, and optionally a token from [@BotFather](https://t.me/BotFather) (`/newbot`). If you supply a token, leave the owner ID blank to use the Telegram account you sign in with, or enter a comma-separated list of numeric Telegram user IDs to explicitly grant others full campaign control. You can also enter a first campaign; it starts disabled.

Answer **yes** to install `adbot.service` and start it at boot. The installer installs missing Python and venv packages, creates `.venv`, and then asks for the Telegram login code and your 2FA password if required. It saves the new settings to a private `~/.config/adbot/.env` only after login and any initial campaign setup succeed. The phone number, login code, and 2FA password are not saved in `.env`. If you configured a bot token, open your bot in Telegram and send `/start` in a private chat. Only reasonably trusted people should be listed as owners.

When system packages are missing or you choose to install the service, the interactive installer runs `sudo -v` before Telegram login, so you can enter your sudo password up front. If that authorization expires during setup, sudo may prompt again.

**Check status and logs** (when the system service was installed):

```sh
systemctl status adbot --no-pager
sudo journalctl -u adbot -f
```

**Update** from your existing checkout to keep the same settings, Telegram session, and campaign data:

```sh
cd ~/telegram-group-ads-userbot
git pull --ff-only
.venv/bin/python -m pip install -r requirements.txt
sudo systemctl restart adbot
systemctl status adbot --no-pager
```

**Uninstall** the service:

```sh
sudo systemctl disable --now adbot
sudo rm /etc/systemd/system/adbot.service
sudo systemctl daemon-reload
```

You can then remove the checkout and its virtual environment. Keep `~/.config/adbot` if you want to retain your credentials, Telegram session, and campaigns. If you no longer need the session, revoke it from **Settings → Devices** in Telegram before deleting the data directory.

### Unattended setup

Inject `TELEGRAM_API_ID` and `TELEGRAM_API_HASH` from your deployment environment rather than entering secrets into shell history. Optionally inject `BOT_TOKEN` and `OWNER_ID`. With an existing authorized session in the data directory, run:

```sh
./install.sh --non-interactive --systemd
```

Only the privileged commands actually used need passwordless or already-authorized `sudo`; command-specific sudo rules are supported. First-time Telegram sign-in still requires the interactive code and, if enabled, a 2FA password. To only prepare the installation, run `./install.sh --non-interactive --skip-login --no-systemd`; provide `OWNER_ID` yourself if setting a bot token in this mode. Use `--data-dir DIR` to choose another data directory. The installer will not replace an existing `.env` without confirmation or `--replace-env`; use the update commands above for routine updates. To supply an optional first campaign non-interactively, set `ADBOT_CAMPAIGN_NAME`, `ADBOT_CAMPAIGN_MESSAGE`, `ADBOT_CAMPAIGN_INTERVAL`, and space-separated `ADBOT_CAMPAIGN_GROUPS`.

## Manual setup

Requires Python 3.10+. From the repository root:

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
mkdir -p -m 700 "$HOME/.config/adbot"
cp .env.example "$HOME/.config/adbot/.env"
chmod 600 "$HOME/.config/adbot/.env"
```

Get your own API ID and hash from [my.telegram.org](https://my.telegram.org), then set them in `$HOME/.config/adbot/.env`. Environment variables take precedence over this file. Log in interactively with your phone number, Telegram login code and 2FA password if prompted:

```sh
python -m adbot login
python -m adbot list-groups
```

The data directory holds your credentials, Telegram session, campaigns and schedule state. A session file grants access to your account; keep it private and never commit or share it. For a second account or an isolated test, put `--data-dir PATH` before the subcommand and use a separate directory.

## Manage campaigns in Telegram

1. In Telegram, open [@BotFather](https://t.me/BotFather), send `/newbot`, and copy the token into `BOT_TOKEN` in your data directory's `.env`. Keep the token private.
2. After `python -m adbot login`, run `python -m adbot whoami` to get your numeric Telegram user ID. Set `OWNER_ID` to that ID. If you intentionally want to give additional Telegram users full control of your campaigns, add their numeric user IDs separated by commas.
3. Run `python -m adbot run`, open your bot's **private** chat and send `/start`. The bot ignores group chats and users outside the allowlist. Leave `BOT_TOKEN` unset if you only want the CLI scheduler.

Use the persistent keyboard below the message box to open campaigns, groups, sending, status, statistics, settings or help in Arabic or English. The main screen shows the sending state, active campaigns, scheduled group entries across those campaigns, and the last confirmed send. When the bot isn't waiting for input, any message opens the main menu. If the keyboard is hidden, tap Telegram's keyboard icon or send `/start` again. Button colors use Telegram's documented [keyboard styles](https://core.telegram.org/bots/api#keyboardbutton) and may depend on the client version.

Tap **New campaign** and follow the prompts for the name, ad text, interval, and groups. New campaigns created in Telegram are disabled until you enable them. Open **Campaigns** to edit or preview an ad, enable or disable it, delete it with confirmation, or **Duplicate campaign** to copy its ad, formatting, interval, and group selection under a new name. The copy starts disabled and has its own delivery history. Use **Back** or **Menu** to navigate. Commands remain available as shortcuts (see **Help**).

- **Campaign groups → Choose scheduled groups** lets you check or uncheck configured groups, **Select all**, **Clear selection**, and **Save selection**. Only the saved selection receives scheduled posts. Unchecked groups stay configured so you can reselect them later. Existing campaigns keep sending to all their configured groups until you save an explicit selection; after that, newly added groups must be selected separately.
- **Send now** opens a separate checklist. Select one or more configured groups, then tap **Send to selected groups** to send just this once. This does not change the scheduled selection and still respects sending pauses and Telegram wait limits. Only the attempted groups' normal intervals and histories are updated.

- **Search my groups** appears when creating a campaign or adding groups. Type part of a title or @username, then tap a matching joined group. Search ignores case, and you can search again or show all groups without losing selections in a new campaign.
- **Account status** (`/status`) shows Telegram-imposed pauses and summarizes each listed campaign's last confirmed send and delivery totals.
- **Pause all sending** stops scheduled and manual sending. **Resume all sending** still asks for confirmation. Neither action overrides Telegram restrictions or flood waits.
- **Statistics** shows all-time successes and failures for current campaigns and links to their latest send history.
- **Delivery & schedule** (`/next NAME`) shows the last confirmed send (both relative time and UTC), next scheduled send in UTC, successful and failed attempt counts, and the latest result and last error for each selected group. After three consecutive group send failures it flags the group for review; it doesn't remove the group or change the schedule.
- **Send history** (`/history NAME`) shows the latest 20 recorded send results for that campaign, newest first, with group IDs, UTC times and error codes. It doesn't contact the posting account and remains available during a sending pause.
- The **`/sendgroup NAME`** shortcut still opens a single-group picker, and **`/sendnow NAME`** sends immediately to the scheduled selection.

Delivery counts and history survive restarts and include both scheduled sends and **Send now**, but not group lookups or attempts skipped before contacting Telegram. Telegram wait responses count as failed sends but don't count toward the repeated group failure warning. Upgrading keeps existing schedules; older attempt timestamps aren't shown as confirmed sends because older versions didn't record their results.

The bot saves changes to the same campaign file as the CLI. The runner picks them up between scheduling passes. Only your personal Telegram account posts the ads; the control bot does not need to join your groups.

## Manage and run campaigns

```sh
python -m adbot add weekend --message 'Weekend sale: 15% off!' --group @example_group --group=-1001234567890 --interval 2h
python -m adbot list
python -m adbot run
```

Use a group ID from `list-groups`, a public username or a Telegram group link (public or invite). For negative numeric IDs use `--group=ID`. Intervals accept a positive integer followed by `s`, `m`, `h` or `d`; choose an interval that matches the group's rules. Campaigns send as soon as they are first due. To change campaigns without restarting the runner, use `add` for new campaigns or `disable NAME`, `enable NAME`, or `remove NAME` (use a separate terminal). Use `add ... --disabled` to configure a campaign before enabling it. Campaigns live in `campaigns.json`; if editing by hand, stop the runner and keep the existing structure.

To try an enabled campaign once in a group where you have permission, run `python -m adbot send-now NAME` while the scheduler is stopped. This bypasses the configured interval, but not an active Telegram-imposed wait. A manual send resets the interval for each attempted group.

Schedules survive restarts, with no burst of catch-up sends after downtime. Each attempted group is recorded before sending so a crash or uncertain response does not cause an immediate duplicate. Flood waits pause all sends; slow mode pauses the affected group. Write errors are logged and not retried until the next interval. Use only one runner per data directory and Telegram account.

If Telegram restricts sending from the account, the scheduler stops sending. Once Telegram has lifted the restriction, stop the runner and change only `"restricted": true` to `"restricted": false` in `schedule.json` before starting it again.

## Deploy

Run Docker as your current user so the host data directory remains readable only by you:

```sh
docker build -t telegram-group-ads-userbot .
docker run --rm -it --user "$(id -u):$(id -g)" -v "$HOME/.config/adbot:/data" telegram-group-ads-userbot login
docker run -d --name adbot --restart unless-stopped --user "$(id -u):$(id -g)" -v "$HOME/.config/adbot:/data" telegram-group-ads-userbot run
docker logs -f adbot
```

Alternatively, after completing interactive login, create a user-level systemd unit at `~/.config/systemd/user/adbot.service`. Replace the repository path to match your checkout:

```ini
[Unit]
Description=Telegram group ads scheduler

[Service]
WorkingDirectory=%h/telegram-group-ads-userbot
ExecStart=%h/telegram-group-ads-userbot/.venv/bin/python -m adbot run
Restart=on-failure
RestartSec=10
UMask=0077

[Install]
WantedBy=default.target
```

Enable it with `systemctl --user daemon-reload` and `systemctl --user enable --now adbot`. Read logs with `journalctl --user -u adbot -f`. Don't run Docker and systemd for the same account at the same time.

## Offline tests

```sh
python -m unittest discover -s tests -v
```

Tests use fake Telegram clients and do not send any live messages.
