import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import aiohttp
import discord
from discord import app_commands
from discord.ext import tasks
from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("ps2_status_bot")

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"

DEFAULT_CONFIG: dict[str, Any] = {
    "update_interval_minutes": 30,
    "api_timeout_seconds": 10,
    "show_warnings": True,
    "embed_color": "#00A8FF",
    "footer_text": "Auto-updates every {minutes} min • DBG Census & Fisu",
}

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
RAW_SERVICE_ID = os.getenv("CENSUS_SERVICE_ID", "s:example").strip()
CENSUS_SERVICE_ID = (
    RAW_SERVICE_ID if RAW_SERVICE_ID.startswith("s:") else f"s:{RAW_SERVICE_ID}"
)
CHANNEL_ID = int(os.getenv("CHANNEL_ID", "0"))
WORLD_ID = os.getenv("WORLD_ID", "10").strip()

CENSUS_BASE_URL = f"https://census.daybreakgames.com/{CENSUS_SERVICE_ID}/get/ps2:v2"
FISU_POP_URL = f"https://ps2.fisu.pw/api/population/?world={WORLD_ID}"

ZONES: dict[str, str] = {
    "2": "Indar",
    "4": "Hossin",
    "6": "Amerish",
    "8": "Esamir",
    "344": "Oshur",
}
ZONE_IDS_PARAM = ",".join(ZONES.keys())

WORLD_FALLBACK_NAMES: dict[str, str] = {
    "1": "Osprey (Connery)",
    "10": "Wainwright (Miller)",
    "13": "Cobalt",
    "17": "Emerald",
    "19": "Jaeger",
    "24": "Apex",
    "25": "Briggs",
    "40": "SolTech",
    "1000": "Genudine",
    "2000": "Ceres",
}

STATE_PRIORITY: dict[str, int] = {
    "Alert": 0,
    "Unstable Alert": 1,
    "Stable": 2,
    "Unstable": 3,
    "Locked": 4,
    "Unknown": 5,
}

STATE_BADGES: dict[str, str] = {
    "Alert": "🚨 Alert",
    "Unstable Alert": "🚨 Unstable Alert",
    "Stable": "🟢 Stable",
    "Unstable": "🟡 Unstable",
    "Locked": "🔒 Locked",
    "Unknown": "⚪ Unknown",
}


@dataclass
class BotConfig:
    update_interval_minutes: int = 30
    api_timeout_seconds: int = 10
    show_warnings: bool = True
    embed_color: discord.Color = field(
        default_factory=lambda: discord.Color(0x00A8FF)
    )
    footer_text: str = "Auto-updates every {minutes} min • DBG Census & Fisu"


def _parse_hex_color(value: Any, fallback: int = 0x00A8FF) -> discord.Color:
    if isinstance(value, int) and 0 <= value <= 0xFFFFFF:
        return discord.Color(value)
    if isinstance(value, str):
        cleaned = value.strip().lstrip("#")
        if len(cleaned) == 6:
            try:
                return discord.Color(int(cleaned, 16))
            except ValueError:
                pass
    logger.warning(
        "Invalid embed_color %r in config.json; falling back to #%06X",
        value,
        fallback,
    )
    return discord.Color(fallback)


