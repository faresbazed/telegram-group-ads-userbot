import asyncio
import hashlib
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from secrets import token_hex

from filelock import Timeout
from telethon import Button, errors, events, types, utils

from .config import (
    MAX_MESSAGE_LENGTH,
    Campaign,
    deserialize_entities,
    edit_campaigns,
    find_campaign,
    group_ref,
    load_campaigns,
    parse_interval,
    serialize_entities,
    shift_entities,
    validate_campaign_name,
)
from .scheduler import FAILURE_WARNING_THRESHOLD, Scheduler
from .telegram import FLOOD_WAITS
from .texts import HELP_AR, translate


PAGE_SIZE = 8
ACTIONS = {
    "campaign": "view", "edit": "text", "interval": "interval",
    "addgroup": "add_group", "removegroup": "remove_group",
    "enable": "enable", "disable": "disable", "sendnow": "send", "delete": "delete", "next": "next",
    "preview": "preview", "history": "history", "sendgroup": "send_group",
}
CAMPAIGN_MENUS = {"groups_menu": "group_options", "send_menu": "send_selected", "history_menu": "history"}
RECIPIENT_FLOWS = {"schedule_groups", "send_selected", "send_group"}
REPLY_MENU = (
    (("📋", "Campaigns", "list:0", "primary"),),
    (("➕", "New campaign", "new", "success"),),
    (("👥", "Campaign groups", "groups_menu:0", "primary"), ("🚀", "Send now", "send_menu:0", "primary")),
    (("🕒", "Account status", "status", "primary"), ("📊", "Statistics", "stats", "primary")),
    (("⏸", "Pause all sending", "pause", "danger"), ("▶", "Resume all sending", "resume", "success")),
    (("⚙", "Settings", "settings", "primary"), ("❓", "Help", "help", "primary")),
)


def button(label: str, data: str):
    return Button.inline(label, data.encode("ascii"))


def record_key(value: str) -> str:
    return hashlib.blake2s(value.encode(), digest_size=12).hexdigest()


