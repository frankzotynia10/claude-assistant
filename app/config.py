"""Settings: non-secret options come from config.yaml, secrets from environment variables."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))


class LLMConfig(BaseModel):
    triage_model: str = "haiku"
    brief_model: str = "sonnet"
    fix_model: str = "sonnet"
    ask_model: str = "haiku"
    # Hard cap on Claude calls per local day, across every purpose.
    daily_call_limit: int = 40
    # Set false to send a plain, template-built brief that uses no tokens.
    brief_use_llm: bool = True
    timeout_seconds: int = 180


class NotifyConfig(BaseModel):
    ntfy_url: str = "https://ntfy.sh"
    # Pick something long and random: anyone who knows a topic on ntfy.sh can read it.
    ntfy_topic: str = ""
    # Address of this service as your phone reaches it (e.g. over Tailscale); opened on tap.
    public_url: str = ""


class RulesConfig(BaseModel):
    vip_senders: list[str] = Field(default_factory=list)
    ignore_senders: list[str] = Field(default_factory=list)
    ignore_newsletters: bool = True
    # Calendar events hidden everywhere (whole title, any case), e.g. ["lunch", "block out"].
    ignore_event_titles: list[str] = Field(default_factory=list)
    low_priority_pr_authors: list[str] = Field(
        default_factory=lambda: ["dependabot[bot]", "renovate[bot]"]
    )


class GmailConfig(BaseModel):
    enabled: bool = False
    query: str = "in:inbox newer_than:2d"
    max_results: int = 40
    # Hide mail Claude rates low (automated but maybe useful later): only actionable mail shows.
    actionable_only: bool = False


class GoogleCalendarConfig(BaseModel):
    enabled: bool = False
    calendar_ids: list[str] = Field(default_factory=lambda: ["primary"])


class OutlookMailConfig(BaseModel):
    enabled: bool = False  # sign in to Microsoft directly
    relay: bool = True  # accept what the cloud task sends in (POST /api/relay/outlook)
    days_back: int = 2
    max_results: int = 40


class EventFilter(BaseModel):
    """Show only meetings that match at least one of these; the rest are hidden."""
    title_contains: list[str] = Field(default_factory=list)  # any case, e.g. "tech call"
    organizer: bool = False  # meetings you organize
    description_mentions: list[str] = Field(default_factory=list)  # whole words, e.g. your name


class OutlookCalendarConfig(BaseModel):
    enabled: bool = False
    relay: bool = True  # accept what the cloud task sends in (POST /api/relay/outlook)
    # Leave unset to see every Outlook meeting (also applies to the relayed calendar).
    only_if: EventFilter | None = None


class TeamsConfig(BaseModel):
    """Teams messages arrive with the relayed Outlook data; see app/sources/relay.py."""
    relay: bool = True  # accept what the cloud task sends in (POST /api/relay/outlook)
    # Group and meeting chats, and channels: "relevant" lets Claude decide what needs you,
    # "mentions" shows only messages that say your name. Direct messages always count.
    group_chats: Literal["relevant", "mentions"] = "relevant"


class GitHubConfig(BaseModel):
    enabled: bool = False
    # owner/name; empty means every open PR you wrote, are asked to review, or that is on your repos.
    repos: list[str] = Field(default_factory=list)


class AsanaConfig(BaseModel):
    """Factory Acceptance Tests due this week, workspace-wide."""
    enabled: bool = False
    workspace_gid: str = ""
    fat_search: str = "Factory Acceptance Test"  # Asana search text
    fat_titles: list[str] = Field(default_factory=lambda: ["Conduct Factory Acceptance Test"])  # name contains
    skip_projects: list[str] = Field(default_factory=lambda: ["Resource Calendar"])  # not shown as the project


class SourcesConfig(BaseModel):
    gmail: GmailConfig = Field(default_factory=GmailConfig)
    google_calendar: GoogleCalendarConfig = Field(default_factory=GoogleCalendarConfig)
    outlook_mail: OutlookMailConfig = Field(default_factory=OutlookMailConfig)
    outlook_calendar: OutlookCalendarConfig = Field(default_factory=OutlookCalendarConfig)
    teams: TeamsConfig = Field(default_factory=TeamsConfig)
    github: GitHubConfig = Field(default_factory=GitHubConfig)
    asana: AsanaConfig = Field(default_factory=AsanaConfig)


class CustomConnector(BaseModel):
    """Added on the Connectors page and kept in connectors.json, not in config.yaml."""
    id: str
    type: Literal["calendar", "feed", "inbox", "siri"]
    name: str
    enabled: bool = True
    link: str = Field(default="", repr=False)  # can be private: never logged or sent to the page
    key_hash: str = Field(default="", repr=False)  # inbox, siri: sha256 of the key in its address
    clashes: bool = True  # calendar: count its events when looking for clashes
    keywords: list[str] = Field(default_factory=list)  # feed
    level: Literal["normal", "low"] = "normal"  # feed


class WowConfig(BaseModel):
    """Twice-daily WoW: Forever auction house report (prices from Umbral Market)."""
    enabled: bool = False
    region: str = "us"
    realm_set: str = "B"  # A PvP, B PvE, D Roleplay, E Roleplay PvP
    faction: str = "alliance"
    professions: list[str] = Field(default_factory=lambda: ["alchemy"])
    report_times: list[str] = Field(default_factory=lambda: ["06:00", "20:00"])
    min_buy_copper: int = 10000  # ignore buy ideas under 1 gold a unit
    max_hold_gold: int = 300  # suggest holding no more than this much gold in any one item
    deliver: str = "discord"  # "discord" (needs DISCORD_WEBHOOK_URL) or "app"


class AccessConfig(BaseModel):
    """Cloudflare Access in front of the public address. When both are set, any request that
    arrives through a reverse proxy must carry a valid Access token, so going around Cloudflare
    to the home IP gets nowhere. Direct LAN requests to :8787 are not affected."""
    team_domain: str = ""  # e.g. myteam.cloudflareaccess.com
    aud: str = ""  # the Access application's "Application Audience (AUD) Tag"


class Config(BaseModel):
    timezone: str = "UTC"
    poll_minutes: int = 20
    brief_enabled: bool = False  # the scheduled morning brief (push + Claude call)
    brief_time: str = "07:00"
    calendar_lookahead_hours: int = 36
    # A sentence or two about you, given to Claude when it judges email importance.
    about_me: str = ""
    llm: LLMConfig = Field(default_factory=LLMConfig)
    notify: NotifyConfig = Field(default_factory=NotifyConfig)
    rules: RulesConfig = Field(default_factory=RulesConfig)
    sources: SourcesConfig = Field(default_factory=SourcesConfig)
    cloudflare_access: AccessConfig = Field(default_factory=AccessConfig)
    wow: WowConfig = Field(default_factory=WowConfig)
    custom: list[CustomConnector] = Field(default_factory=list, exclude=True)  # set by app/settings.py


def load_config(path: str | Path | None = None) -> Config:
    p = Path(path or os.environ.get("CONFIG_PATH") or DATA_DIR / "config.yaml")
    if not p.exists():
        return Config()
    return Config.model_validate(yaml.safe_load(p.read_text(encoding="utf-8")) or {})
