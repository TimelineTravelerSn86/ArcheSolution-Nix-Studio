"""nixstudio.project: flake projects in a person's sandbox."""

from nixstudio.project._meta import NAME, VERSION
from nixstudio.project.api import ProjectApi
from nixstudio.project.errors import (
    InvalidProjectError,
    ProjectError,
    ProjectExistsError,
    ProjectInspectError,
    ProjectNotFoundError,
)
from nixstudio.project.models import (
    Action,
    Details,
    Input,
    Match,
    Output,
    Problem,
    Started,
    Template,
)
from nixstudio.project.properties import ProjectConfig
from nixstudio.project.protocols import ProjectProtocol
from nixstudio.project.service import ProjectService

__version__ = VERSION

__all__ = [
    "NAME",
    "Action",
    "Details",
    "Input",
    "InvalidProjectError",
    "Match",
    "Output",
    "Problem",
    "ProjectApi",
    "ProjectConfig",
    "ProjectError",
    "ProjectExistsError",
    "ProjectInspectError",
    "ProjectNotFoundError",
    "ProjectProtocol",
    "ProjectService",
    "Started",
    "Template",
]
