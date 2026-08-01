"""Canonical Linux desktop identity shared by UI and deployment tooling."""

APPLICATION_ID = "io.github.LeonardNJU.VocoType"
APPLICATION_NAME = "VoCoType"
APPLICATION_ICON = APPLICATION_ID
PROJECT_HOMEPAGE = "https://github.com/zhaotaq/VocoType-linux"
ISSUE_TRACKER = f"{PROJECT_HOMEPAGE}/issues"
DESKTOP_FILENAME = f"{APPLICATION_ID}.desktop"
LEGACY_DESKTOP_FILENAME = "vocotype-settings.desktop"
METAINFO_FILENAME = f"{APPLICATION_ID}.metainfo.xml"

__all__ = [
    "APPLICATION_ICON",
    "APPLICATION_ID",
    "APPLICATION_NAME",
    "ISSUE_TRACKER",
    "PROJECT_HOMEPAGE",
    "DESKTOP_FILENAME",
    "LEGACY_DESKTOP_FILENAME",
    "METAINFO_FILENAME",
]