def utc(timestamp: float) -> str:
    try:
        return datetime.fromtimestamp(timestamp, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    except (ValueError, OSError, OverflowError):
        return "outside the displayable date range"


def message_text(value: str) -> str:
    if not value.strip():
        raise ValueError("Campaign message must not be blank.")
    if len(value) > MAX_MESSAGE_LENGTH:
        raise ValueError(f"Campaign message exceeds Telegram's {MAX_MESSAGE_LENGTH}-character limit.")
    return value


def targets(value: str) -> list[str]:
    result = value.replace(",", " ").split()
    if not result:
        raise ValueError("Enter at least one group ID, @username, or Telegram link.")
    for target in result:
        group_ref(target)
    return result


@dataclass
class View:
    text: str
    buttons: list = field(default_factory=list)
    entities: list | None = None
    reply_menu: bool = False


@dataclass
class Flow:
    step: str
    name: str = ""
    text: str = ""
    interval: str = ""
    groups: list[str] = field(default_factory=list)
    confirmation: Campaign | None = None
    entities: list | None = None
    nonce: str = field(default_factory=lambda: token_hex(8))
    searching: bool = False
    keywords: tuple[str, ...] = ()
    group_page: int = 0
    recipient_labels: dict[str, str] = field(default_factory=dict)


class ControlBot:
    def __init__(self, path: Path, scheduler: Scheduler, dispatch_lock: asyncio.Lock, owners: frozenset[int],
                 lang: str = "en"):
        self.lang = lang
        self.path = path
        self.scheduler = scheduler
        self.dispatch_lock = dispatch_lock
        self.owners = owners
        self.flows: dict[int, Flow] = {}
        self.resume_nonce: str | None = None
        self.owner_locks = {owner: asyncio.Lock() for owner in owners}
        self.reply_actions = {self.reply_label(icon, label): action
                              for row in REPLY_MENU for icon, label, action, _ in row}

    def register(self, bot) -> None:
        bot.add_event_handler(self.on_message, events.NewMessage(incoming=True))
        bot.add_event_handler(self.on_callback, events.CallbackQuery())

    def allowed(self, event) -> bool:
        return event.is_private and event.sender_id in self.owners

    async def on_message(self, event) -> None:
        if not self.allowed(event):
            return
        owner = event.sender_id
        message = getattr(event, "message", None)
        async with self.owner_locks[owner]:
            await self.respond(event, self.message(owner, event.raw_text, getattr(message, "entities", None)))

    async def on_callback(self, event) -> None:
        if not self.allowed(event):
            return
        await event.answer()
        owner = event.sender_id
        async with self.owner_locks[owner]:
            await self.respond(event, self.callback(owner, event.data.decode("ascii", errors="replace")))

    async def respond(self, event, operation) -> None:
        try:
            view = await operation
        except ValueError as exc:
            view = View(str(exc))
        except Timeout:
            view = View("Campaign settings are busy. Try again.")
        except errors.UserBannedInChannelError:
            view = View("Telegram refused access to that group. Other groups are not affected.")
        except errors.PeerFloodError:
            view = View("Telegram restricted the personal account. Sending is paused; see Status.")
        except FLOOD_WAITS as exc:
            view = View(f"Telegram requires waiting {exc.seconds} seconds. Do not press again until then; the bot will not retry by itself.")
        except (errors.RPCError, OSError) as exc:
            view = View(f"Could not complete that action ({type(exc).__name__}). Try again or check the runner logs.")
        has_menu = any(getattr(item, "type", item).data == b"menu" for row in view.buttons for item in row)
        if not view.reply_menu and not has_menu:
            if view.buttons:
                view.buttons[-1].append(button("Menu", "menu"))
            else:
                view.buttons.append([button("Menu", "menu")])
        for row in view.buttons:
            for item in row:
                item.text = self.t(item.text)
        text = self.t(view.text)
        buttons = self.reply_keyboard() if view.reply_menu else view.buttons or None
        entities = deserialize_entities(view.entities)
        if not entities:
            await event.respond(text, buttons=buttons, parse_mode=None, link_preview=False)
            return
        try:
            await event.respond(text, buttons=buttons, formatting_entities=entities,
                                parse_mode=None, link_preview=False)
        except errors.RPCError:
            # The control bot cannot send another account's custom emoji. Keep bold, spoiler and links;
            # only fall back to plain text if Telegram still refuses.
            kept = [e for e in entities if type(e).__name__ != "MessageEntityCustomEmoji"]
            try:
                if not kept:
                    raise errors.RPCError(None, "no entities", 400)
                await event.respond(text, buttons=buttons, formatting_entities=kept,
                                    parse_mode=None, link_preview=False)
            except errors.RPCError:
                await event.respond(text, buttons=buttons, parse_mode=None, link_preview=False)

    def t(self, text: str) -> str:
        return translate(text, self.lang)

    def reply_label(self, icon: str, label: str) -> str:
        return f"{icon} {self.t(label)}"

    def reply_keyboard(self) -> types.ReplyKeyboardMarkup:
        rows = [
            types.KeyboardButtonRow([
                Button.text(self.reply_label(icon, label), style=style).button
                for icon, label, _, style in row
            ]) for row in REPLY_MENU
        ]
        return types.ReplyKeyboardMarkup(rows, resize=True, persistent=True)

    def menu(self) -> View:
        t = self.t
        campaigns = list(load_campaigns(self.path).values())
        active = [campaign for campaign in campaigns if campaign.enabled and not campaign.message_length_error()]
        state = self.scheduler.state
        now = self.scheduler.clock()
        last = max((row["last_sent"] for row in self.delivery_records(campaigns)
                    if row["last_sent"] is not None), default=None)
        status = "Sending is on."
        if state.restricted:
            status = "Sending paused: Telegram restricted the personal account."
        elif state.paused:
            status = "Sending paused. Nothing will be sent until you resume it."
        elif state.flood_until > now:
            status = f"Telegram flood wait: sending paused until {utc(state.flood_until)}."
        text = (f"{t('Telegram Group Ads')}\n\n{t(status)}\n"
                f"{t('Active campaigns')}: {len(active)} / {len(campaigns)}\n"
                f"{t('Scheduled group entries')}: {sum(len(item.recipients) for item in active)}\n"
                f"{t('Last sent')}: {self.when(last, now)}")
        return View(text, reply_menu=True)

    def delivery_records(self, campaigns: list[Campaign]):
        for campaign in campaigns:
            yield from self.scheduler.state.deliveries.get(campaign.delivery_key, {}).values()

    def statistics(self) -> View:
        t = self.t
        records = list(self.delivery_records(list(load_campaigns(self.path).values())))
        return View(f"{t('Statistics')}\n{t('All-time totals for current campaigns')}\n"
                    f"{t('Sent')}: {sum(row['sent'] for row in records)}\n"
                    f"{t('Failed')}: {sum(row['failed'] for row in records)}", [
                        [button("Send history", "history_menu:0"), button("Account status", "status")],
                    ])

    def settings(self) -> View:
        return View("Settings", [
            [self.pause_button(), button("Account status", "status")],
            [button("Help", "help")],
        ])

    def pause_button(self):
        if self.scheduler.state.paused:
            return button("Resume all sending", "resume")
        return button("Pause all sending", "pause")

    def help(self) -> View:
        if self.lang == "ar":
            return View(HELP_AR, [[button("Menu", "menu")]])
        return View(
            "Use the buttons in the menu to manage campaigns and choose groups. Commands are optional shortcuts.\n\n"
            "/start — menu\n/list — campaigns\n/new — create a campaign\n/status — account status\n"
            "/pause — stop all sending now\n/resume — resume all sending (asks to confirm)\n"
            "/campaign NAME — manage a campaign\n/preview NAME — show the ad without sending\n/edit NAME — change ad text\n/interval NAME — change interval\n"
            "/addgroup NAME — add groups\n/removegroup NAME — remove groups\n"
            "/enable NAME or /disable NAME\n/sendnow NAME — send now to the scheduled groups\n"
            "/sendgroup NAME — send now to one configured group\n"
            "/next NAME — group delivery status and schedule\n/history NAME — recent sends and errors\n"
            "/delete NAME, then /confirm — delete\n/cancel — discard the current step",
            [[button("Menu", "menu")]],
        )

    def page(self, caption: str, entries: list, start: int, prefix: str, back=None) -> View:
        start = min(max(start, 0), max(0, (len(entries) - 1) // PAGE_SIZE * PAGE_SIZE))
        rows = [[entry] for entry in entries[start:start + PAGE_SIZE]]
        nav = []
        if start:
            nav.append(button("Previous", f"{prefix}:{start - PAGE_SIZE}"))
        if start + PAGE_SIZE < len(entries):
            nav.append(button("Next", f"{prefix}:{start + PAGE_SIZE}"))
        if nav:
            rows.append(nav)
        if back:
            rows.append(back)
        return View(caption, rows)

    def listing(self, start: int = 0, mode: str = "list") -> View:
        campaigns = load_campaigns(self.path)
        action = CAMPAIGN_MENUS.get(mode, "view")
        entries = [
            button(f"{'Enabled' if item.enabled else 'Disabled'}: {name}", f"{action}:{record_key(name)}")
            for name, item in campaigns.items()
        ]
        title = "Campaigns" if mode == "list" else "Choose a campaign"
        return self.page(title if entries else "No campaigns configured.", entries, start, mode,
                         [button("New", "new"), button("Menu", "menu")])

    def details(self, campaign: Campaign) -> View:
        state = "Enabled" if campaign.enabled else "Disabled"
        key = record_key(campaign.name)
        rows = [
            [button("Edit ad", f"text:{key}"), button("Change interval", f"interval:{key}")],
            [button("Campaign groups", f"group_options:{key}")],
            [button("Disable", f"disable:{key}") if campaign.enabled else button("Enable", f"enable:{key}"),
             button("Delivery & schedule", f"next:{key}")],
            [button("Preview", f"preview:{key}"), button("Send now", f"send_selected:{key}")],
            [button("Duplicate campaign", f"duplicate:{key}")],
            [button("Send history", f"history:{key}"), button("Delete", f"delete:{key}")],
            [button("Back to campaigns", "list:0")],
        ]
        message = campaign.message[:600] + ("…" if len(campaign.message) > 600 else "")
        group_list = "\n".join(f"• \u2066{group}\u2069" for group in campaign.recipients)
        group_list = group_list[:650] + ("…" if len(group_list) > 650 else "")
        t = self.t
        head = (f"{campaign.name} — {t(state)}\n{t('Every')} \u2066{campaign.interval}\u2069\n"
                f"{t('Scheduled groups')}:\n{group_list}\n\n")
        shown = campaign.entities
        if shown and len(campaign.message) > 600:
            limit = len(message[:600].encode("utf-16-le")) // 2
            shown = [e for e in shown if e["offset"] + e["length"] <= limit]
        return View(head + message, rows, entities=shift_entities(shown, head))

    def start(self, owner: int) -> View:
        self.flows[owner] = Flow("name")
        return View("Enter a new campaign name, for example weekend_sale.", [[button("Cancel", "menu")]])

    def group_options(self, campaign: Campaign) -> View:
        key = record_key(campaign.name)
        return View(f"{self.t('Campaign groups')}: {campaign.name}\n"
                    f"{self.t('Scheduled groups')}: {len(campaign.recipients)} / {len(campaign.groups)}", [
            [button("Choose scheduled groups", f"schedule_groups:{key}")],
            [button("Add groups", f"add_group:{key}"), button("Remove groups", f"remove_group:{key}")],
            [button("Back", f"view:{key}")],
        ])

    async def message(self, owner: int, text: str, entities=None) -> View:
        if action := self.reply_actions.get(text):
            self.flows.pop(owner, None)
            return await self.callback(owner, action)
        head, _, tail = text.strip().partition(" ")
        command = head.split("@", 1)[0].lower()
        if command in ("/start", "/cancel"):
            self.flows.pop(owner, None)
            return self.menu()
        if command == "/help":
            return self.help()
        if command == "/list":
            return self.listing()
        if command == "/status":
            return self.account_status()
        if command == "/new":
            return self.start(owner)
        if command == "/confirm":
            return self.confirm(owner)
        if command == "/pause":
            return self.pause()
        if command == "/resume":
            return self.ask_resume()
        if command.startswith("/") and command[1:] in ACTIONS:
            action = ACTIONS[command[1:]]
            name = tail.strip()
            validate_campaign_name(name)
            campaign = find_campaign(load_campaigns(self.path), name)
            return await self.action(owner, action, campaign)
        flow = self.flows.get(owner)
        if not flow:
            return self.menu()
        if flow.step in RECIPIENT_FLOWS:
            self.flows.pop(owner, None)
            return self.menu()
        if flow.searching:
            keywords = tuple(word.lstrip("@") for word in text.casefold().split() if word.lstrip("@"))
            if not keywords:
                return self.group_search_prompt(flow)
            flow.keywords = keywords
            return await self.group_callback(owner, "groups", f"{flow.nonce}:0")
        if flow.step == "name":
            name = text.strip()
            validate_campaign_name(name)
            if name in load_campaigns(self.path):
                raise ValueError(f"Campaign already exists: {name}")
            flow.name, flow.step = name, "new_text"
            return View("Enter the ad text to post.")
        if flow.step == "duplicate":
            return self.duplicate(owner, flow, text.strip())
        if flow.step == "new_text":
            flow.text, flow.entities, flow.step = message_text(text), serialize_entities(entities), "new_interval"
            return View("Enter an interval, for example 30m, 2h, or 1d.")
        if flow.step == "new_interval":
            parse_interval(text)
            flow.interval, flow.step = text.strip(), "new_groups"
            return self.group_prompt(flow)
        if flow.step == "new_groups":
            return await self.create(owner, flow, flow.groups + targets(text))
        if flow.step in {"add_group", "remove_group"}:
            return await self.update_groups(owner, flow, targets(text))
        if flow.step == "text":
            changes = {"message": message_text(text), "entities": serialize_entities(entities)}
        elif flow.step == "interval":
            parse_interval(text)
            changes = {"interval": text.strip()}
        else:
            return View("Use the confirm button or /confirm to delete, or /cancel.")
        campaign = self.update(flow.name, **changes)
        self.flows.pop(owner, None)
        return self.details(campaign)

    async def callback(self, owner: int, data: str) -> View:
        action, _, key = data.partition(":")
        if action == "menu":
            self.flows.pop(owner, None)
            return self.menu()
        if action == "help":
            return self.help()
        if action == "new":
            return self.start(owner)
        if action == "status":
            return self.account_status()
        if action == "settings":
            return self.settings()
        if action == "stats":
            return self.statistics()
        if action == "pause":
            return self.pause()
        if action == "resume":
            return self.ask_resume()
        if action == "resume_yes":
            return self.resume(key)
        if action == "confirm":
            flow = self.flows.get(owner)
            if flow is None or record_key(flow.name) != key:
                raise ValueError("That confirmation has expired. Start again from the campaign menu.")
            return self.confirm(owner)
        if action == "list" or action in CAMPAIGN_MENUS:
            self.flows.pop(owner, None)
            return self.listing(int(key), action)
        if action in {"groups", "pick", "save_groups", "remove_pick", "remove_list", "cancel_groups",
                      "group_search", "group_clear"}:
            return await self.group_callback(owner, action, key)
        if action in {"send_page", "send_pick", "send_cancel", "recipient_all", "recipient_clear", "recipient_save"}:
            return await self.recipient_callback(owner, action, key)
        start = 0
        if action == "next":
            key, _, offset = key.partition(":")
            if offset:
                start = int(offset)
        for campaign in load_campaigns(self.path).values():
            if record_key(campaign.name) == key:
                return await self.action(owner, action, campaign, start=start)
        raise ValueError("That button has expired. Open /list to start again.")

    async def action(self, owner: int, action: str, campaign: Campaign, *, start: int = 0) -> View:
        if action == "view":
            self.flows.pop(owner, None)
            return self.details(campaign)
        if action == "group_options":
            self.flows.pop(owner, None)
            return self.group_options(campaign)
        if action == "next":
            return await self.next_sends(campaign, start)
        if action == "history":
            return self.send_history(campaign)
        if action == "preview":
            return self.preview(campaign)
        if action == "duplicate":
            self.flows[owner] = Flow(action, campaign.name, confirmation=campaign)
            return View("Enter a name for the copy. It will start disabled.",
                        [[button("Back", f"view:{record_key(campaign.name)}")]])
        if action in RECIPIENT_FLOWS:
            if action != "schedule_groups":
                self.check_sendable(campaign)
            flow = Flow(action, campaign.name, confirmation=campaign)
            flow.recipient_labels, scheduled = await self.recipient_options(campaign)
            if action == "schedule_groups":
                flow.groups = scheduled
            self.flows[owner] = flow
            return self.recipient_picker(flow, 0)
        if action in {"enable", "disable"}:
            return self.details(self.update(campaign.name, enabled=action == "enable"))
        if action in {"text", "interval", "add_group", "remove_group", "delete"}:
            flow = Flow(action, campaign.name)
            self.flows[owner] = flow
            if action == "text":
                return View("Enter the replacement ad text.", [[button("Back", f"view:{record_key(campaign.name)}")]])
            if action == "interval":
                return View("Enter the new interval, for example 30m or 2h.",
                            [[button("Back", f"view:{record_key(campaign.name)}")]])
            if action == "delete":
                flow.confirmation = campaign
                return View(self.t(f"Delete {campaign.name}? This removes the campaign from the schedule."), [
                    [button("Confirm delete", f"confirm:{record_key(campaign.name)}"), button("Cancel", "menu")],
                ])
            return self.group_prompt(flow)
        if action == "send":
            return await self.send_now(campaign.name)
        raise ValueError("Unknown action. Open /start to see the menu.")

    def check_sendable(self, campaign: Campaign) -> None:
        if reason := campaign.message_length_error():
            raise ValueError(reason)
        if not campaign.enabled:
            raise ValueError("Enable the campaign before sending.")

    async def send_now(self, name: str, *, targets: list[str] | None = None, expected: Campaign | None = None) -> View:
        async with self.dispatch_lock:
            current = find_campaign(load_campaigns(self.path), name)
            self.check_sendable(current)
            if targets is not None:
                if current != expected or not set(targets).issubset(current.groups):
                    raise ValueError("Campaign changed. Open it again before sending to a group.")
                current = replace(current, selected_groups=targets)
            complete = await self.scheduler.dispatch([current], force=True)
        if targets is None or len(targets) != 1:
            text = ("Sent to all selected groups." if complete
                    else "Some or all groups were not sent. Check Status and the runner logs.")
        else:
            text = "Sent to the selected group." if complete else "Could not send to that group. Check delivery and status."
        key = record_key(name)
        return View(text, [
            [button("Account status", "status"), button("Delivery & schedule", f"next:{key}")],
            [button("Campaign", f"view:{key}")],
        ])

    async def recipient_options(self, campaign: Campaign) -> tuple[dict[str, str], list[str]]:
        directory = self.scheduler.directory
        state = self.scheduler.state
        refs = {target: group_ref(target) for target in campaign.groups}
        resolved = {}
        async with self.dispatch_lock:
            groups = getattr(directory, "groups", {})
            if not state.restricted and self.scheduler.clock() >= state.flood_until:
                try:
                    groups = await self.account_lookup(directory.joined, True)
                    for target, ref in refs.items():
                        if ref not in resolved:
                            try:
                                resolved[ref] = await self.account_lookup(directory.resolve, target)
                            except errors.UserBannedInChannelError:
                                resolved[ref] = None
                except FLOOD_WAITS:
                    pass
            cached = getattr(directory, "lookups", {})
        usernames = {name.casefold(): group for group in groups.values() for name in group.usernames}
        options = {}
        checked = set()
        recipients = set(campaign.recipients)
        for target, ref in refs.items():
            kind, value = ref
            group = resolved.get(ref, cached.get(ref))
            if group is None and kind == "username":
                group = usernames.get(value)
            if group is not None:
                group_id = str(group.id)
            elif kind == "channel_id":
                group_id = str(utils.get_peer_id(types.PeerChannel(int(value))))
            elif kind == "id" and value.startswith("-"):
                group_id = value
            else:
                group_id = None
            key = ("chat", group_id) if group_id is not None else ref
            current = options.get(key)
            if (current is None or target == group_id
                    or (kind == "channel_id" and current != group_id and refs[current][0] != "channel_id")):
                options[key] = target
            if target in recipients:
                checked.add(key)
        titles = {str(group.id): f"{group.title[:40]} ({group.id})" for group in groups.values()}
        labels = {target: titles.get(key[1], target[:60]) if key[0] == "chat" else target[:60]
                  for key, target in options.items()}
        return labels, [target for key, target in options.items() if key in checked]

    def recipient_picker(self, flow: Flow, start: int, *, empty: bool = False) -> View:
        nonce = flow.nonce
        single = flow.step == "send_group"
        scheduled = flow.step == "schedule_groups"
        chosen = set(flow.groups)
        options = flow.recipient_labels
        entries = [
            button(f"{'✅ ' if target in chosen else ''}{label}",
                   f"send_pick:{nonce}:{record_key(target)}")
            for target, label in options.items()
        ]
        back = [button("Back", f"send_cancel:{nonce}")]
        caption = "Choose one group to send the ad to now. The recurring schedule's groups won't change."
        if not single:
            caption = ("Choose which groups receive scheduled posts." if scheduled
                       else "Choose groups for this send only. The recurring schedule won't change.")
            caption = f"{self.t(caption)}\n{self.t('Selected')}: {len(chosen)} / {len(options)}"
            if empty:
                caption += f"\n{self.t('Select at least one group.')}"
        flow.group_page = min(max(start, 0), (len(entries) - 1) // PAGE_SIZE * PAGE_SIZE)
        view = self.page(caption, entries, flow.group_page, f"send_page:{nonce}", back)
        if not single:
            view.buttons[-1:-1] = [
                [button("Select all", f"recipient_all:{nonce}"), button("Clear selection", f"recipient_clear:{nonce}")],
                [button("Save selection" if scheduled else "Send to selected groups", f"recipient_save:{nonce}")],
            ]
        return view

    async def recipient_callback(self, owner: int, action: str, payload: str) -> View:
        nonce, _, key = payload.partition(":")
        flow = self.flows.get(owner)
        if flow is None or flow.nonce != nonce or flow.step not in RECIPIENT_FLOWS:
            raise ValueError("That group selection has expired.")
        campaign = find_campaign(load_campaigns(self.path), flow.name)
        scheduled = flow.step == "schedule_groups"
        if action == "send_cancel":
            self.flows.pop(owner)
            return self.group_options(campaign) if scheduled else self.details(campaign)
        if campaign != flow.confirmation:
            raise ValueError("Campaign changed. Open it again before editing groups." if scheduled
                             else "Campaign changed. Open it again before sending to a group.")
        if not scheduled:
            self.check_sendable(campaign)
        if action == "send_page":
            return self.recipient_picker(flow, int(key))
        if action == "send_pick":
            target = next((target for target in flow.recipient_labels if record_key(target) == key), None)
            if target is None:
                raise ValueError("That group is not configured for the campaign.")
            if flow.step == "send_group":
                self.flows.pop(owner)
                return await self.send_now(campaign.name, targets=[target], expected=campaign)
            if target in flow.groups:
                flow.groups.remove(target)
            else:
                flow.groups.append(target)
        elif flow.step == "send_group":
            raise ValueError("That group selection has expired.")
        elif action == "recipient_all":
            flow.groups = list(flow.recipient_labels)
        elif action == "recipient_clear":
            flow.groups.clear()
        elif action == "recipient_save":
            chosen = set(flow.groups)
            selected = [target for target in flow.recipient_labels if target in chosen]
            if not selected:
                return self.recipient_picker(flow, flow.group_page, empty=True)
            if scheduled:
                with edit_campaigns(self.path, timeout=0) as campaigns:
                    if find_campaign(campaigns, campaign.name) != campaign:
                        raise ValueError("Campaign changed. Open it again before editing groups.")
                    campaign = replace(campaign, selected_groups=selected)
                    campaigns[campaign.name] = campaign
                self.flows.pop(owner)
                return self.group_options(campaign)
            self.flows.pop(owner)
            return await self.send_now(campaign.name, targets=selected, expected=campaign)
        flow.nonce = token_hex(8)
        return self.recipient_picker(flow, flow.group_page)

    async def create(self, owner: int, flow: Flow, groups: list[str]) -> View:
        groups = await self.merge_targets([], groups)
        campaign = Campaign.new(flow.name, flow.text, groups, flow.interval, enabled=False, entities=flow.entities)
        with edit_campaigns(self.path, timeout=0) as campaigns:
            if campaign.name in campaigns:
                raise ValueError(f"Campaign already exists: {campaign.name}")
            campaigns[campaign.name] = campaign
        self.flows.pop(owner, None)
        return self.details(campaign)

    def update(self, name: str, **changes) -> Campaign:
        with edit_campaigns(self.path, timeout=0) as campaigns:
            campaign = replace(find_campaign(campaigns, name), **changes)
            campaigns[name] = campaign
        return campaign

    def duplicate(self, owner: int, flow: Flow, name: str) -> View:
        validate_campaign_name(name)
        with edit_campaigns(self.path, timeout=0) as campaigns:
            source = find_campaign(campaigns, flow.name)
            if source != flow.confirmation:
                raise ValueError("Campaign changed. Open it again before duplicating.")
            if name in campaigns:
                raise ValueError(f"Campaign already exists: {name}")
            copy = Campaign.new(name, source.message, source.groups, source.interval,
                                enabled=False, entities=source.entities)
            copy = replace(copy, selected_groups=source.selected_groups)
            campaigns[name] = copy
        self.flows.pop(owner, None)
        return self.details(copy)

    def confirm(self, owner: int) -> View:
        flow = self.flows.get(owner)
        if flow is None or flow.step != "delete":
            raise ValueError("No pending deletion.")
        with edit_campaigns(self.path, timeout=0) as campaigns:
            if find_campaign(campaigns, flow.name) != flow.confirmation:
                raise ValueError("Campaign changed. Open it again before deleting.")
            del campaigns[flow.name]
        self.flows.pop(owner, None)
        return self.listing()

    def group_prompt(self, flow: Flow) -> View:
        cancel = button("Cancel", f"cancel_groups:{flow.nonce}")
        if flow.step == "remove_group":
            return View("Enter groups to remove, or select a configured group.", [
                [button("Configured groups", f"remove_list:{flow.nonce}:0"), cancel],
            ])
        rows = [[button("Joined groups", f"group_clear:{flow.nonce}"), cancel],
                [button("Search my groups", f"group_search:{flow.nonce}")]]
        if flow.step == "new_groups" and flow.groups:
            rows.insert(0, [button(f"Save {len(flow.groups)} selected group(s)", f"save_groups:{flow.nonce}")])
        return View("Choose or search your joined groups. You can also enter IDs, usernames or links separated by spaces.", rows)

    def group_search_prompt(self, flow: Flow) -> View:
        flow.searching = True
        return View("Type a keyword from the group's name or @username.", [
            [button("Show all groups", f"group_clear:{flow.nonce}"), button("Cancel", f"cancel_groups:{flow.nonce}")],
        ])

    def group_picker(self, flow: Flow, groups, start: int) -> View:
        nonce = flow.nonce
        chosen = set(flow.groups) if flow.step == "new_groups" else set()
        entries = []
        for group in groups.values():
            fields = (group.title.casefold(), *(name.casefold() for name in group.usernames))
            if all(any(word in field for field in fields) for word in flow.keywords):
                label = f"{'✅ ' if str(group.id) in chosen else ''}{group.title[:40]} ({group.id})"
                entries.append(button(label, f"pick:{nonce}:{group.id}"))
        back = [button("Search my groups", f"group_search:{nonce}"), button("Cancel", f"cancel_groups:{nonce}")]
        if flow.keywords:
            back.insert(1, button("Show all groups", f"group_clear:{nonce}"))
            caption = ("Matching groups — choose a result." if entries
                       else "No joined groups match. Try a different keyword.")
        else:
            caption = "Pick the groups this campaign should post in. Tap again to unselect." if entries else "No joined groups found."
        flow.group_page = min(max(start, 0), max(0, (len(entries) - 1) // PAGE_SIZE * PAGE_SIZE))
        view = self.page(caption, entries, flow.group_page, f"groups:{nonce}", back)
        if flow.groups:
            view.buttons.insert(-1, [button(f"Save {len(flow.groups)} selected", f"save_groups:{nonce}")])
        return view

    async def account_lookup(self, operation, *args):
        directory = self.scheduler.directory
        if wait := getattr(directory, "blocked_for", lambda: 0)():
            raise errors.FloodWaitError(request=None, capture=wait)
        try:
            return await operation(*args)
        except FLOOD_WAITS as exc:
            if hasattr(directory, "block"):
                directory.block(exc.seconds)
            raise
        except errors.PeerFloodError:
            self.scheduler.restrict_sending()
            raise

    async def target_keys(self, selected: list[str]) -> list[tuple[str, str]]:
        keys = {}
        async with self.dispatch_lock:
            for target in selected:
                ref = group_ref(target)
                if ref not in keys:
                    group = await self.account_lookup(self.scheduler.directory.resolve, target)
                    keys[ref] = ("chat", str(group.id)) if group is not None else ref
        return [keys[group_ref(target)] for target in selected]

    async def merge_targets(self, existing: list[str], additions: list[str]) -> list[str]:
        targets = existing + additions
        keys = await self.target_keys(targets)
        touched = set(keys[len(existing):])
        result = []
        seen = set()
        for target, key in zip(targets, keys):
            if key not in touched:
                result.append(target)
            elif key not in seen:
                kind, value = key
                result.append(value if kind == "chat" else target)
                seen.add(key)
        return result

    async def group_callback(self, owner: int, action: str, payload: str) -> View:
        nonce, _, key = payload.partition(":")
        flow = self.flows.get(owner)
        if flow is None or flow.nonce != nonce or flow.step not in {"new_groups", "add_group", "remove_group"}:
            raise ValueError("This menu is outdated. Open the current group picker again.")
        cancel = button("Cancel", f"cancel_groups:{nonce}")
        if action == "cancel_groups":
            self.flows.pop(owner)
            if flow.step == "new_groups":
                return self.menu()
            return self.group_options(find_campaign(load_campaigns(self.path), flow.name))
        if flow.step == "remove_group":
            campaign = find_campaign(load_campaigns(self.path), flow.name)
            if action == "remove_list":
                entries = [
                    button(target[:60], f"remove_pick:{nonce}:{record_key(target)}") for target in campaign.groups
                ]
                return self.page("Choose a group to remove.", entries, int(key), f"remove_list:{nonce}", [cancel])
            if action == "remove_pick":
                selected = [target for target in campaign.groups if record_key(target) == key]
                if selected:
                    return await self.update_groups(owner, flow, selected)
                raise ValueError("That group is no longer configured for the campaign.")
            raise ValueError("This menu is outdated. Open the current group picker again.")
        if action == "save_groups" and flow.step == "new_groups":
            return await self.create(owner, flow, flow.groups)
        if action == "group_search":
            return self.group_search_prompt(flow)
        if action == "group_clear":
            flow.keywords = ()
            action, key = "groups", "0"
        if action not in {"groups", "pick"}:
            raise ValueError("That group selection has expired.")
        async with self.dispatch_lock:
            groups = await self.account_lookup(self.scheduler.directory.joined, True)
        flow.searching = False
        if action == "groups":
            return self.group_picker(flow, groups, int(key))
        group_id = int(key)
        if group_id not in groups:
            raise ValueError("That group is no longer in your joined list.")
        if flow.step == "add_group":
            return await self.update_groups(owner, flow, [key])
        if key in flow.groups:
            flow.groups.remove(key)
        else:
            flow.groups.append(key)
        if flow.keywords:
            return self.group_picker(flow, groups, flow.group_page)
        return self.group_prompt(flow)

    async def update_groups(self, owner: int, flow: Flow, selected: list[str]) -> View:
        current = find_campaign(load_campaigns(self.path), flow.name)
        if flow.step == "add_group":
            groups = await self.merge_targets(current.groups, selected)
        else:
            keys = await self.target_keys(current.groups + selected)
            existing = keys[:len(current.groups)]
            remove = set(keys[len(current.groups):])
            if not remove.issubset(existing):
                raise ValueError("That group is not configured for the campaign.")
            groups = [target for target, key in zip(current.groups, existing) if key not in remove]
            if not groups:
                raise ValueError("A campaign must have at least one group. Add another group or delete the campaign.")
        recipients = current.selected_groups
        if recipients is not None:
            if flow.step == "add_group":
                keys = await self.target_keys(recipients + groups)
                selected_keys = set(keys[:len(recipients)])
                recipients = [target for target, key in zip(groups, keys[len(recipients):]) if key in selected_keys]
            else:
                recipients = [target for target in recipients if target in groups]
            if not recipients:
                raise ValueError("Choose another scheduled group before removing the last selected group.")
        with edit_campaigns(self.path, timeout=0) as campaigns:
            if find_campaign(campaigns, flow.name) != current:
                raise ValueError("Campaign changed. Open it again before editing groups.")
            campaign = replace(current, groups=groups, selected_groups=recipients)
            campaigns[flow.name] = campaign
        self.flows.pop(owner, None)
        return self.details(campaign)

    def account_status(self) -> View:
        state = self.scheduler.state
        now = self.scheduler.clock()
        if state.restricted:
            status = "Sending paused: Telegram restricted the personal account."
        elif state.flood_until > now:
            status = f"Telegram flood wait: sending paused until {utc(state.flood_until)}."
        else:
            status = "No account-wide sending pause."
        t = self.t
        wait = getattr(self.scheduler.directory, "blocked_for", lambda: 0)()
        lines = [t("Sending paused. Nothing will be sent until you resume it.") if state.paused else t("Sending is on."),
                 t(status)]
        if wait:
            lines.append(t(f"Telegram asked to wait {wait} more seconds before the group list can load again."))
        campaigns = list(load_campaigns(self.path).values())
        for campaign in campaigns[:12]:
            name = campaign.name
            groups = state.deliveries.get(campaign.delivery_key, {}).values()
            last = max((entry["last_sent"] for entry in groups if entry["last_sent"] is not None), default=None)
            lines.append(f"• {name}: {t('Enabled' if campaign.enabled else 'Disabled')}, "
                         f"{t('Last sent')}: {self.when(last, now)}"
                         f" | {t('Sent')}: {sum(entry['sent'] for entry in groups)}"
                         f" | {t('Failed')}: {sum(entry['failed'] for entry in groups)}")
        if len(campaigns) > 12:
            lines.append(t("Open Campaigns to see the remaining campaigns."))
        return View("\n".join(lines), [[button("Campaigns", "list:0"), button("Menu", "menu")], [self.pause_button()]])

    def pause(self) -> View:
        self.resume_nonce = None
        self.scheduler.state.paused = True
        self.scheduler.state.save()
        return View("Sending paused. Nothing will be sent until you resume it.", [[self.pause_button(), button("Menu", "menu")]])

    def ask_resume(self) -> View:
        if not self.scheduler.state.paused:
            return View("Sending is already on.", [[button("Menu", "menu")]])
        self.resume_nonce = token_hex(8)
        return View("Resume sending? Enabled campaigns will start posting to their selected groups on schedule.",
                    [[button("Yes, resume sending", f"resume_yes:{self.resume_nonce}"), button("Cancel", "menu")]])

    def resume(self, nonce: str) -> View:
        if not self.resume_nonce or nonce != self.resume_nonce:
            raise ValueError("That confirmation has expired. Start again from the campaign menu.")
        self.resume_nonce = None
        self.scheduler.state.paused = False
        self.scheduler.state.save()
        return View("Sending resumed.", [[self.pause_button(), button("Menu", "menu")]])

    def preview(self, campaign: Campaign) -> View:
        t = self.t
        back = [[button("Campaign", f"view:{record_key(campaign.name)}")]]
        prefix = f"{t('Ad text exactly as it will be posted:')}\n\n"
        text = (prefix + campaign.message + f"\n\n"
                f"{t('Characters')}: {len(campaign.message)} | {t('Groups count')}: {len(campaign.recipients)} | "
                f"{t('Every')} \u2066{campaign.interval}\u2069\n{t('Nothing was sent.')}")
        return View(text, back, entities=shift_entities(campaign.entities, prefix))

    def when(self, sent: float | None, now: float) -> str:
        if sent is None:
            return self.t("No confirmed send")
        age = int(max(0, now - sent))
        if age < 60:
            relative = self.t("just now")
        else:
            divisor, unit = next((size, word) for size, word in ((86400, "day"), (3600, "hour"), (60, "minute"))
                                 if age >= size)
            count = age // divisor
            relative = self.t(f"{count} {unit}{'s' if count != 1 else ''} ago")
        return f"{relative} ({self.t(utc(sent))})"

    def send_history(self, campaign: Campaign) -> View:
        key = record_key(campaign.name)
        t = self.t
        lines = [f"{t('Send history')}: {campaign.name}"]
        events = self.scheduler.state.history.get(campaign.delivery_key, [])
        if not events:
            lines.append(t("No recorded sends or errors yet."))
        for event in reversed(events):
            outcome = f"{t('Failed')} ({event['error']})" if event["error"] else t("Sent")
            lines.append(f"• {t(utc(event['at']))} | {t('Group ID')} {event['group']} | {outcome}")
        return View("\n".join(lines), [[button("Delivery & schedule", f"next:{key}"), button("Campaign", f"view:{key}")]])

    def delivery_lines(self, label: str, result: dict | None, next_send: str, now: float) -> list[str]:
        t = self.t
        lines = [
            f"\n• {label}",
            f"{t('Last sent')}: {self.when(result['last_sent'] if result else None, now)}",
            f"{t('Next send')}: {next_send} | {t('Sent')}: {result['sent'] if result else 0}"
            f" | {t('Failed')}: {result['failed'] if result else 0}",
        ]
        if result:
            outcome = t("Sent" if result["ok"] else "Failed")
            lines.append(f"{t('Latest result')}: {outcome} ({t(utc(result['last_at']))})")
            if result["last_error"]:
                lines.append(f"{t('Last error')}: {result['last_error']}")
            if result["streak"] >= FAILURE_WARNING_THRESHOLD:
                lines.append(t("Repeated failures — check posting permissions."))
        return lines

    async def next_sends(self, campaign: Campaign, start: int = 0) -> View:
        key = record_key(campaign.name)
        back = [[button("Send history", f"history:{key}"), button("Campaign", f"view:{key}")]]
        t = self.t
        async with self.dispatch_lock:
            campaign = find_campaign(load_campaigns(self.path), campaign.name)
            state = self.scheduler.state
            now = self.scheduler.clock()
            if not state.restricted and state.flood_until > now:
                return View(self.account_status().text, back)
            lines = [f"{t('Delivery & schedule')}: {campaign.name}"]
            delivery = state.deliveries.get(campaign.delivery_key, {})
            recipients = set(campaign.recipients)
            targets = (list(delivery) if state.restricted else campaign.recipients
                       + [target for target in campaign.groups if target not in recipients])
            start = min(max(start, 0), max(0, (len(targets) - 1) // PAGE_SIZE * PAGE_SIZE))
            if state.restricted:
                lines.append(t("Sending paused: Telegram restricted the personal account."))
                lines.append(t("Saved group deliveries:") if delivery else t("No recorded sends or errors yet."))
            reason = campaign.message_length_error()
            if reason:
                lines.append(t(reason))
            seen = set()
            for target in targets[start:start + PAGE_SIZE]:
                if state.restricted:
                    lines.extend(self.delivery_lines(f"{t('Group ID')} {target}", delivery[target], t("Not scheduled"), now))
                    continue
                group = await self.account_lookup(self.scheduler.directory.resolve, target)
                if not group:
                    kind, value = group_ref(target)
                    group_id = str(utils.get_peer_id(types.PeerChannel(int(value)))) if kind == "channel_id" else value
                    if kind not in {"id", "channel_id"} or group_id not in delivery:
                        lines.append(f"{target[:75]}: {t('not found among joined groups')}")
                    elif group_id not in seen:
                        seen.add(group_id)
                        label = f"{t('Group ID')} {group_id} — {t('not found among joined groups')}"
                        lines.extend(self.delivery_lines(label, delivery[group_id], t("Not scheduled"), now))
                elif str(group.id) not in seen:
                    group_id = str(group.id)
                    seen.add(group_id)
                    result = delivery.get(group_id)
                    due = state.next_due(campaign, group_id)
                    if not campaign.enabled:
                        next_send = t("Disabled")
                    elif state.paused or reason or target not in recipients:
                        next_send = t("Not scheduled")
                    else:
                        next_send = t("due now") if due <= now else t(utc(due))
                    lines.extend(self.delivery_lines(f"{group.title[:64]} ({group_id})", result, next_send, now))
        nav = []
        if start:
            nav.append(button("Previous", f"next:{key}:{start - PAGE_SIZE}"))
        if start + PAGE_SIZE < len(targets):
            nav.append(button("Next", f"next:{key}:{start + PAGE_SIZE}"))
        return View("\n".join(lines), ([nav] if nav else []) + back)
