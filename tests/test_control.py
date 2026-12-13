import asyncio
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from telethon import errors, types, utils

from adbot.__main__ import run_scheduler
from adbot.config import edit_campaigns, load_campaigns
from adbot.control import ControlBot, record_key
from adbot.scheduler import Schedule, Scheduler
from adbot.telegram import Group, GroupDirectory, control_settings


def message(text, *, sender=100, private=True, entities=None):
    return SimpleNamespace(sender_id=sender, is_private=private, raw_text=text,
                           message=SimpleNamespace(message=text, entities=entities), respond=AsyncMock())


def callback(data, *, sender=100, private=True):
    return SimpleNamespace(sender_id=sender, is_private=private, data=data.encode(),
                           answer=AsyncMock(), respond=AsyncMock())


def button_data(inline_button):
    return getattr(inline_button, "type", inline_button).data


class ControlTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data_dir = Path(directory.name)
        self.path = self.data_dir / "campaigns.json"
        self.state = Schedule(self.data_dir / "schedule.json")
        self.group = Group(-20, "Approved ads", ("ads_group",), "peer")
        self.extra = Group(-21, "Another group", ("another",), "another_peer")
        self.send = AsyncMock()
        directory = SimpleNamespace(
            joined=AsyncMock(return_value={self.group.id: self.group, self.extra.id: self.extra}),
            resolve=AsyncMock(side_effect={
                "@ads_group": self.group, "-20": self.group, "https://t.me/another": self.extra, "-21": self.extra,
                "https://t.me/+AdsInvite": self.group,
            }.get),
            client=SimpleNamespace(send_message=self.send),
        )
        self.scheduler = Scheduler(directory, self.state, clock=lambda: 1000, pause=AsyncMock())
        self.bot = ControlBot(self.path, self.scheduler, asyncio.Lock(), frozenset({100, 200}))

    async def test_group_ban_in_lookup_does_not_restrict_account(self):
        from telethon import errors
        op = AsyncMock(side_effect=errors.UserBannedInChannelError(request=None))
        with self.assertRaises(errors.UserBannedInChannelError):
            await self.bot.account_lookup(op)
        self.assertFalse(self.state.restricted)

    async def test_peer_flood_in_lookup_restricts_account(self):
        from telethon import errors
        op = AsyncMock(side_effect=errors.PeerFloodError(request=None))
        with self.assertRaises(errors.PeerFloodError):
            await self.bot.account_lookup(op)
        self.assertTrue(self.state.restricted)

    async def text(self, text, *, sender=100, entities=None):
        event = message(text, sender=sender, entities=entities)
        await self.bot.on_message(event)
        event.respond.assert_awaited_once()
        return event.respond.await_args

    async def click(self, data, *, sender=100):
        event = callback(data, sender=sender)
        await self.bot.on_callback(event)
        event.answer.assert_awaited_once()
        event.respond.assert_awaited_once()
        return event.respond.await_args

    async def create(self):
        for text in ("/new", "weekend", "Sale today", "2h", "@ads_group"):
            await self.text(text)
        return load_campaigns(self.path)["weekend"]

    async def test_rejects_unauthorized_users_and_all_group_chats(self):
        bot_client = Mock()
        self.bot.register(bot_client)
        self.assertEqual(bot_client.add_event_handler.call_count, 2)
        for sender, private in ((900, True), (100, False)):
            with self.subTest(sender=sender, private=private):
                incoming = message("/new", sender=sender, private=private)
                query = callback("new", sender=sender, private=private)
                await self.bot.on_message(incoming)
                await self.bot.on_callback(query)
                incoming.respond.assert_not_awaited()
                query.respond.assert_not_awaited()
                query.answer.assert_not_awaited()
        self.assertFalse(self.bot.flows)
        self.assertIn("Telegram Group Ads", (await self.text("/start", sender=200)).args[0])

    async def test_guided_creation_uses_joined_picker_and_is_private_per_owner(self):
        menu = await self.text("/start")
        new = menu.kwargs["buttons"].rows[1].buttons[0]
        self.assertEqual(new.text, "➕ New campaign")
        await self.text(new.text)
        await self.text("weekend")
        self.assertIn("4096-character limit", (await self.text("x" * 4097)).args[0])
        await self.text("Sale today")
        self.assertIn("interval must", (await self.text("bad interval")).args[0])
        prompt = await self.text("2h")
        await self.text("/cancel", sender=200)
        picker = await self.click(button_data(prompt.kwargs["buttons"][0][0]).decode())
        pick = button_data(picker.kwargs["buttons"][0][0])
        self.assertRegex(pick, rb"^pick:[a-f0-9]{16}:-20$")
        selected = await self.click(pick.decode())
        await self.click(button_data(selected.kwargs["buttons"][0][0]).decode())
        campaign = load_campaigns(self.path)["weekend"]
        self.assertEqual((campaign.message, campaign.interval, campaign.groups, campaign.enabled),
                         ("Sale today", "2h", ["-20"], False))
        self.assertNotIn(100, self.bot.flows)
        self.send.assert_not_awaited()

    async def test_persistent_keyboard_colors_and_routes(self):
        await self.create()
        markup = (await self.text("/start")).kwargs["buttons"]
        self.assertIsInstance(markup, types.ReplyKeyboardMarkup)
        self.assertTrue(markup.resize)
        self.assertTrue(markup.persistent)
        self.assertEqual([len(row.buttons) for row in markup.rows], [1, 1, 2, 2, 2, 2])
        self.assertTrue(markup.rows[0].buttons[0].style.bg_primary)
        self.assertTrue(markup.rows[1].buttons[0].style.bg_success)
        pause, resume = markup.rows[4].buttons
        self.assertTrue(pause.style.bg_danger)
        self.assertTrue(resume.style.bg_success)
        buttons = {item.text.split(" ", 1)[1]: item.text for row in markup.rows for item in row.buttons}
        for label, expected in (("Campaigns", "Campaigns"), ("Campaign groups", "Choose a campaign"),
                                ("Send now", "Choose a campaign"), ("Account status", "Last sent"),
                                ("Statistics", "All-time totals"), ("Settings", "Settings"),
                                ("Help", "Commands are optional")):
            with self.subTest(label=label):
                response = await self.text(buttons[label])
                self.assertIn(expected, response.args[0])
                self.assertIsInstance(response.kwargs["buttons"], list)
        await self.text(pause.text)
        self.assertTrue(self.state.paused)
        confirm = await self.text(resume.text)
        self.assertTrue(self.state.paused)
        await self.click(menu_button(confirm, "Yes, resume sending"))
        self.assertFalse(self.state.paused)
        self.send.assert_not_awaited()

    async def test_dashboard_and_statistics_use_saved_results(self):
        campaign = await self.create()
        self.bot.update("weekend", groups=["-20", "-21"], selected_groups=["-21"], enabled=True)
        self.state.record_result(campaign.delivery_key, "-21", 990)
        self.state.record_result(campaign.delivery_key, "-21", 995, OSError())
        self.state.record_result("deleted", "-20", 999)
        self.scheduler.directory.resolve.reset_mock()
        dashboard = (await self.text("/start")).args[0]
        self.assertIn("Active campaigns: 1 / 1", dashboard)
        self.assertIn("Scheduled group entries: 1", dashboard)
        self.assertIn("Last sent: just now", dashboard)
        stats = (await self.text("📊 Statistics")).args[0]
        self.assertIn("Sent: 1\nFailed: 1", stats)
        self.scheduler.directory.resolve.assert_not_awaited()
        self.send.assert_not_awaited()

    async def test_duplicate_preserves_settings_but_starts_disabled_with_fresh_history(self):
        await self.create()
        source = self.bot.update("weekend", groups=["-20", "-21"], selected_groups=["-21"], enabled=True,
                                 entities=[types.MessageEntityBold(offset=0, length=4).to_dict()])
        self.state.record_result(source.delivery_key, "-21", 990)
        view = await self.click(f"view:{record_key(source.name)}")
        await self.click(menu_button(view, "Duplicate campaign"))
        self.assertIn("already exists", (await self.text("weekend")).args[0])
        await self.text("weekend_copy")
        saved = load_campaigns(self.path)
        copy = saved["weekend_copy"]
        self.assertEqual(saved["weekend"], source)
        self.assertEqual(copy, replace(source, name=copy.name, enabled=False, delivery_id=copy.delivery_id))
        self.assertNotEqual(copy.delivery_id, source.delivery_id)
        self.assertNotIn(copy.delivery_key, self.state.history)
        self.send.assert_not_awaited()

    async def test_edit_groups_text_interval_and_confirm_delete(self):
        await self.create()
        await self.click(f"text:{record_key('weekend')}")
        await self.text("Replacement")
        await self.text("/interval weekend")
        await self.text("30m")
        await self.text("/addgroup weekend")
        await self.text("https://t.me/another")
        campaign = load_campaigns(self.path)["weekend"]
        self.assertEqual((campaign.message, campaign.interval, campaign.groups),
                         ("Replacement", "30m", ["-20", "-21"]))
        await self.text("/removegroup weekend")
        await self.text("@ads_group")
        self.assertEqual(load_campaigns(self.path)["weekend"].groups, ["-21"])
        prompt = await self.text("/removegroup weekend")
        picker = await self.click(button_data(prompt.kwargs["buttons"][0][0]).decode())
        self.assertIn("at least one group", (
            await self.click(button_data(picker.kwargs["buttons"][0][0]).decode())
        ).args[0])
        await self.text("/enable weekend")
        self.assertTrue(load_campaigns(self.path)["weekend"].enabled)
        await self.text("/disable weekend")
        self.assertFalse(load_campaigns(self.path)["weekend"].enabled)
        await self.text("/delete weekend")
        self.assertIn("weekend", load_campaigns(self.path))
        await self.text("/confirm", sender=200)
        self.assertIn("weekend", load_campaigns(self.path))
        await self.click(f"confirm:{record_key('weekend')}")
        self.assertEqual(load_campaigns(self.path), {})

    async def test_send_now_uses_personal_client_and_reports_schedule(self):
        await self.create()
        self.assertIn("Enable the campaign", (await self.text("/sendnow weekend")).args[0])
        await self.text("/enable weekend")
        self.assertIn("due now", (await self.text("/next weekend")).args[0])
        self.assertIn("Sent to all", (await self.text("/sendnow weekend")).args[0])
        self.send.assert_awaited_once_with("peer", "Sale today", formatting_entities=None, parse_mode=None)
        self.assertIn("UTC", (await self.text("/next weekend")).args[0])
        self.state.flood_until = 1100
        self.assertIn("flood wait", (await self.text("/status")).args[0])
        await self.text("/sendnow weekend")
        self.assertEqual(self.send.await_count, 1)
        self.state.restricted = True
        self.assertIn("restricted", (await self.text("/status")).args[0])

    async def test_send_group_only_posts_to_selected_group_and_keeps_schedule_targets(self):
        await self.create()
        await self.text("/addgroup weekend")
        await self.text("-21")
        self.assertIn("Enable the campaign", (await self.text("/sendgroup weekend")).args[0])
        await self.text("/enable weekend")
        picker = await self.text("/sendgroup weekend")
        picked = button_data(picker.kwargs["buttons"][1][0]).decode()
        self.assertIn("Another group", picker.kwargs["buttons"][1][0].text)
        self.send.assert_not_awaited()
        self.assertIn("expired", (await self.click(picked, sender=200)).args[0])
        self.assertIn("Sent to the selected group", (await self.click(picked)).args[0])
        self.assertIn("expired", (await self.click(picked)).args[0])
        self.send.assert_awaited_once_with("another_peer", "Sale today", formatting_entities=None, parse_mode=None)
        self.assertEqual(load_campaigns(self.path)["weekend"].groups, ["-20", "-21"])
        self.assertEqual(self.state.attempts["weekend"], {"-21": 1000})

    async def test_send_group_does_not_send_after_campaign_changes_or_while_paused(self):
        await self.create()
        await self.text("/enable weekend")
        key = record_key("weekend")
        picker = await self.click(f"send_group:{key}")
        picked = button_data(picker.kwargs["buttons"][0][0]).decode()
        self.bot.update("weekend", message="Changed.")
        self.assertIn("Campaign changed", (await self.click(picked)).args[0])
        picker = await self.click(f"send_group:{key}")
        picked = button_data(picker.kwargs["buttons"][0][0]).decode()
        await self.text("/pause")
        self.assertIn("Sending is paused", (await self.click(picked)).args[0])
        self.send.assert_not_awaited()

    async def test_scheduled_groups_menu_limits_dispatch_and_keeps_configured_groups(self):
        await self.create()
        self.bot.update("weekend", groups=["-20", "-21", "-22"])
        third = Group(-22, "Third group", (), "third_peer")
        self.scheduler.directory.resolve.side_effect = {"-20": self.group, "-21": self.extra, "-22": third}.get
        self.scheduler.directory.joined.return_value[-22] = third

        menu = await self.text("hello")
        campaigns = await self.text(next(label for label in labels(menu) if label.endswith(" Campaign groups")))
        options = await self.click(menu_button(campaigns, "Disabled: weekend"))
        picker = await self.click(menu_button(options, "Choose scheduled groups"))
        self.assertIn("Selected: 3 / 3", picker.args[0])
        cleared = await self.click(menu_button(picker, "Clear selection"))
        empty = await self.click(menu_button(cleared, "Save selection"))
        self.assertIn("Select at least one group", empty.args[0])
        picker = await self.click(menu_button(empty, "Select all"))
        picker = await self.click(menu_button(picker, "✅ Third group (-22)"))
        save = menu_button(picker, "Save selection")
        self.assertIn("expired", (await self.click(save, sender=200)).args[0])
        self.send.assert_not_awaited()
        options = await self.click(save)
        self.assertIn("Scheduled groups: 2 / 3", options.args[0])
        self.assertIn("expired", (await self.click(save)).args[0])

        details = await self.click(menu_button(options, "Back"))
        await self.click(menu_button(details, "Enable"))
        campaign = load_campaigns(self.path)["weekend"]
        self.assertEqual(campaign.groups, ["-20", "-21", "-22"])
        self.assertEqual(campaign.recipients, ["-20", "-21"])
        await self.scheduler.dispatch([campaign])
        self.assertEqual([call.args[0] for call in self.send.await_args_list], ["peer", "another_peer"])
        delivery = (await self.text("/next weekend")).args[0]
        self.assertIn("Third group (-22)\nLast sent: No confirmed send\nNext send: Not scheduled", delivery)

    async def test_send_now_menu_sends_to_checked_groups_across_pages_without_changing_schedule(self):
        await self.create()
        groups = {-20: self.group, -21: self.extra}
        groups.update({i: Group(i, f"Extra {i}", (), f"peer{i}") for i in range(-22, -29, -1)})
        self.scheduler.directory.resolve.side_effect = {str(i): group for i, group in groups.items()}.get
        self.scheduler.directory.joined.return_value = groups
        self.bot.update("weekend", groups=[str(i) for i in groups], selected_groups=["-21"], enabled=True)
        menu = await self.text("menu")
        campaigns = await self.text(next(label for label in labels(menu) if label.endswith(" Send now")))
        picker = await self.click(menu_button(campaigns, "Enabled: weekend"))
        self.assertIn("Selected: 0 / 9", picker.args[0])
        picker = await self.click(menu_button(picker, "Approved ads (-20)"))
        picker = await self.click(menu_button(picker, "Next"))
        picker = await self.click(menu_button(picker, "Extra -28 (-28)"))
        self.assertIn("Selected: 2 / 9", picker.args[0])
        self.send.assert_not_awaited()
        sent = await self.click(menu_button(picker, "Send to selected groups"))
        self.assertIn("Sent to all selected groups", sent.args[0])
        self.assertEqual([call.args[0] for call in self.send.await_args_list], ["peer", "peer-28"])
        self.assertEqual(load_campaigns(self.path)["weekend"].recipients, ["-21"])

    async def test_adding_and_removing_groups_preserves_explicit_recipients(self):
        await self.create()
        self.bot.update("weekend", selected_groups=["-20"])
        await self.text("/addgroup weekend")
        await self.text("-21")
        campaign = load_campaigns(self.path)["weekend"]
        self.assertEqual(campaign.groups, ["-20", "-21"])
        self.assertEqual(campaign.recipients, ["-20"])
        await self.text("/removegroup weekend")
        self.assertIn("last selected group", (await self.text("-20")).args[0])
        await self.text("-21")
        self.assertEqual(load_campaigns(self.path)["weekend"].recipients, ["-20"])

    async def test_old_recipient_checklist_cannot_send_or_save_a_changed_selection(self):
        await self.create()
        self.bot.update("weekend", groups=["-20", "-21"], enabled=True)
        key = record_key("weekend")
        for action, confirm in (("send_selected", "Send to selected groups"), ("schedule_groups", "Save selection")):
            with self.subTest(action=action):
                picker = await self.click(f"{action}:{key}")
                picker = await self.click(menu_button(picker, "Clear selection"))
                first = await self.click(menu_button(picker, "Approved ads (-20)"))
                latest = await self.click(menu_button(first, "Another group (-21)"))
                self.assertIn("Selected: 1 / 2", first.args[0])
                self.assertIn("Selected: 2 / 2", latest.args[0])
                self.assertIn("expired", (await self.click(menu_button(first, confirm))).args[0])
                self.assertIsNone(load_campaigns(self.path)["weekend"].selected_groups)
                self.send.assert_not_awaited()
                await self.click(menu_button(latest, confirm))
                if action == "send_selected":
                    self.assertEqual([call.args[0] for call in self.send.await_args_list], ["peer", "another_peer"])
                    self.send.reset_mock()
                else:
                    self.assertEqual(load_campaigns(self.path)["weekend"].selected_groups, ["-20", "-21"])

    async def test_recipient_picker_collapses_aliases_and_unchecking_excludes_the_chat(self):
        await self.create()
        self.bot.update("weekend", groups=["@ads_group", "-20", "https://t.me/+AdsInvite", "-21"],
                        selected_groups=["@ads_group", "-21"], enabled=True)
        key = record_key("weekend")
        picker = await self.click(f"schedule_groups:{key}")
        self.assertIn("Selected: 2 / 2", picker.args[0])
        self.assertEqual(labels(picker)[:2], ["✅ Approved ads (-20)", "✅ Another group (-21)"])
        picker = await self.click(menu_button(picker, "✅ Approved ads (-20)"))
        await self.click(menu_button(picker, "Save selection"))
        self.assertEqual(load_campaigns(self.path)["weekend"].selected_groups, ["-21"])
        await self.text("/sendnow weekend")
        self.send.assert_awaited_once_with("another_peer", "Sale today", formatting_entities=None, parse_mode=None)
        picker = await self.click(f"send_selected:{key}")
        self.assertIn("Selected: 0 / 2", picker.args[0])
        self.assertEqual(labels(picker)[:2], ["Approved ads (-20)", "Another group (-21)"])

    async def test_saving_aliased_recipients_prefers_a_private_link_to_an_invite(self):
        await self.create()
        channel_id = utils.get_peer_id(types.PeerChannel(1234))
        group = Group(channel_id, "Private ads", (), "private_peer")
        invite = "https://t.me/+PrivateInvite"
        private_link = "https://t.me/c/1234/42"
        targets = {invite: group, private_link: group}
        self.scheduler.directory.joined.return_value = {channel_id: group}
        self.scheduler.directory.resolve.side_effect = targets.get
        self.bot.update("weekend", groups=[invite, private_link], enabled=True)

        picker = await self.click(f"schedule_groups:{record_key('weekend')}")
        self.assertIn("Selected: 1 / 1", picker.args[0])
        await self.click(menu_button(picker, "Save selection"))
        del targets[invite]
        await self.text("/sendnow weekend")

        self.assertEqual(load_campaigns(self.path)["weekend"].selected_groups, [private_link])
        self.send.assert_awaited_once_with("private_peer", "Sale today", formatting_entities=None, parse_mode=None)

    async def test_delivery_shows_confirmed_send_separately_from_failures(self):
        await self.create()
        await self.text("/enable weekend")
        await self.text("/sendnow weekend")
        self.send.side_effect = errors.ChatWriteForbiddenError(request=None)
        self.scheduler.clock = lambda: 1120
        with self.assertLogs(level="WARNING"):
            for _ in range(3):
                await self.text("/sendnow weekend")
        overview = (await self.text("/status")).args[0]
        self.assertIn("Last sent: 2 minutes ago (1970-01-01 00:16 UTC) | Sent: 1 | Failed: 3", overview)
        delivery = (await self.text("/next weekend")).args[0]
        self.assertIn("Approved ads (-20)", delivery)
        self.assertIn("Next send: 1970-01-01 02:18 UTC", delivery)
        self.assertIn("Latest result: Failed", delivery)
        self.assertIn("Last error: ChatWriteForbiddenError", delivery)
        self.assertIn("Repeated failures", delivery)
        self.state.flood_until = 1200
        self.scheduler.directory.resolve.reset_mock()
        history = (await self.text("/history weekend")).args[0].splitlines()
        self.assertIn("Group ID -20 | Failed (ChatWriteForbiddenError)", history[1])
        self.assertIn("Group ID -20 | Sent", history[-1])
        self.scheduler.directory.resolve.assert_not_awaited()
        self.bot.lang = "ar"
        self.assertIn("من 2 دقيقة", (await self.text("/status")).args[0])
        self.assertIn("سجل الإرسال", (await self.text("/history weekend")).args[0])

    async def test_recreated_campaign_does_not_inherit_delivery_history_or_totals(self):
        await self.create()
        await self.text("/enable weekend")
        await self.text("/sendnow weekend")
        old_key = load_campaigns(self.path)["weekend"].delivery_key
        await self.text("/delete weekend")
        await self.text("/confirm")
        await self.create()
        self.assertNotEqual(old_key, load_campaigns(self.path)["weekend"].delivery_key)
        self.assertIn("No recorded sends or errors yet.", (await self.text("/history weekend")).args[0])
        self.assertIn("Last sent: No confirmed send | Sent: 0 | Failed: 0", (await self.text("/status")).args[0])
        await self.text("/enable weekend")
        await self.text("/sendnow weekend")
        self.assertIn("Sent: 1 | Failed: 0", (await self.text("/next weekend")).args[0])
        self.assertEqual((await self.text("/history weekend")).args[0].count("Group ID -20"), 1)

    async def test_restricted_account_shows_selected_campaign_delivery_without_lookup(self):
        await self.create()
        await self.text("/enable weekend")
        self.send.side_effect = errors.ChatWriteForbiddenError(request=None)
        with self.assertLogs(level="WARNING"):
            for _ in range(3):
                await self.text("/sendnow weekend")
        self.state.restricted = True
        self.scheduler.directory.resolve.reset_mock()
        delivery = (await self.text("/next weekend")).args[0]
        self.assertIn("Delivery & schedule: weekend", delivery)
        self.assertIn("Telegram restricted the personal account", delivery)
        self.assertIn("Group ID -20", delivery)
        self.assertIn("Next send: Not scheduled | Sent: 0 | Failed: 3", delivery)
        self.assertIn("Repeated failures", delivery)
        self.scheduler.directory.resolve.assert_not_awaited()

    async def test_departed_group_with_known_id_shows_saved_delivery(self):
        await self.create()
        await self.text("/enable weekend")
        await self.text("/sendnow weekend")
        directory = GroupDirectory(self.scheduler.directory.client)
        directory.expires = float("inf")
        self.scheduler.directory = directory
        delivery = (await self.text("/next weekend")).args[0]
        self.assertIn("Group ID -20 — not found among joined groups", delivery)
        self.assertIn("Last sent: just now (1970-01-01 00:16 UTC)", delivery)
        self.assertIn("Next send: Not scheduled | Sent: 1 | Failed: 0", delivery)

    async def test_formatting_entities_survive_capture_storage_and_preview(self):
        entities = [types.MessageEntityBold(offset=0, length=4),
                    types.MessageEntityCustomEmoji(offset=10, length=2, document_id=5901234567890)]
        await self.text("/new")
        await self.text("weekend")
        await self.text("Sale today 🎉", entities=entities)
        for line in ("2h", "@ads_group"):
            await self.text(line)
        campaign = load_campaigns(self.path)["weekend"]
        self.assertEqual(campaign.message, "Sale today 🎉")
        self.assertEqual(campaign.entities, [entity.to_dict() for entity in entities])
        preview = await self.click(f"preview:{record_key('weekend')}")
        prefix = len("Ad text exactly as it will be posted:\n\n".encode("utf-16-le")) // 2
        self.assertEqual(preview.kwargs["formatting_entities"], [
            types.MessageEntityBold(prefix, 4),
            types.MessageEntityCustomEmoji(prefix + 10, 2, 5901234567890),
        ])
        await self.click(f"text:{record_key('weekend')}")
        await self.text("Plain replacement")
        self.assertIsNone(load_campaigns(self.path)["weekend"].entities)

    async def test_preview_falls_back_to_plain_text_when_telegram_rejects_entities(self):
        from telethon import errors
        await self.text("/new")
        await self.text("weekend")
        await self.text("Sale today", entities=[types.MessageEntityBold(0, 4)])
        for line in ("2h", "@ads_group"):
            await self.text(line)
        event = callback(f"preview:{record_key('weekend')}")
        event.respond = AsyncMock(side_effect=[errors.MessageEmptyError(request=None), None])
        await self.bot.on_callback(event)
        self.assertEqual(event.respond.await_count, 2)
        self.assertEqual(event.respond.await_args.kwargs["formatting_entities"][0].length, 4)

    async def test_preview_drops_custom_emoji_but_keeps_bold_then_plain(self):
        from telethon import errors
        await self.text("/new")
        await self.text("weekend")
        await self.text("Sale \U0001F525 today", entities=[types.MessageEntityBold(0, 4),
                        types.MessageEntityCustomEmoji(5, 2, 5901234567890)])
        for line in ("2h", "@ads_group"):
            await self.text(line)
        event = callback(f"preview:{record_key('weekend')}")
        event.respond = AsyncMock(side_effect=[errors.MessageEmptyError(request=None), None])
        await self.bot.on_callback(event)
        kept = event.respond.await_args.kwargs["formatting_entities"]
        self.assertEqual([type(e).__name__ for e in kept], ["MessageEntityBold"])
        event = callback(f"preview:{record_key('weekend')}")
        event.respond = AsyncMock(side_effect=[errors.MessageEmptyError(request=None),
                                               errors.MessageEmptyError(request=None), None])
        await self.bot.on_callback(event)
        self.assertEqual(event.respond.await_count, 3)
        self.assertNotIn("formatting_entities", event.respond.await_args.kwargs)

    async def test_details_view_carries_shifted_entities(self):
        await self.text("/new")
        await self.text("weekend")
        await self.text("Sale today", entities=[types.MessageEntityBold(0, 4)])
        for line in ("2h", "@ads_group"):
            await self.text(line)
        view = self.bot.details(load_campaigns(self.path)["weekend"])
        ents = view.entities
        self.assertEqual(len(ents), 1)
        raw = view.text.encode("utf-16-le")
        start = ents[0]["offset"]
        self.assertEqual(raw[start * 2:(start + 4) * 2].decode("utf-16-le"), "Sale")

    async def test_group_edits_dedupe_and_remove_all_aliases_by_chat(self):
        await self.create()
        await self.text("/addgroup weekend")
        await self.text("-20 -21")
        self.assertEqual(load_campaigns(self.path)["weekend"].groups, ["-20", "-21"])

        with edit_campaigns(self.path) as campaigns:
            campaigns["weekend"] = replace(campaigns["weekend"], groups=["@ads_group", "-20", "-21"])
        await self.text("/removegroup weekend")
        await self.text("@ads_group")
        self.assertEqual(load_campaigns(self.path)["weekend"].groups, ["-21"])

    async def test_add_group_stores_marked_ids_without_touching_other_chats(self):
        await self.create()
        invite = "https://t.me/+AdsInvite"
        untouched = ["https://t.me/another", "-21"]
        for saved, addition in (
            (invite, "-20"),
            (invite, "@ads_group"),
            ("@ads_group", "-20"),
            ("-20", invite),
        ):
            with self.subTest(saved=saved, addition=addition):
                with edit_campaigns(self.path) as campaigns:
                    campaigns["weekend"] = replace(campaigns["weekend"], groups=[saved, *untouched])
                await self.text("/addgroup weekend")
                await self.text(addition)
                self.assertEqual(load_campaigns(self.path)["weekend"].groups, ["-20", *untouched])

    async def test_bare_group_id_cannot_replace_a_resolved_peer_when_it_becomes_ambiguous(self):
        await self.create()
        directory = GroupDirectory(Mock())
        directory.expires = float("inf")
        self.scheduler.directory = directory
        bare = 12345
        marked = utils.get_peer_id(types.PeerChannel(bare))
        channel = Group(marked, "Supergroup", (), types.InputPeerChannel(bare, 1))
        directory.groups[marked] = channel
        with edit_campaigns(self.path) as campaigns:
            campaigns["weekend"] = replace(campaigns["weekend"], groups=[f"https://t.me/c/{bare}/1"])

        await self.text("/addgroup weekend")
        await self.text(str(bare))
        self.assertEqual(load_campaigns(self.path)["weekend"].groups, [str(marked)])

        directory.groups[-bare] = Group(-bare, "Basic group", (), types.InputPeerChat(bare))
        directory.lookups.clear()
        self.assertIsNone(await directory.resolve(str(bare)))
        await self.text("/addgroup weekend")
        await self.text(str(bare))
        self.assertEqual(load_campaigns(self.path)["weekend"].groups, [str(marked), str(bare)])
        self.assertEqual(await directory.resolve(str(marked)), channel)

    async def test_group_picker_callbacks_cannot_edit_a_new_flow(self):
        first = await self.create()
        with edit_campaigns(self.path) as campaigns:
            campaigns["weekday"] = replace(first, name="weekday")
        prompt = await self.text("/addgroup weekend")
        picker = await self.click(button_data(prompt.kwargs["buttons"][0][0]).decode())
        previous_pick = button_data(picker.kwargs["buttons"][1][0]).decode()
        current = await self.text("/addgroup weekday")
        self.assertIn("This menu is outdated", (await self.click(previous_pick)).args[0])
        self.assertEqual(load_campaigns(self.path)["weekday"].groups, ["-20"])
        picker = await self.click(button_data(current.kwargs["buttons"][0][0]).decode())
        await self.click(button_data(picker.kwargs["buttons"][1][0]).decode())
        self.assertEqual(load_campaigns(self.path)["weekday"].groups, ["-20", "-21"])

        prompt = await self.text("/removegroup weekend")
        picker = await self.click(button_data(prompt.kwargs["buttons"][0][0]).decode())
        previous_remove = button_data(picker.kwargs["buttons"][0][0]).decode()
        current = await self.text("/removegroup weekday")
        self.assertIn("This menu is outdated", (await self.click(previous_remove)).args[0])
        self.assertEqual(load_campaigns(self.path)["weekday"].groups, ["-20", "-21"])
        picker = await self.click(button_data(current.kwargs["buttons"][0][0]).decode())
        await self.click(button_data(picker.kwargs["buttons"][0][0]).decode())
        self.assertEqual(load_campaigns(self.path)["weekday"].groups, ["-21"])

    async def test_search_joined_groups_by_title_and_username_when_creating(self):
        for text in ("/new", "weekend", "Sale today", "2h"):
            prompt = await self.text(text)
        search = button_data(prompt.kwargs["buttons"][1][0]).decode()
        self.assertIn("outdated", (await self.click(search, sender=200)).args[0])
        self.assertIn("Type a keyword", (await self.click(search)).args[0])
        results = await self.text("APPROVED")
        self.assertIn("Approved ads", labels(results)[0])
        self.assertFalse(any("Another group" in label for label in labels(results)))
        results = await self.click(button_data(results.kwargs["buttons"][0][0]).decode())
        self.assertTrue(labels(results)[0].startswith("✅"))
        await self.click(search)
        missing = await self.text("nonexistent")
        self.assertIn("No joined groups match", missing.args[0])
        await self.click(search)
        results = await self.text("@ANOTHER")
        self.assertIn("Another group", labels(results)[0])
        results = await self.click(button_data(results.kwargs["buttons"][0][0]).decode())
        save = next(button_data(item).decode() for row in results.kwargs["buttons"] for item in row
                    if button_data(item).startswith(b"save_groups"))
        await self.click(save)
        self.assertEqual(load_campaigns(self.path)["weekend"].groups, ["-20", "-21"])
        self.send.assert_not_awaited()

    async def test_search_when_adding_a_group_can_clear_filter_and_select_a_match(self):
        await self.create()
        prompt = await self.text("/addgroup weekend")
        search = button_data(prompt.kwargs["buttons"][1][0]).decode()
        await self.click(search)
        missing = await self.text("nonexistent")
        show_all = button_data(missing.kwargs["buttons"][-1][1]).decode()
        self.assertIn("Approved ads", labels(await self.click(show_all))[0])
        await self.click(search)
        results = await self.text("another")
        await self.click(button_data(results.kwargs["buttons"][0][0]).decode())
        self.assertEqual(load_campaigns(self.path)["weekend"].groups, ["-20", "-21"])
        self.send.assert_not_awaited()

    async def test_runner_registers_and_disconnects_optional_control_client(self):
        client = SimpleNamespace(
            start=AsyncMock(), disconnected=asyncio.get_running_loop().create_future(),
            disconnect=AsyncMock(), add_event_handler=Mock(),
        )
        scheduler = SimpleNamespace(state=self.state, dispatch=AsyncMock(side_effect=asyncio.CancelledError))
        args = SimpleNamespace(data_dir=self.data_dir)
        with patch("adbot.__main__.make_client", return_value=client) as factory:
            with self.assertRaises(asyncio.CancelledError):
                await run_scheduler(args, scheduler, self.path, ("test-token", frozenset({100})))
            factory.assert_called_once_with(self.data_dir, bot=True)
            client.start.assert_awaited_once_with(bot_token="test-token")
            client.disconnect.assert_awaited_once()
            self.assertEqual(client.add_event_handler.call_count, 2)
            factory.reset_mock()
            with self.assertRaises(asyncio.CancelledError):
                await run_scheduler(args, scheduler, self.path, None)
            factory.assert_not_called()

    def test_bot_configuration_requires_owner_ids_only_when_token_is_present(self):
        with patch.dict("os.environ", {}, clear=True):
            self.assertIsNone(control_settings(self.data_dir))
        with patch.dict("os.environ", {"BOT_TOKEN": "test-token", "OWNER_ID": "100, 200"}, clear=True):
            self.assertEqual(control_settings(self.data_dir), ("test-token", frozenset({100, 200})))
        with patch.dict("os.environ", {"BOT_TOKEN": "test-token"}, clear=True):
            with self.assertRaisesRegex(ValueError, "OWNER_ID"):
                control_settings(self.data_dir)


