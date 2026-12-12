import asyncio
import logging
import math
import re
from pathlib import Path
from time import time

from telethon import errors

from .config import Campaign, deserialize_entities, parse_interval, read_json, write_json
from .telegram import FLOOD_WAITS, GroupDirectory


log = logging.getLogger(__name__)
BETWEEN_GROUPS = 2
POLL_INTERVAL = 5
ACCOUNT_RESTRICTIONS = (errors.PeerFloodError, errors.UserBannedInChannelError)
HISTORY_LIMIT = 20
FAILURE_WARNING_THRESHOLD = 3


def timestamp(value) -> bool:
    return type(value) in (int, float) and 0 <= value <= 1e100 and math.isfinite(value)


def error_code(value) -> bool:
    return value is None or (isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_]{1,80}", value) is not None)


def delivery_record(value) -> bool:
    return (
        isinstance(value, dict)
        and timestamp(value["last_at"])
        and (value["last_sent"] is None or timestamp(value["last_sent"]))
        and isinstance(value["ok"], bool)
        and error_code(value["last_error"])
        and all(type(value[key]) is int and value[key] >= 0 for key in ("sent", "failed", "streak"))
    )


def history_event(value) -> bool:
    return (
        isinstance(value, dict)
        and re.fullmatch(r"-?[0-9]{1,19}", value["group"]) is not None
        and timestamp(value["at"])
        and error_code(value["error"])
    )


class Schedule:
    def __init__(self, path: Path):
        self.path = path
        data = read_json(path, {"attempts": {}, "slow_until": {}, "flood_until": 0})
        try:
            self.attempts: dict[str, dict[str, float]] = data["attempts"]
            self.slow_until: dict[str, float] = data["slow_until"]
            self.flood_until: float = data["flood_until"]
            self.restricted = data.get("restricted", False)
            self.paused = data.get("paused", False)
            self.deliveries = data.get("deliveries", {})
            self.history = data.get("history", {})
            valid = (
                isinstance(self.restricted, bool)
                and isinstance(self.paused, bool)
                and timestamp(self.flood_until)
                and isinstance(self.slow_until, dict)
                and all(timestamp(value) for value in self.slow_until.values())
                and isinstance(self.attempts, dict)
                and all(
                    isinstance(groups, dict) and all(timestamp(value) for value in groups.values())
                    for groups in self.attempts.values()
                )
                and isinstance(self.deliveries, dict)
                and all(
                    isinstance(groups, dict) and all(delivery_record(value) for value in groups.values())
                    for groups in self.deliveries.values()
                )
                and isinstance(self.history, dict)
                and all(
                    isinstance(events, list) and len(events) <= HISTORY_LIMIT and all(history_event(event) for event in events)
                    for events in self.history.values()
                )
            )
        except (KeyError, TypeError) as exc:
            raise ValueError("invalid schedule.json; refusing to send without schedule state") from exc
        if not valid:
            raise ValueError("invalid schedule.json; refusing to send without schedule state")

    def save(self) -> None:
        write_json(self.path, {
            "attempts": self.attempts,
            "slow_until": self.slow_until,
            "flood_until": self.flood_until,
            "restricted": self.restricted,
            "paused": self.paused,
            "deliveries": self.deliveries,
            "history": self.history,
        })

    def record_result(self, campaign: str, group: str, now: float, error=None) -> None:
        result = self.deliveries.setdefault(campaign, {}).setdefault(group, {
            "last_sent": None, "last_error": None, "sent": 0, "failed": 0, "streak": 0,
        })
        code = type(error).__name__ if error is not None else None
        result.update(last_at=now, ok=error is None)
        if error is None:
            result.update(last_sent=now, sent=result["sent"] + 1, streak=0)
        else:
            result["last_error"] = code
            result["failed"] += 1
            if not isinstance(error, (*FLOOD_WAITS, errors.SlowModeWaitError, errors.PeerFloodError, errors.UnauthorizedError)):
                result["streak"] += 1
        events = self.history.setdefault(campaign, [])
        events.append({"group": group, "at": now, "error": code})
        del events[:-HISTORY_LIMIT]

    def next_due(self, campaign: Campaign, group: str, force: bool = False) -> float:
        previous = self.attempts.get(campaign.name, {}).get(group)
        scheduled = 0 if force or previous is None else previous + parse_interval(campaign.interval)
        return max(scheduled, self.flood_until, self.slow_until.get(group, 0))

    def is_due(self, campaign: Campaign, group: str, now: float, force: bool = False) -> bool:
        return now >= self.next_due(campaign, group, force)


