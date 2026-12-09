"""Small shared helpers for the restfool package."""
import re
from pathlib import Path


def pascal_to_snake(name: str) -> str:
    """Convert a PascalCase (or camelCase) name to snake_case.

    Examples:
        pascal_to_snake("GetUserSchema") -> "get_user_schema"
        pascal_to_snake("CreateUserSchemaParams") -> "create_user_schema_params"
        pascal_to_snake("IOError") -> "io_error"
        pascal_to_snake("userID") -> "user_id"
    """
    if not name:
        return name

    # Split before each run of uppercase letters that starts a new word,
    # e.g. "IOError" -> ["IO", "Error"], "UserID" -> ["User", "ID"]
    words = re.findall(r"[A-Z]+(?=[A-Z][a-z]|\b)|[A-Z]?[a-z0-9]+|[A-Z]+", name)
    return "_".join(words).lower()


def snake_to_pascal(name: str) -> str:
    """Convert a snake_case name to PascalCase.

    Examples:
        snake_to_pascal("user") -> "User"
        snake_to_pascal("user_profile") -> "UserProfile"
    """
    return "".join(word.capitalize() for word in name.split("_") if word)


def snake_to_sentence(name: str) -> str:
    """Convert a snake_case name to a human-readable sentence fragment.

    Examples:
        snake_to_sentence("create_user") -> "Create user"
        snake_to_sentence("list_users") -> "List users"
    """
    words = name.replace("_", " ")
    return words[:1].upper() + words[1:]


def ensure_init_py(directory: Path) -> None:
    """Make sure `directory` is a proper (non-namespace) python package by
    touching an `__init__.py` inside it, so dotted imports of generated
    output (e.g. `restfool_output.schemas.get_user_schema`) are unambiguous.
    """
    init_path = directory / "__init__.py"
    if not init_path.exists():
        init_path.touch()
