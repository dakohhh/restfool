"""
Checks restfool.yaml's `schemas:` and `enums:` sections against the most
recently tracked snapshot for backward/forward-incompatible changes, before
every `restfool generate` run.

Snapshots live under tracker/<YYYY-MM-DD_HH-MM-SS>/, one per approved state:

    tracker/2026-12-08_21-05-00/
        schemas/get_user_schema.yaml   # that schema's shape as of this snapshot
        enums/user_type.yaml           # that enum's values as of this snapshot

"Latest" is simply the most recently created snapshot folder - sorting the
directory names lexically already sorts them chronologically, since the
folder name IS the timestamp (YYYY-MM-DD_HH-MM-SS).

A new snapshot is only written when something actually changed since the
latest one - no hashing needed, since both states are already loaded as
plain pydantic objects for the diff itself, and pydantic models compare by
value, so `old_schemas != new_schemas` is a free, exact answer.
"""
import os
import yaml
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

from .exceptions import RestfoolCompatibilityException
from .generate_schemas import FieldDefinition, SchemaDefinition, parse_schema_file
from .utils import pascal_to_snake

BASE_DIR: Path = Path(__file__).resolve().parent.parent
TRACKER_DIR_NAME = "tracker"
SNAPSHOT_FOLDER_FORMAT = "%Y-%m-%d_%H-%M-%S-%f"
# Snapshots written before microseconds were added to the format above -
# still recognized as valid, so they keep counting as history.
_LEGACY_SNAPSHOT_FOLDER_FORMAT = "%Y-%m-%d_%H-%M-%S"


@dataclass
class BreakingChange:
    """One incompatible change, named the way a human would point it out."""

    subject: str  # a schema or enum name, e.g. "GetUserSchema"
    member: Optional[str]  # a field or enum value name; None for a whole-subject change
    reason: str
    suggested_fix: str

    def __str__(self) -> str:
        where = f"{self.subject}.{self.member}" if self.member else self.subject
        return f"  - {where}: {self.reason}\n    Suggested fix: {self.suggested_fix}"


def _is_snapshot_dir_name(name: str) -> bool:
    for fmt in (SNAPSHOT_FOLDER_FORMAT, _LEGACY_SNAPSHOT_FOLDER_FORMAT):
        try:
            datetime.strptime(name, fmt)
            return True
        except ValueError:
            continue
    return False


def _latest_snapshot_dir(tracker_dir: Path) -> Optional[Path]:
    if not tracker_dir.is_dir():
        return None
    candidates = sorted(p for p in tracker_dir.iterdir() if p.is_dir() and _is_snapshot_dir_name(p.name))
    return candidates[-1] if candidates else None


def _load_snapshot_schemas(snapshot_dir: Path) -> Dict[str, SchemaDefinition]:
    schemas_dir = snapshot_dir / "schemas"
    if not schemas_dir.is_dir():
        return {}
    result: Dict[str, SchemaDefinition] = {}
    for path in sorted(schemas_dir.glob("*.yaml")):
        raw = yaml.safe_load(path.read_text())
        result[raw["name"]] = SchemaDefinition(fields=raw["fields"])
    return result


def _load_snapshot_enums(snapshot_dir: Path) -> Dict[str, List[str]]:
    enums_dir = snapshot_dir / "enums"
    if not enums_dir.is_dir():
        return {}
    result: Dict[str, List[str]] = {}
    for path in sorted(enums_dir.glob("*.yaml")):
        raw = yaml.safe_load(path.read_text())
        result[raw["name"]] = raw["values"]
    return result


# Numeric constraints where RAISING the value tightens what's allowed.
_RAISING_TIGHTENS = ("ge", "gt", "min_length")
# Numeric constraints where LOWERING the value tightens what's allowed.
_LOWERING_TIGHTENS = ("le", "lt", "max_length")
# Constraints with no "direction" - any change (other than removing them) is a tightening.
_FREEFORM_CONSTRAINTS = ("pattern", "multiple_of")


def _check_constraint_changes(subject: str, field_name: str, old: FieldDefinition, new: FieldDefinition) -> List[BreakingChange]:
    changes: List[BreakingChange] = []

    for name in _RAISING_TIGHTENS:
        old_v, new_v = getattr(old, name), getattr(new, name)
        if new_v is not None and (old_v is None or new_v > old_v):
            changes.append(BreakingChange(
                subject, field_name,
                f"'{name}' tightened from {old_v!r} to {new_v!r}",
                f"Loosen '{name}' back to {old_v!r} (or remove it), or treat this as a new field.",
            ))

    for name in _LOWERING_TIGHTENS:
        old_v, new_v = getattr(old, name), getattr(new, name)
        if new_v is not None and (old_v is None or new_v < old_v):
            changes.append(BreakingChange(
                subject, field_name,
                f"'{name}' tightened from {old_v!r} to {new_v!r}",
                f"Loosen '{name}' back to {old_v!r} (or remove it), or treat this as a new field.",
            ))

    for name in _FREEFORM_CONSTRAINTS:
        old_v, new_v = getattr(old, name), getattr(new, name)
        if new_v is not None and new_v != old_v:
            changes.append(BreakingChange(
                subject, field_name,
                f"'{name}' changed from {old_v!r} to {new_v!r}",
                f"Revert '{name}' back to {old_v!r}, or treat this as a new field.",
            ))

    return changes