ARABIC = __import__("re").compile("[\u0600-\u06ff]")


def labels(response):
    buttons = response.kwargs.get("buttons")
    if isinstance(buttons, types.ReplyKeyboardMarkup):
        return [item.text for row in buttons.rows for item in row.buttons]
    return [item.text for row in buttons or [] for item in row]

def menu_button(response, label):
    return next(button_data(item).decode() for row in response.kwargs["buttons"] for item in row if item.text == label)


class ArabicAndPauseTests(unittest.IsolatedAsyncioTestCase):
    text = ControlTests.text
    click = ControlTests.click
    create = ControlTests.create

    def setUp(self):
        ControlTests.setUp(self)
        self.bot = ControlBot(self.path, self.scheduler, asyncio.Lock(), frozenset({100, 200}), lang="ar")

    async def test_scheduled_group_menu_controls_are_arabic(self):
        await self.create()
        picker = await self.click(f"schedule_groups:{record_key('weekend')}")
        self.assertIn("اختيار الكل", labels(picker))
        self.assertIn("مسح الاختيارات", labels(picker))
        self.assertIn("حفظ الاختيارات", labels(picker))
        self.assertIn("القائمة", labels(picker))

    async def test_screens_and_buttons_are_arabic(self):
        await self.create()
        key = record_key("weekend")
        screens = [await self.text("/start"), await self.text("/help"), await self.text("/list"),
                   await self.text("/status"), await self.click(f"view:{key}"),
                   await self.click(f"preview:{key}"), await self.click(f"next:{key}"),
                   await self.click(f"delete:{key}"), await self.text("/addgroup weekend"),
                   await self.click("resume"), await self.text("/pause")]
        for response in screens:
            with self.subTest(text=response.args[0][:30]):
                self.assertRegex(response.args[0], ARABIC)
                for label in labels(response):
                    self.assertRegex(label, ARABIC)
        self.assertIn("Sale today", (await self.click(f"preview:{key}")).args[0])
        self.assertRegex((await self.text("/sendnow weekend")).args[0], ARABIC)

    async def test_pause_blocks_all_sending_until_confirmed_resume(self):
        await self.create()
        await self.text("/enable weekend")
        await self.text("/pause")
        self.assertTrue(self.state.paused)
        self.assertTrue(Schedule(self.data_dir / "schedule.json").paused)
        self.assertFalse(await self.scheduler.dispatch(list(load_campaigns(self.path).values())))
        await self.text("/sendnow weekend")
        self.send.assert_not_awaited()
        asked = await self.text("/resume")
        self.assertTrue(self.state.paused)
        self.assertIn("resume_yes:", button_data(asked.kwargs["buttons"][0][0]).decode())
        self.assertRegex((await self.click("resume_yes:forged")).args[0], ARABIC)
        self.assertTrue(self.state.paused)
        await self.click(button_data(asked.kwargs["buttons"][0][0]).decode())
        self.assertFalse(self.state.paused)
        await self.text("/sendnow weekend")
        self.send.assert_awaited_once()

    async def test_group_picker_toggles_and_marks_selection(self):
        await self.text("/new")
        for line in ("weekend", "Sale today", "2h"):
            prompt = await self.text(line)
        picker = await self.click(button_data(prompt.kwargs["buttons"][0][0]).decode())
        pick = button_data(picker.kwargs["buttons"][0][0]).decode()
        picked = await self.click(pick)
        picker = await self.click(button_data(picked.kwargs["buttons"][1][0]).decode())
        self.assertTrue(labels(picker)[0].startswith("✅"))
        await self.click(pick)
        self.assertEqual(self.bot.flows[100].groups, [])

    def test_english_stays_default_and_paused_state_is_validated(self):
        self.assertEqual(ControlBot(self.path, self.scheduler, asyncio.Lock(), frozenset({1})).lang, "en")
        (self.data_dir / "schedule.json").write_text('{"attempts":{},"slow_until":{},"flood_until":0,"paused":"yes"}')
        with self.assertRaises(ValueError):
            Schedule(self.data_dir / "schedule.json")


