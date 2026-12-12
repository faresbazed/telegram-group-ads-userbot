import json
import re
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

from filelock import FileLock
from telethon.tl import types as tl


INTERVAL_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
MAX_MESSAGE_LENGTH = 4096
GROUP_LINK = re.compile(r"(?:https?://)?t\.me/(.+)", re.IGNORECASE)
USERNAME = re.compile(r"[a-zA-Z0-9_]+")
INVITE = re.compile(r"(?:\+|joinchat/)([a-zA-Z0-9_-]+)")
MESSAGE_PATH = re.compile(r"[1-9][0-9]*(?:/[1-9][0-9]*)?")
PRIVATE_LINK = re.compile(rf"c/([1-9][0-9]*)(?:/{MESSAGE_PATH.pattern})?")


def parse_interval(value: str) -> int:
    if not isinstance(value, str):
        raise ValueError("interval must look like 30m, 2h or 1d")
    match = re.fullmatch(r"([1-9][0-9]{0,8})([smhd])", value.strip().lower())
    if not match:
        raise ValueError("interval must be a positive whole number (up to nine digits) with s, m, h or d")
    return int(match[1]) * INTERVAL_UNITS[match[2]]


def group_ref(value: str) -> tuple[str, str]:
    if not isinstance(value, str):
        raise ValueError("group must be an ID, @username or t.me link")
    value = value.strip()
    if re.fullmatch(r"-?[1-9][0-9]{0,18}", value):
        return "id", value
    if value.startswith("@") and USERNAME.fullmatch(value[1:]):
        return "username", value[1:].lower()
    link = GROUP_LINK.fullmatch(value)
    if link:
        path = link[1].split("?", 1)[0].rstrip("/")
        if invite := INVITE.fullmatch(path):
            return "invite", invite[1]
        if private := PRIVATE_LINK.fullmatch(path):
            return "channel_id", private[1]
        username, sep, message_path = path.partition("/")
        if USERNAME.fullmatch(username) and (not sep or MESSAGE_PATH.fullmatch(message_path)):
            return "username", username.lower()
    raise ValueError("group must be an ID, @username or t.me link")


def validate_campaign_name(name: str) -> None:
    if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", name):
        raise ValueError("campaign name must have 1–64 letters, digits, underscores or hyphens")


def serialize_entities(entities) -> list[dict] | None:
    """Serialize Telethon message entities (bold, spoiler, custom emoji...) to JSON-safe dicts."""
    result = []
    for entity in entities or []:
        to_dict = getattr(entity, "to_dict", None)
        if to_dict is None:
            continue
        item = to_dict()
        if isinstance(item, dict) and isinstance(item.get("_"), str):
            result.append(item)
    return result or None


def deserialize_entities(data) -> list | None:
    """Rebuild Telethon message entities from their stored dicts, skipping anything unrecognized."""
    entities = []
    for item in data or []:
        if not isinstance(item, dict):
            continue
        name = item.get("_")
        cls = getattr(tl, name, None) if isinstance(name, str) and name.startswith("MessageEntity") else None
        if cls is None:
            continue
        try:
            entities.append(cls(**{key: value for key, value in item.items() if key != "_"}))
        except (TypeError, ValueError):
            continue
    return entities or None


def shift_entities(data, prefix: str) -> list[dict] | None:
    """Move stored entities right by the length of prefix. Telegram offsets count UTF-16 code units."""
    if not data:
        return None
    offset = len(prefix.encode("utf-16-le")) // 2
    return [{**item, "offset": item["offset"] + offset} for item in data]


@dataclass(frozen=True)
class Campaign:
    name: str
    message: str
    groups: list[str]
    interval: str
    enabled: bool = True
    entities: list[dict] | None = None
    delivery_id: str | None = None
    selected_groups: list[str] | None = None

    def __post_init__(self) -> None:
        validate_campaign_name(self.name)
        if not isinstance(self.message, str) or not self.message.strip():
            raise ValueError("campaign message must not be blank")
        if not isinstance(self.groups, list) or not self.groups:
            raise ValueError("campaign must have at least one group")
        for group in self.groups:
            group_ref(group)
        if self.selected_groups is not None and not (
            isinstance(self.selected_groups, list)
            and self.selected_groups
            and all(group in self.groups for group in self.selected_groups)
        ):
            raise ValueError("selected groups must be a nonempty subset of the campaign's groups")
        parse_interval(self.interval)
        if not isinstance(self.enabled, bool):
            raise ValueError("campaign enabled must be true or false")
        if self.delivery_id is not None and not (
            isinstance(self.delivery_id, str) and re.fullmatch(r"[0-9a-f]{32}", self.delivery_id)
        ):
            raise ValueError("invalid campaign delivery ID")
        if self.entities is not None:
            valid = isinstance(self.entities, list) and all(
                isinstance(item, dict)
                and isinstance(item.get("_"), str)
                and isinstance(item.get("offset"), int)
                and isinstance(item.get("length"), int)
                and item["offset"] >= 0
                and item["length"] > 0
                for item in self.entities
            )
            if not valid:
                raise ValueError("campaign entities must be serialized Telegram message entities")

    @classmethod
    def new(cls, name: str, message: str, groups: list[str], interval: str,
            enabled: bool = True, entities: list[dict] | None = None) -> "Campaign":
        return cls(name, message, groups, interval, enabled, entities, delivery_id=uuid4().hex)

    @property
    def delivery_key(self) -> str:
        return self.name if self.delivery_id is None else f"{self.name}:{self.delivery_id}"

    @property
    def recipients(self) -> list[str]:
        return self.groups if self.selected_groups is None else self.selected_groups

    def message_length_error(self) -> str | None:
        if len(self.message) > MAX_MESSAGE_LENGTH:
            return f"campaign {self.name}: message exceeds Telegram's {MAX_MESSAGE_LENGTH}-character limit"
        return None


def read_json(path: Path, default):
    try:
        with path.open(encoding="utf-8") as source:
            return json.load(source)
    except FileNotFoundError:
        return default
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"invalid JSON in {path.name}") from exc


def write_json(path: Path, value) -> None:
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, suffix=".tmp", delete=False) as target:
        temporary = Path(target.name)
        try:
            json.dump(value, target, ensure_ascii=False, indent=2)
            target.write("\n")
            target.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def load_campaigns(path: Path) -> dict[str, Campaign]:
    data = read_json(path, [])
    if not isinstance(data, list):
        raise ValueError("campaigns.json must contain a list of campaigns")
    campaigns = {}
    for entry in data:
        try:
            campaign = Campaign(**entry)
        except TypeError as exc:
            raise ValueError("invalid campaign fields in campaigns.json") from exc
        if campaign.name in campaigns:
            raise ValueError(f"duplicate campaign name: {campaign.name}")
        campaigns[campaign.name] = campaign
    return campaigns


def save_campaigns(path: Path, campaigns: dict[str, Campaign]) -> None:
    write_json(path, [asdict(campaign) for campaign in campaigns.values()])


def find_campaign(campaigns: dict[str, Campaign], name: str) -> Campaign:
    try:
        return campaigns[name]
    except KeyError:
        raise ValueError(f"unknown campaign: {name}") from None


@contextmanager
def edit_campaigns(path: Path, *, timeout: int = 5):
    with FileLock(path.with_suffix(".lock"), timeout=timeout, mode=0o600):
        campaigns = load_campaigns(path)
        yield campaigns
        save_campaigns(path, campaigns)
