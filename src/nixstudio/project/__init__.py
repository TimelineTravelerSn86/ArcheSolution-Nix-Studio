"""nixstudio.project: flake projects in a user's Nix sandbox."""

from nixstudio.project.api import ProjectApi
from nixstudio.project.errors import (
    InvalidProjectError,
    ProjectError,
    ProjectExistsError,
    ProjectInspectError,
    ProjectJobLimitError,
    ProjectNotFoundError,
)
from nixstudio.project.models import (
    Action,
    Details,
    Input,
    JobStatus,
    Match,
    Output,
    Problem,
    ProjectJob,
    Started,
    Template,
)
from nixstudio.project.properties import ProjectConfig
from nixstudio.project.protocols import ProjectProtocol, ProjectSettings
from nixstudio.project.service import ProjectService

__all__ = [
    "Action",
    "Details",
    "Input",
    "InvalidProjectError",
    "JobStatus",
    "Match",
    "Output",
    "Problem",
    "ProjectApi",
    "ProjectConfig",
    "ProjectError",
    "ProjectExistsError",
    "ProjectInspectError",
    "ProjectJob",
    "ProjectJobLimitError",
    "ProjectNotFoundError",
    "ProjectProtocol",
    "ProjectService",
    "ProjectSettings",
    "Started",
    "Template",
]