class FailClosedTests(unittest.IsolatedAsyncioTestCase):
    text = ControlTests.text
    click = ControlTests.click
    create = ControlTests.create

    def setUp(self):
        ControlTests.setUp(self)
        self.bot = ControlBot(self.path, self.scheduler, asyncio.Lock(), frozenset({100, 200}), lang="ar")

    async def test_old_resume_button_cannot_resume_after_a_new_pause(self):
        await self.text("/pause")
        old = button_data((await self.text("/resume")).kwargs["buttons"][0][0]).decode()
        await self.text("/pause")
        await self.click(old)
        self.assertTrue(self.state.paused)
        new = button_data((await self.text("/resume")).kwargs["buttons"][0][0]).decode()
        await self.click(new)
        self.assertFalse(self.state.paused)
        await self.click(new)
        self.assertFalse(self.state.paused)

    async def test_pause_survives_restart_and_other_owners_cannot_bypass_it(self):
        await self.create()
        await self.text("/enable weekend")
        await self.text("/pause", sender=200)
        restarted = Scheduler(self.scheduler.directory, Schedule(self.data_dir / "schedule.json"),
                              clock=lambda: 1000, pause=AsyncMock())
        self.assertFalse(await restarted.dispatch(list(load_campaigns(self.path).values())))
        with self.assertRaises(ValueError):
            await restarted.dispatch(list(load_campaigns(self.path).values()), force=True)
        self.send.assert_not_awaited()

    async def test_only_selected_groups_are_saved(self):
        await self.text("/new")
        for line in ("weekend", "Sale today", "2h"):
            prompt = await self.text(line)
        picker = await self.click(button_data(prompt.kwargs["buttons"][0][0]).decode())
        by_label = {item.text: button_data(item).decode() for row in picker.kwargs["buttons"] for item in row}
        first = next(data for label, data in by_label.items() if "(-20)" in label)
        picked = await self.click(first)
        save = next(button_data(item).decode() for row in picked.kwargs["buttons"] for item in row
                    if button_data(item).startswith(b"save_groups"))
        await self.click(save)
        campaign = load_campaigns(self.path)["weekend"]
        self.assertEqual(campaign.groups, ["-20"])
        self.assertFalse(campaign.enabled)
        self.send.assert_not_awaited()

    async def test_corrupt_schedule_state_refuses_to_start(self):
        (self.data_dir / "schedule.json").write_text("{")
        with self.assertRaises(ValueError):
            Schedule(self.data_dir / "schedule.json")
