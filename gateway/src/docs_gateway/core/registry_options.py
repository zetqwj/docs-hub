"""Validate optional project-specific access settings and overview."""


class RegistryError(ValueError):
    """Invalid project registry or entry."""


def validate_options(record):
    if not isinstance(record.vault_grants, (list, tuple)) or any(
        not isinstance(key, str) or not key.endswith(".md") or "\\" in key
        or set(key.split("/")) & {"", ".", "..", ".git"} for key in record.vault_grants
    ):
        raise RegistryError("vault_grants must list individual relative Markdown files")
    if type(record.common_write) is not bool:
        raise RegistryError("common_write must be a boolean")
    path = record.overview
    if (not isinstance(path, str) or not path.endswith(".md")
            or set(path.split("/")) & {"", ".", "..", ".git"} or "\\" in path):
        raise RegistryError("overview must be a project-relative Markdown path")
