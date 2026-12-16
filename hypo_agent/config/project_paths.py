"""Validate the scope of registered research project directories."""
from pathlib import PurePosixPath


def _is_specific_project_root(path: str, linux_user: str = "") -> bool:
    root = PurePosixPath(path)
    if root.anchor != "/" or len(root.parts) < 3 or any(part.startswith(".") for part in root.parts[1:]):
        return False
    if root.parts[1] in {"home", "Users"}:
        return len(root.parts) >= 4 and (not linux_user or root.parts[2] == linux_user)
    return not linux_user or root.name != linux_user
