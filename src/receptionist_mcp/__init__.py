"""MCP server that gives voice agents receptionist skills for service businesses."""

from .config import BusinessConfig, ReceptionistError, load_config
from .server import create_server
from .store import ReceptionistStore, normalize_phone

__all__ = ["BusinessConfig", "ReceptionistError", "ReceptionistStore", "create_server", "load_config", "normalize_phone"]
__version__ = "0.1.0"