def _check_single_field(subject: str, field_name: str, old: FieldDefinition, new: FieldDefinition) -> List[BreakingChange]:
    if old.type != new.type:
        return [BreakingChange(
            subject, field_name,
            f"type changed from '{old.type}' to '{new.type}'",
            "Revert the type, or introduce a new field instead of changing the type of an existing one.",
        )]

    changes: List[BreakingChange] = []

    if old.type == "enum" and old.enum != new.enum:
        changes.append(BreakingChange(
            subject, field_name,
            f"enum reference changed from '{old.enum}' to '{new.enum}'",
            "Revert the enum reference, or introduce a new field instead.",
        ))

    if old.type == "list" and old.items != new.items:
        changes.append(BreakingChange(
            subject, field_name,
            f"list 'items' schema changed from '{old.items}' to '{new.items}'",
            "Revert 'items', or introduce a new field instead.",
        ))

    if old.optional and not new.optional:
        changes.append(BreakingChange(
            subject, field_name,
            "field changed from optional to required",
            "Keep the field optional, or give it a default during a migration window before requiring it.",
        ))

    changes.extend(_check_constraint_changes(subject, field_name, old, new))
    return changes


def _check_schema_fields(subject: str, old_fields: Dict[str, FieldDefinition], new_fields: Dict[str, FieldDefinition]) -> List[BreakingChange]:
    changes: List[BreakingChange] = []

    for field_name, old_field in old_fields.items():
        new_field = new_fields.get(field_name)
        if new_field is None:
            changes.append(BreakingChange(
                subject, field_name,
                "field was removed",
                "Add the field back.",
            ))
            continue
        changes.extend(_check_single_field(subject, field_name, old_field, new_field))

    for field_name, new_field in new_fields.items():
        if field_name in old_fields:
            continue
        if not new_field.optional:
            changes.append(BreakingChange(
                subject, field_name,
                "new field was added as required, but didn't exist in the previous snapshot",
                "Mark the new field 'optional: true' (with a sensible default during rollout, "
                "if needed), then make it required in a later change once all producers populate it.",
            ))

    return changes


def _check_schemas(old_schemas: Dict[str, SchemaDefinition], new_schemas: Dict[str, SchemaDefinition]) -> List[BreakingChange]:
    changes: List[BreakingChange] = []
    for schema_name, old_def in old_schemas.items():
        new_def = new_schemas.get(schema_name)
        if new_def is None:
            changes.append(BreakingChange(
                schema_name, None,
                "schema was removed entirely",
                "Restore this schema.",
            ))
            continue
        changes.extend(_check_schema_fields(schema_name, old_def.fields, new_def.fields))
    return changes


def _check_enums(old_enums: Dict[str, List[str]], new_enums: Dict[str, List[str]]) -> List[BreakingChange]:
    changes: List[BreakingChange] = []
    for enum_name, old_values in old_enums.items():
        new_values = new_enums.get(enum_name)
        if new_values is None:
            changes.append(BreakingChange(
                enum_name, None,
                "enum was removed entirely",
                "Restore this enum.",
            ))
            continue
        for value in old_values:
            if value not in new_values:
                changes.append(BreakingChange(
                    enum_name, value,
                    "enum value was removed",
                    "Add the value back.",
                ))
    return changes


def _write_snapshot(tracker_dir: Path, schemas: Dict[str, SchemaDefinition], enums: Dict[str, List[str]]) -> Path:
    snapshot_dir = tracker_dir / datetime.now().strftime(SNAPSHOT_FOLDER_FORMAT)
    schemas_dir = snapshot_dir / "schemas"
    enums_dir = snapshot_dir / "enums"
    os.makedirs(schemas_dir, exist_ok=True)
    os.makedirs(enums_dir, exist_ok=True)

    for schema_name, schema_def in schemas.items():
        content = {"name": schema_name, "fields": schema_def.model_dump(exclude_none=True)["fields"]}
        (schemas_dir / f"{pascal_to_snake(schema_name)}.yaml").write_text(yaml.safe_dump(content, sort_keys=False))

    for enum_name, values in enums.items():
        content = {"name": enum_name, "values": values}
        (enums_dir / f"{pascal_to_snake(enum_name)}.yaml").write_text(yaml.safe_dump(content, sort_keys=False))

    print(f"Wrote compatibility snapshot {snapshot_dir}")
    return snapshot_dir


def check_and_snapshot(yaml_path: Path) -> None:
    """Check restfool.yaml for breaking changes against the latest tracked
    snapshot, raising RestfoolCompatibilityException if any are found; else
    writes a new snapshot, but only if something actually changed.
    """
    schema_file = parse_schema_file(yaml_path)
    tracker_dir = Path(BASE_DIR, TRACKER_DIR_NAME)

    latest = _latest_snapshot_dir(tracker_dir)
    old_schemas = _load_snapshot_schemas(latest) if latest else {}
    old_enums = _load_snapshot_enums(latest) if latest else {}

    changes = _check_schemas(old_schemas, schema_file.schemas) + _check_enums(old_enums, schema_file.enums)
    if changes:
        details = "\n".join(str(change) for change in changes)
        against = latest.name if latest else "(none)"
        raise RestfoolCompatibilityException(
            f"{len(changes)} breaking change(s) found comparing against the latest tracked "
            f"snapshot ({against}):\n{details}"
        )

    if latest is None or old_schemas != schema_file.schemas or old_enums != schema_file.enums:
        _write_snapshot(tracker_dir, schema_file.schemas, schema_file.enums)