class Scheduler:
    def __init__(self, directory: GroupDirectory, state: Schedule, clock=time, pause=asyncio.sleep):
        self.directory = directory
        self.state = state
        self.clock = clock
        self.pause = pause
        self.unresolved = set()
        self.oversized_campaigns: set[str] = set()

    def flood_wait(self, seconds: int) -> None:
        self.state.flood_until = self.clock() + max(seconds, 1)
        self.state.save()
        log.warning("Telegram flood wait: pausing all sends for %d seconds", max(seconds, 1))

    def restrict_sending(self) -> None:
        self.state.restricted = True
        self.state.save()

    async def dispatch(self, campaigns: list[Campaign], *, force: bool = False) -> bool:
        if self.state.restricted:
            raise ValueError("sending is paused; review the account restriction before resuming")
        if self.state.paused:
            if force:
                raise ValueError("Sending is paused. Resume it before sending.")
            return False
        complete = True
        if self.clock() < self.state.flood_until:
            if force:
                log.warning("Cannot send during an active Telegram flood wait")
            return False
        self.oversized_campaigns.intersection_update(campaign.name for campaign in campaigns if campaign.enabled)
        for campaign in campaigns:
            if not campaign.enabled:
                continue
            if reason := campaign.message_length_error():
                if force or campaign.name not in self.oversized_campaigns:
                    log.error("Skipping %s", reason)
                    self.oversized_campaigns.add(campaign.name)
                complete = False
                continue
            self.oversized_campaigns.discard(campaign.name)
            seen = set()
            for index, target in enumerate(campaign.recipients, start=1):
                reference = (campaign.name, index, target)
                try:
                    group = await self.directory.resolve(target)
                except FLOOD_WAITS as exc:
                    self.flood_wait(exc.seconds)
                    return False
                except errors.UserBannedInChannelError as exc:
                    log.warning("Telegram refused lookup of group %d for %s (%s); skipping that group only", index, campaign.name, type(exc).__name__)
                    complete = False
                    continue
                except errors.PeerFloodError as exc:
                    log.error("Telegram %s during lookup of group %d for %s; pausing all sending", type(exc).__name__, index, campaign.name)
                    self.restrict_sending()
                    raise
                except errors.UnauthorizedError:
                    raise
                except (errors.RPCError, OSError) as exc:
                    log.warning("Could not look up group %d for %s (%s)", index, campaign.name, type(exc).__name__)
                    complete = False
                    continue
                if group is None:
                    if reference not in self.unresolved:
                        log.warning("Campaign %s: group %d not found among joined groups", campaign.name, index)
                        self.unresolved.add(reference)
                    complete = False
                    continue
                self.unresolved.discard(reference)
                if group.id in seen:
                    continue
                seen.add(group.id)
                key = str(group.id)
                if not self.state.is_due(campaign, key, self.clock(), force):
                    if force:
                        log.warning("Campaign %s: group %s is in slow mode", campaign.name, key)
                        complete = False
                    continue
                attempts = self.state.attempts.setdefault(campaign.name, {})
                previous = attempts.get(key)
                attempts[key] = self.clock()
                self.state.save()
                try:
                    await self.directory.client.send_message(
                        group.peer, campaign.message,
                        formatting_entities=deserialize_entities(campaign.entities),
                        parse_mode=None,
                    )
                except (errors.RPCError, OSError) as exc:
                    self.state.record_result(campaign.delivery_key, key, self.clock(), exc)
                    if isinstance(exc, (*FLOOD_WAITS, errors.SlowModeWaitError)):
                        if previous is None:
                            del attempts[key]
                        else:
                            attempts[key] = previous
                        if isinstance(exc, FLOOD_WAITS):
                            self.flood_wait(exc.seconds)
                            return False
                        self.state.slow_until[key] = self.clock() + max(exc.seconds, 1)
                        log.warning("Group %s is in slow mode for %d seconds", key, max(exc.seconds, 1))
                    elif isinstance(exc, errors.ChatWriteForbiddenError):
                        log.warning("Telegram forbids writing to group %s; skipping %s this interval", key, campaign.name)
                    elif isinstance(exc, errors.UserBannedInChannelError):
                        self.state.slow_until[key] = self.clock() + 86400
                        log.warning("Telegram refused send to group %s (%s); skipping that group for 24h, other groups continue", key, type(exc).__name__)
                    elif isinstance(exc, errors.PeerFloodError):
                        log.error("Telegram %s sending to group %s; pausing all sending", type(exc).__name__, key)
                        self.restrict_sending()
                        raise
                    elif isinstance(exc, errors.UnauthorizedError):
                        self.state.save()
                        raise
                    else:
                        log.warning("Could not send %s to group %s (%s)", campaign.name, key, type(exc).__name__)
                    complete = False
                else:
                    self.state.record_result(campaign.delivery_key, key, self.clock())
                    log.info("Sent %s to group %s", campaign.name, key)
                self.state.save()
                await self.pause(BETWEEN_GROUPS)
        return complete
