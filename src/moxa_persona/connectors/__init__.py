"""Data source connectors for Deep Research."""

from moxa_persona.connectors._stubs import (
    Attachment,
    BaseConnector,
    Document,
    SyncStatus,
)
from moxa_persona.connectors.store import KnowledgeStore

__all__ = ["Attachment", "BaseConnector", "Document", "KnowledgeStore", "SyncStatus"]

# Auto-register built-in connectors
import moxa_persona.connectors.obsidian  # noqa: F401

try:
    import moxa_persona.connectors.gmail  # noqa: F401
except ImportError:
    pass

try:
    import moxa_persona.connectors.gmail_imap  # noqa: F401
except ImportError:
    pass

try:
    import moxa_persona.connectors.gdrive  # noqa: F401
except ImportError:
    pass  # httpx may not be installed

try:
    import moxa_persona.connectors.notion  # noqa: F401
except ImportError:
    pass

try:
    import moxa_persona.connectors.granola  # noqa: F401
except ImportError:
    pass

try:
    import moxa_persona.connectors.gcontacts  # noqa: F401
except ImportError:
    pass

try:
    import moxa_persona.connectors.imessage  # noqa: F401
except ImportError:
    pass

try:
    import moxa_persona.connectors.apple_notes  # noqa: F401
except ImportError:
    pass

try:
    import moxa_persona.connectors.apple_music  # noqa: F401
except ImportError:
    pass

try:
    import moxa_persona.connectors.apple_contacts  # noqa: F401
except ImportError:
    pass

try:
    import moxa_persona.connectors.apple_calendar  # noqa: F401
except ImportError:
    pass

try:
    import moxa_persona.connectors.slack_connector  # noqa: F401
except ImportError:
    pass

try:
    import moxa_persona.connectors.outlook  # noqa: F401
except ImportError:
    pass

try:
    import moxa_persona.connectors.imap  # noqa: F401
except ImportError:
    pass

try:
    import moxa_persona.connectors.gcalendar  # noqa: F401
except ImportError:
    pass

try:
    import moxa_persona.connectors.dropbox  # noqa: F401
except ImportError:
    pass  # httpx may not be installed

try:
    import moxa_persona.connectors.whatsapp  # noqa: F401
except ImportError:
    pass

try:
    import moxa_persona.connectors.oura  # noqa: F401
except ImportError:
    pass

try:
    import moxa_persona.connectors.apple_health  # noqa: F401
except ImportError:
    pass

try:
    import moxa_persona.connectors.strava  # noqa: F401
except ImportError:
    pass

try:
    import moxa_persona.connectors.spotify  # noqa: F401
except ImportError:
    pass

try:
    import moxa_persona.connectors.google_tasks  # noqa: F401
except ImportError:
    pass

try:
    import moxa_persona.connectors.weather  # noqa: F401
except ImportError:
    pass

try:
    import moxa_persona.connectors.github_notifications  # noqa: F401
except ImportError:
    pass

try:
    import moxa_persona.connectors.hackernews  # noqa: F401
except ImportError:
    pass

try:
    import moxa_persona.connectors.news_rss  # noqa: F401
except ImportError:
    pass
