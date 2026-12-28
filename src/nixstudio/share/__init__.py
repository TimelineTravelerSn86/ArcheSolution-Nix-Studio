"""nixstudio.share: links to read and copy a notebook."""

from nixstudio.share._meta import NAME, VERSION
from nixstudio.share.api import ShareApi
from nixstudio.share.errors import ShareDisabledError, ShareError, ShareNotFoundError
from nixstudio.share.models import Shared, SharedCell
from nixstudio.share.properties import ShareConfig
from nixstudio.share.protocols import ShareProtocol
from nixstudio.share.service import ShareService

__version__ = VERSION

__all__ = [
    "NAME",
    "ShareApi",
    "ShareConfig",
    "ShareDisabledError",
    "ShareError",
    "ShareNotFoundError",
    "ShareProtocol",
    "ShareService",
    "Shared",
    "SharedCell",
]