def load_config(path: Path = CONFIG_PATH) -> BotConfig:
    raw: dict[str, Any] = dict(DEFAULT_CONFIG)
    if path.exists():
        try:
            with path.open("r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                raw.update(loaded)
            else:
                logger.warning("config.json must contain a JSON object; using defaults.")
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Failed to load %s (%s); using defaults.", path, exc)
    else:
        logger.warning("%s not found; using default configuration.", path)

    interval = _safe_int(
        raw.get("update_interval_minutes"),
        DEFAULT_CONFIG["update_interval_minutes"],
    )
    if interval < 1:
        logger.warning("update_interval_minutes must be >= 1; falling back to default.")
        interval = DEFAULT_CONFIG["update_interval_minutes"]

    timeout = _safe_int(
        raw.get("api_timeout_seconds"),
        DEFAULT_CONFIG["api_timeout_seconds"],
    )
    if timeout < 1:
        logger.warning("api_timeout_seconds must be >= 1; falling back to default.")
        timeout = DEFAULT_CONFIG["api_timeout_seconds"]

    show_warnings = bool(raw.get("show_warnings", DEFAULT_CONFIG["show_warnings"]))
    embed_color = _parse_hex_color(raw.get("embed_color", DEFAULT_CONFIG["embed_color"]))

    footer_raw = raw.get("footer_text", DEFAULT_CONFIG["footer_text"])
    footer_text = (
        footer_raw
        if isinstance(footer_raw, str) and footer_raw.strip()
        else DEFAULT_CONFIG["footer_text"]
    )

    cfg = BotConfig(
        update_interval_minutes=interval,
        api_timeout_seconds=timeout,
        show_warnings=show_warnings,
        embed_color=embed_color,
        footer_text=footer_text,
    )
    logger.info(
        "Loaded config: interval=%d min, timeout=%ds, show_warnings=%s, color=%s",
        cfg.update_interval_minutes,
        cfg.api_timeout_seconds,
        cfg.show_warnings,
        cfg.embed_color,
    )
    return cfg


@dataclass
class AlertInfo:
    event_id: str
    name: str
    description: str
    start_ts: int
    end_ts: int
    event_type: str = ""


@dataclass
class ContinentStatus:
    zone_id: str
    name: str
    state: str = "Unknown"
    vs_pct: float = 0.0
    nc_pct: float = 0.0
    tr_pct: float = 0.0
    neutral_pct: float = 0.0
    locked_by: Optional[str] = None
    alerts: list[AlertInfo] = field(default_factory=list)


@dataclass
class PopulationStatus:
    vs: int = 0
    nc: int = 0
    tr: int = 0
    nso: int = 0
    unknown: int = 0
    total: int = 0
    available: bool = False


@dataclass
class ServerSnapshot:
    world_id: str
    server_name: str
    server_online: bool
    continents: list[ContinentStatus]
    population: PopulationStatus
    warnings: list[str] = field(default_factory=list)


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _normalize_zone_id(raw_zone_id: Any) -> str:
    zone_str = str(raw_zone_id or "").strip()
    if zone_str in ZONES:
        return zone_str
    numeric = _safe_int(zone_str, -1)
    if numeric > 0:
        base_id = str(numeric & 0xFFFF)
        if base_id in ZONES:
            return base_id
    return zone_str


async def fetch_json(
    session: aiohttp.ClientSession, url: str, name: str
) -> Optional[dict[str, Any]]:
    try:
        async with session.get(url) as resp:
            if resp.status != 200:
                logger.warning("%s returned HTTP %s", name, resp.status)
                return None
            return await resp.json(content_type=None)
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
        logger.warning("Failed to fetch %s: %s", name, exc)
        return None


def parse_population(fisu_data: Optional[dict[str, Any]]) -> PopulationStatus:
    if not fisu_data:
        return PopulationStatus(available=False)
    results = fisu_data.get("result")
    if not isinstance(results, list) or not results:
        return PopulationStatus(available=False)

    entry = results[0]
    vs = _safe_int(entry.get("vs"))
    nc = _safe_int(entry.get("nc"))
    tr = _safe_int(entry.get("tr"))
    nso = _safe_int(entry.get("ns"))
    unknown = _safe_int(entry.get("unknown"))
    total = vs + nc + tr + nso + unknown

    return PopulationStatus(
        vs=vs,
        nc=nc,
        tr=tr,
        nso=nso,
        unknown=unknown,
        total=total,
        available=True,
    )


def parse_continents_and_alerts(
    map_data: Optional[dict[str, Any]],
    events_data: Optional[dict[str, Any]],
    now_ts: int,
) -> tuple[list[ContinentStatus], list[str]]:
    warnings: list[str] = []
    continents: dict[str, ContinentStatus] = {
        zid: ContinentStatus(zone_id=zid, name=zname)
        for zid, zname in ZONES.items()
    }

    map_list = (map_data or {}).get("map_list", [])
    if not map_list or (map_data and "error" in map_data):
        warnings.append("Census Map API temporarily unavailable.")
    else:
        for entry in map_list:
            zid = _normalize_zone_id(entry.get("ZoneId"))
            if zid not in continents:
                continue

            rows = entry.get("Regions", {}).get("Row", [])
            if not rows:
                continue

            faction_ids: list[str] = []
            vs_ter = nc_ter = tr_ter = no_ter = 0
            for row in rows:
                fid = str(row.get("RowData", {}).get("FactionId", "0"))
                faction_ids.append(fid)
                if fid == "1":
                    vs_ter += 1
                elif fid == "2":
                    nc_ter += 1
                elif fid == "3":
                    tr_ter += 1
                else:
                    no_ter += 1

            total_ter = len(rows)
            cont = continents[zid]
            cont.vs_pct = round((vs_ter / total_ter) * 100, 1)
            cont.nc_pct = round((nc_ter / total_ter) * 100, 1)
            cont.tr_pct = round((tr_ter / total_ter) * 100, 1)
            cont.neutral_pct = round((no_ter / total_ter) * 100, 1)

            unique_factions = set(faction_ids)
            if len(unique_factions) <= 2:
                cont.state = "Locked"
                dominant = max(
                    (("VS", vs_ter), ("NC", nc_ter), ("TR", tr_ter)),
                    key=lambda item: item[1],
                )
                if dominant[1] > 0:
                    cont.locked_by = dominant[0]
            elif no_ter > 2:
                cont.state = "Unstable"
            else:
                cont.state = "Stable"

    event_list = (events_data or {}).get("world_event_list", [])
    if events_data is None or "error" in (events_data or {}):
        warnings.append("Census Metagame Events API temporarily unavailable.")
    else:
        ended_instances: set[str] = set()
        for ev in event_list:
            state_name = str(ev.get("metagame_event_state_name", "")).lower()
            state_id = str(ev.get("metagame_event_state", ""))
            inst_id = str(ev.get("instance_id", ""))
            if inst_id and (state_name == "ended" or state_id == "138"):
                ended_instances.add(inst_id)

        seen_instances: set[str] = set()
        for ev in event_list:
            state_name = str(ev.get("metagame_event_state_name", "")).lower()
            state_id = str(ev.get("metagame_event_state", ""))
            if state_name != "started" and state_id != "135":
                continue

            inst_id = str(ev.get("instance_id", ""))
            if inst_id and (inst_id in ended_instances or inst_id in seen_instances):
                continue

            zid = _normalize_zone_id(ev.get("zone_id"))
            if zid not in continents:
                continue

            cont = continents[zid]
            if cont.state == "Locked":
                continue

            meta = ev.get("metagame_event") or {}
            default_dur = 45 if cont.state == "Unstable" else 90
            duration_min = _safe_int(meta.get("duration_minutes"), default_dur)
            if duration_min <= 0:
                duration_min = default_dur

            start_ts = _safe_int(ev.get("timestamp"))
            if start_ts <= 0:
                continue
            end_ts = start_ts + duration_min * 60
            if end_ts <= now_ts:
                continue

            if inst_id:
                seen_instances.add(inst_id)

            alert_name = (
                meta.get("name", {}).get("en")
                if isinstance(meta.get("name"), dict)
                else None
            ) or f"Alert #{ev.get('metagame_event_id', '?')}"
            alert_desc = (
                meta.get("description", {}).get("en")
                if isinstance(meta.get("description"), dict)
                else ""
            ) or ""

            cont.alerts.append(
                AlertInfo(
                    event_id=str(ev.get("metagame_event_id", "")),
                    name=alert_name,
                    description=alert_desc,
                    start_ts=start_ts,
                    end_ts=end_ts,
                    event_type=str(meta.get("type", "")),
                )
            )

            if cont.state == "Unstable":
                cont.state = "Unstable Alert"
            elif cont.state != "Unstable Alert":
                cont.state = "Alert"

    ordered = sorted(
        continents.values(),
        key=lambda c: (STATE_PRIORITY.get(c.state, 99), c.name),
    )
    return ordered, warnings


async def fetch_server_snapshot(session: aiohttp.ClientSession) -> ServerSnapshot:
    world_url = f"{CENSUS_BASE_URL}/world?world_id={WORLD_ID}&c:lang=en"
    map_url = f"{CENSUS_BASE_URL}/map?world_id={WORLD_ID}&zone_ids={ZONE_IDS_PARAM}"
    events_url = (
        f"{CENSUS_BASE_URL}/world_event?type=METAGAME&world_id={WORLD_ID}"
        f"&c:limit=25&c:lang=en&c:join=metagame_event^inject_at:metagame_event,world^inject_at:world"
    )

    world_data, map_data, events_data, fisu_data = await asyncio.gather(
        fetch_json(session, world_url, "Census World API"),
        fetch_json(session, map_url, "Census Map API"),
        fetch_json(session, events_url, "Census Events API"),
        fetch_json(session, FISU_POP_URL, "Fisu Population API"),
    )

    server_name = WORLD_FALLBACK_NAMES.get(WORLD_ID, f"World {WORLD_ID}")
    server_online = True
    warnings: list[str] = []

    world_info: Optional[dict[str, Any]] = None
    if world_data and world_data.get("world_list"):
        world_info = world_data["world_list"][0]
    elif events_data and events_data.get("world_event_list"):
        world_info = events_data["world_event_list"][0].get("world")

    if world_info:
        api_name = (
            world_info.get("name", {}).get("en")
            if isinstance(world_info.get("name"), dict)
            else None
        )
        if api_name:
            if WORLD_ID == "10" and api_name.lower() == "wainwright":
                server_name = "Wainwright (Miller)"
            elif WORLD_ID == "1" and api_name.lower() == "osprey":
                server_name = "Osprey (Connery)"
            else:
                server_name = api_name
        server_online = str(world_info.get("state", "online")).lower() == "online"
    else:
        warnings.append("Census World API temporarily unavailable.")

    now_ts = int(time.time())
    continents, cont_warnings = parse_continents_and_alerts(
        map_data, events_data, now_ts
    )
    warnings.extend(cont_warnings)

    population = parse_population(fisu_data)
    if not population.available:
        warnings.append("Fisu Population API temporarily unavailable.")

    return ServerSnapshot(
        world_id=WORLD_ID,
        server_name=server_name,
        server_online=server_online,
        continents=continents,
        population=population,
        warnings=warnings,
    )


def _format_pct(count: int, total: int) -> str:
    if total <= 0:
        return "0.0%"
    return f"{(count / total) * 100:.1f}%"


def build_status_embed(
    snapshot: ServerSnapshot, config: Optional[BotConfig] = None
) -> discord.Embed:
    cfg = config or CONFIG
    has_alert = any(c.alerts for c in snapshot.continents)
    if not snapshot.server_online:
        color = discord.Color.dark_grey()
        status_label = "🔴 Offline / Locked"
    elif has_alert:
        color = cfg.embed_color
        status_label = "🟢 Online • 🚨 Alert Active"
    else:
        color = cfg.embed_color
        status_label = "🟢 Online"

    embed = discord.Embed(
        title=f"🪐 PlanetSide 2 — {snapshot.server_name}",
        description=f"**Server Status:** {status_label}",
        color=color,
        timestamp=datetime.now(timezone.utc),
    )

    pop = snapshot.population
    if pop.available:
        pop_lines = [
            f"👥 **Total Online:** `{pop.total}`",
            f"🟪 **VS:** `{pop.vs}` ({_format_pct(pop.vs, pop.total)})",
            f"🟦 **NC:** `{pop.nc}` ({_format_pct(pop.nc, pop.total)})",
            f"🟥 **TR:** `{pop.tr}` ({_format_pct(pop.tr, pop.total)})",
            f"⬜ **NSO:** `{pop.nso}` ({_format_pct(pop.nso, pop.total)})",
        ]
        if pop.unknown > 0:
            pop_lines.append(
                f"❔ **Unknown:** `{pop.unknown}` ({_format_pct(pop.unknown, pop.total)})"
            )
        embed.add_field(
            name="📊 Active Population",
            value="\n".join(pop_lines),
            inline=False,
        )
    else:
        embed.add_field(
            name="📊 Active Population",
            value="⚠️ Population data is currently unavailable.",
            inline=False,
        )

    continent_lines: list[str] = []
    for cont in snapshot.continents:
        badge = STATE_BADGES.get(cont.state, cont.state)
        if cont.state == "Locked":
            locked_suffix = f" ({cont.locked_by})" if cont.locked_by else ""
            continent_lines.append(f"**{cont.name}** — {badge}{locked_suffix}")
        elif cont.state == "Unknown":
            continent_lines.append(f"**{cont.name}** — {badge}")
        else:
            territory = (
                f"🟪 VS `{cont.vs_pct:.0f}%` • "
                f"🟦 NC `{cont.nc_pct:.0f}%` • "
                f"🟥 TR `{cont.tr_pct:.0f}%`"
            )
            block = [f"**{cont.name}** — {badge}", f"┗ {territory}"]
            for alert in cont.alerts:
                block.append(
                    f"┗ ⏱️ **{alert.name}** — ends <t:{alert.end_ts}:R>"
                )
            continent_lines.append("\n".join(block))

    embed.add_field(
        name="🗺️ Continents & Active Alerts",
        value="\n\n".join(continent_lines) if continent_lines else "No data available.",
        inline=False,
    )

    if cfg.show_warnings and snapshot.warnings:
        embed.add_field(
            name="⚠️ Warnings",
            value="\n".join(f"• {w}" for w in snapshot.warnings),
            inline=False,
        )

    try:
        footer_body = cfg.footer_text.format(minutes=cfg.update_interval_minutes)
    except (KeyError, ValueError):
        footer_body = cfg.footer_text

    embed.set_footer(text=f"World ID: {snapshot.world_id} • {footer_body}")
    return embed


CONFIG = load_config()


class PS2StatusBot(discord.Client):
    def __init__(self, config: BotConfig) -> None:
        intents = discord.Intents.default()
        super().__init__(intents=intents)
        self.config = config
        self.tree = app_commands.CommandTree(self)
        self.http_session: Optional[aiohttp.ClientSession] = None
        self.status_message_id: Optional[int] = None

    def ensure_http_session(self) -> aiohttp.ClientSession:
        if self.http_session is None or self.http_session.closed:
            timeout = aiohttp.ClientTimeout(total=self.config.api_timeout_seconds)
            self.http_session = aiohttp.ClientSession(timeout=timeout)
        return self.http_session

    async def setup_hook(self) -> None:
        self.ensure_http_session()
        self.update_status_loop.change_interval(
            minutes=self.config.update_interval_minutes
        )
        try:
            synced = await self.tree.sync()
            logger.info("Synced %d slash command(s).", len(synced))
        except discord.DiscordException as exc:
            logger.error("Failed to sync slash commands: %s", exc)

    async def close(self) -> None:
        if self.update_status_loop.is_running():
            self.update_status_loop.cancel()
        if self.http_session and not self.http_session.closed:
            await self.http_session.close()
        await super().close()

    async def on_ready(self) -> None:
        logger.info(
            "Logged in as %s (ID: %s)",
            self.user,
            self.user.id if self.user else "?",
        )
        if not self.update_status_loop.is_running():
            self.update_status_loop.start()

    async def _resolve_channel(self) -> Optional[discord.abc.Messageable]:
        channel = self.get_channel(CHANNEL_ID)
        if channel is None:
            try:
                channel = await self.fetch_channel(CHANNEL_ID)
            except discord.DiscordException as exc:
                logger.error("Could not fetch channel %s: %s", CHANNEL_ID, exc)
                return None
        return channel  # type: ignore[return-value]

    async def _find_existing_status_message(
        self, channel: discord.abc.Messageable
    ) -> Optional[discord.Message]:
        if self.user is None:
            return None
        try:
            async for message in channel.history(limit=50):
                if (
                    message.author.id == self.user.id
                    and getattr(message, "interaction_metadata", None) is None
                ):
                    logger.info(
                        "Found existing bot message (ID: %s) in channel %s",
                        message.id,
                        CHANNEL_ID,
                    )
                    return message
        except discord.DiscordException as exc:
            logger.warning("Failed to inspect channel history: %s", exc)
        return None

    async def _upsert_status_message(self, embed: discord.Embed) -> None:
        channel = await self._resolve_channel()
        if channel is None:
            return

        if self.status_message_id is None:
            existing = await self._find_existing_status_message(channel)
            if existing is not None:
                self.status_message_id = existing.id
                try:
                    await existing.edit(content=None, embed=embed)
                    logger.info("Updated existing status message (ID: %s)", existing.id)
                    return
                except discord.DiscordException as exc:
                    logger.warning(
                        "Failed editing existing message %s: %s", existing.id, exc
                    )
                    self.status_message_id = None

        if self.status_message_id is not None:
            try:
                msg = await channel.fetch_message(self.status_message_id)
                await msg.edit(content=None, embed=embed)
                logger.info("Edited status message (ID: %s)", self.status_message_id)
                return
            except discord.NotFound:
                logger.warning(
                    "Stored status message %s was deleted; sending a new one.",
                    self.status_message_id,
                )
                self.status_message_id = None
            except discord.DiscordException as exc:
                logger.error(
                    "Failed editing status message %s: %s",
                    self.status_message_id,
                    exc,
                )
                return

        try:
            new_msg = await channel.send(embed=embed)
            self.status_message_id = new_msg.id
            logger.info("Sent new status message (ID: %s)", new_msg.id)
        except discord.DiscordException as exc:
            logger.error("Failed to send status message: %s", exc)

    @tasks.loop(minutes=CONFIG.update_interval_minutes)
    async def update_status_loop(self) -> None:
        session = self.ensure_http_session()
        logger.info("Fetching PlanetSide 2 server status for world %s...", WORLD_ID)
        snapshot = await fetch_server_snapshot(session)
        embed = build_status_embed(snapshot, self.config)
        await self._upsert_status_message(embed)

    @update_status_loop.before_loop
    async def before_update_status_loop(self) -> None:
        await self.wait_until_ready()

    @update_status_loop.error
    async def on_update_status_error(self, error: BaseException) -> None:
        logger.exception("Unhandled error in update_status_loop: %s", error)


bot = PS2StatusBot(config=CONFIG)


@bot.tree.command(
    name="status",
    description="Show the current PlanetSide 2 server status, continents, and population",
)
async def status_command(interaction: discord.Interaction) -> None:
    await interaction.response.defer()
    try:
        session = bot.ensure_http_session()
        snapshot = await fetch_server_snapshot(session)
        embed = build_status_embed(snapshot, bot.config)
        await interaction.followup.send(embed=embed)
    except Exception as exc:
        logger.exception("Error while running /status command: %s", exc)
        await interaction.followup.send(
            "⚠️ Failed to fetch PlanetSide 2 server status. Please try again shortly.",
            ephemeral=True,
        )


def main() -> None:
    if not DISCORD_TOKEN:
        raise RuntimeError("DISCORD_TOKEN is not set in .env")
    if not CHANNEL_ID:
        raise RuntimeError("CHANNEL_ID is not set in .env")

    bot.run(DISCORD_TOKEN)


if __name__ == "__main__":
    main()
