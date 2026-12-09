"""Tests for restfool/compatibility.py: the backward/forward-compatibility
checker that gates `restfool generate` against the latest tracker/ snapshot.

Two layers:
  - Unit tests on the pure diff functions (_check_single_field, etc.), using
    FieldDefinition/SchemaDefinition objects directly - fast, and exercises
    every kind of change (and non-change) in isolation.
  - Integration tests on check_and_snapshot() itself, against a real
    restfool.yaml file and a real tracker/ directory under tmp_path -
    exercises reading/writing snapshots and the "only write when changed"
    behavior end to end.
"""
from pathlib import Path
from typing import Dict, List

import pytest

from restfool import compatibility
from restfool.compatibility import (
    BreakingChange,
    _check_constraint_changes,
    _check_enums,
    _check_schema_fields,
    _check_schemas,
    _check_single_field,
    _is_snapshot_dir_name,
    _latest_snapshot_dir,
    _load_snapshot_enums,
    _load_snapshot_schemas,
    _write_snapshot,
    check_and_snapshot,
)
from restfool.exceptions import RestfoolCompatibilityException
from restfool.generate_schemas import FieldDefinition, SchemaDefinition


def field(**kwargs: object) -> FieldDefinition:
    return FieldDefinition(**kwargs)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# _is_snapshot_dir_name / _latest_snapshot_dir
# ---------------------------------------------------------------------------


def test_is_snapshot_dir_name_accepts_the_real_format() -> None:
    assert _is_snapshot_dir_name("2026-12-08_21-30-07") is True


@pytest.mark.parametrize("name", ["not-a-date", "2026-12-08", "", "schemas", "__init__.py"])
def test_is_snapshot_dir_name_rejects_anything_else(name: str) -> None:
    assert _is_snapshot_dir_name(name) is False


def test_latest_snapshot_dir_is_none_when_tracker_missing(tmp_path: Path) -> None:
    assert _latest_snapshot_dir(tmp_path / "does-not-exist") is None


def test_latest_snapshot_dir_is_none_when_tracker_empty(tmp_path: Path) -> None:
    tracker_dir = tmp_path / "tracker"
    tracker_dir.mkdir()
    assert _latest_snapshot_dir(tracker_dir) is None


def test_latest_snapshot_dir_picks_the_lexically_last_one(tmp_path: Path) -> None:
    tracker_dir = tmp_path / "tracker"
    tracker_dir.mkdir()
    (tracker_dir / "2026-01-01_00-00-00").mkdir()
    (tracker_dir / "2026-12-08_21-30-07").mkdir()
    (tracker_dir / "2026-06-15_12-00-00").mkdir()

    latest = _latest_snapshot_dir(tracker_dir)

    assert latest is not None
    assert latest.name == "2026-12-08_21-30-07"


def test_latest_snapshot_dir_ignores_non_timestamp_entries(tmp_path: Path) -> None:
    tracker_dir = tmp_path / "tracker"
    tracker_dir.mkdir()
    (tracker_dir / "2026-01-01_00-00-00").mkdir()
    (tracker_dir / "README.md").write_text("not a snapshot")
    (tracker_dir / "not-a-date").mkdir()

    latest = _latest_snapshot_dir(tracker_dir)

    assert latest is not None
    assert latest.name == "2026-01-01_00-00-00"


# ---------------------------------------------------------------------------
# snapshot read/write round-trip
# ---------------------------------------------------------------------------


def test_write_then_load_schemas_round_trips(tmp_path: Path) -> None:
    schemas: Dict[str, SchemaDefinition] = {
        "GetUserSchema": SchemaDefinition(fields={
            "id": field(type="uuid"),
            "name": field(type="str", max_length=280),
            "note": field(type="str", optional=True),
        }),
    }
    enums: Dict[str, List[str]] = {"UserType": ["STAFF", "NORMAL"]}

    tracker_dir = tmp_path / "tracker"
    snapshot_dir = _write_snapshot(tracker_dir, schemas, enums)

    loaded_schemas = _load_snapshot_schemas(snapshot_dir)
    loaded_enums = _load_snapshot_enums(snapshot_dir)

    assert loaded_schemas == schemas
    assert loaded_enums == enums


def test_load_snapshot_schemas_is_empty_when_schemas_dir_missing(tmp_path: Path) -> None:
    snapshot_dir = tmp_path / "2026-01-01_00-00-00"
    snapshot_dir.mkdir()
    assert _load_snapshot_schemas(snapshot_dir) == {}
    assert _load_snapshot_enums(snapshot_dir) == {}


# ---------------------------------------------------------------------------
# _check_single_field - the core field-level diff
# ---------------------------------------------------------------------------


def test_identical_fields_produce_no_changes() -> None:
    f = field(type="str", max_length=280)
    assert _check_single_field("S", "x", f, f) == []


def test_type_change_is_breaking() -> None:
    changes = _check_single_field("S", "x", field(type="str"), field(type="int"))
    assert len(changes) == 1
    assert "type changed" in changes[0].reason


def test_type_change_short_circuits_other_checks() -> None:
    # Even if optional also flips required->optional (safe) alongside a type
    # change, the type change alone should be reported - no false extra
    # "constraint" comparisons against mismatched types.
    changes = _check_single_field(
        "S", "x",
        field(type="str", max_length=10),
        field(type="int", optional=True),
    )
    assert len(changes) == 1
    assert "type changed" in changes[0].reason


def test_enum_reference_change_is_breaking() -> None:
    changes = _check_single_field(
        "S", "x",
        field(type="enum", enum="UserType"),
        field(type="enum", enum="AccountType"),
    )
    assert len(changes) == 1
    assert "enum reference changed" in changes[0].reason


def test_enum_reference_unchanged_is_fine() -> None:
    changes = _check_single_field(
        "S", "x",
        field(type="enum", enum="UserType"),
        field(type="enum", enum="UserType"),
    )
    assert changes == []


def test_list_items_change_is_breaking() -> None:
    changes = _check_single_field(
        "S", "x",
        field(type="list", items="AddressSchema"),
        field(type="list", items="ContactSchema"),
    )
    assert len(changes) == 1
    assert "list 'items' schema changed" in changes[0].reason


def test_optional_to_required_is_breaking() -> None:
    changes = _check_single_field(
        "S", "x",
        field(type="str", optional=True),
        field(type="str", optional=False),
    )
    assert len(changes) == 1
    assert "optional to required" in changes[0].reason


def test_required_to_optional_is_safe() -> None:
    changes = _check_single_field(
        "S", "x",
        field(type="str", optional=False),
        field(type="str", optional=True),
    )
    assert changes == []


def test_read_only_change_is_not_tracked() -> None:
    # read_only is documented as "metadata only, not a runtime constraint" -
    # flipping it should never be reported as a compatibility change.
    changes = _check_single_field(
        "S", "x",
        field(type="str", read_only=False),
        field(type="str", read_only=True),
    )
    assert changes == []


# ---------------------------------------------------------------------------
# constraint tightening/loosening - every direction, both ways
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name,old_v,new_v", [
    ("ge", 5, 10),
    ("gt", 5, 10),
    ("min_length", 5, 10),
])
def test_raising_a_lower_bound_is_breaking(name: str, old_v: int, new_v: int) -> None:
    old = field(type="int", **{name: old_v})
    new = field(type="int", **{name: new_v})
    changes = _check_constraint_changes("S", "x", old, new)
    assert len(changes) == 1
    assert "tightened" in changes[0].reason


@pytest.mark.parametrize("name,old_v,new_v", [
    ("ge", 10, 5),
    ("gt", 10, 5),
    ("min_length", 10, 5),
])
def test_lowering_a_lower_bound_is_safe(name: str, old_v: int, new_v: int) -> None:
    old = field(type="int", **{name: old_v})
    new = field(type="int", **{name: new_v})
    assert _check_constraint_changes("S", "x", old, new) == []


@pytest.mark.parametrize("name,old_v,new_v", [
    ("le", 100, 50),
    ("lt", 100, 50),
    ("max_length", 100, 50),
])
def test_lowering_an_upper_bound_is_breaking(name: str, old_v: int, new_v: int) -> None:
    old = field(type="int", **{name: old_v})
    new = field(type="int", **{name: new_v})
    changes = _check_constraint_changes("S", "x", old, new)
    assert len(changes) == 1
    assert "tightened" in changes[0].reason


@pytest.mark.parametrize("name,old_v,new_v", [
    ("le", 50, 100),
    ("lt", 50, 100),
    ("max_length", 50, 100),
])
def test_raising_an_upper_bound_is_safe(name: str, old_v: int, new_v: int) -> None:
    old = field(type="int", **{name: old_v})
    new = field(type="int", **{name: new_v})
    assert _check_constraint_changes("S", "x", old, new) == []


def test_adding_a_bound_that_did_not_exist_before_is_breaking() -> None:
    # No previous ge at all -> any new ge is a new restriction.
    old = field(type="int")
    new = field(type="int", ge=5)
    changes = _check_constraint_changes("S", "x", old, new)
    assert len(changes) == 1
    assert "tightened" in changes[0].reason


def test_removing_a_bound_entirely_is_safe() -> None:
    old = field(type="int", ge=5)
    new = field(type="int")
    assert _check_constraint_changes("S", "x", old, new) == []


@pytest.mark.parametrize("name,old_v,new_v", [
    ("pattern", r"^[a-z]+$", r"^[a-z0-9]+$"),
    ("multiple_of", 5, 10),
])
def test_freeform_constraint_change_is_breaking(name: str, old_v: object, new_v: object) -> None:
    old = field(type="str" if name == "pattern" else "int", **{name: old_v})
    new = field(type="str" if name == "pattern" else "int", **{name: new_v})
    changes = _check_constraint_changes("S", "x", old, new)
    assert len(changes) == 1
    assert "changed" in changes[0].reason


@pytest.mark.parametrize("name", ["pattern", "multiple_of"])
def test_freeform_constraint_removal_is_safe(name: str) -> None:
    value = r"^[a-z]+$" if name == "pattern" else 5
    old = field(type="str" if name == "pattern" else "int", **{name: value})
    new = field(type="str" if name == "pattern" else "int")
    assert _check_constraint_changes("S", "x", old, new) == []


def test_no_constraints_either_side_is_fine() -> None:
    assert _check_constraint_changes("S", "x", field(type="int"), field(type="int")) == []


# ---------------------------------------------------------------------------
# _check_schema_fields - whole-schema field-set diff
# ---------------------------------------------------------------------------


def test_removed_field_is_breaking() -> None:
    old_fields = {"id": field(type="uuid"), "name": field(type="str")}
    new_fields = {"id": field(type="uuid")}
    changes = _check_schema_fields("S", old_fields, new_fields)
    assert len(changes) == 1
    assert changes[0].member == "name"
    assert changes[0].reason == "field was removed"


def test_new_required_field_with_no_history_is_breaking() -> None:
    old_fields: Dict[str, FieldDefinition] = {"id": field(type="uuid")}
    new_fields = {"id": field(type="uuid"), "age": field(type="int")}
    changes = _check_schema_fields("S", old_fields, new_fields)
    assert len(changes) == 1
    assert changes[0].member == "age"
    assert "required" in changes[0].reason


def test_new_optional_field_is_safe() -> None:
    old_fields: Dict[str, FieldDefinition] = {"id": field(type="uuid")}
    new_fields = {"id": field(type="uuid"), "age": field(type="int", optional=True)}
    assert _check_schema_fields("S", old_fields, new_fields) == []


def test_unchanged_fields_are_fine() -> None:
    old_fields = {"id": field(type="uuid"), "name": field(type="str")}
    new_fields = {"id": field(type="uuid"), "name": field(type="str")}
    assert _check_schema_fields("S", old_fields, new_fields) == []


def test_multiple_independent_field_changes_are_all_reported() -> None:
    old_fields = {
        "id": field(type="uuid"),
        "name": field(type="str"),
        "age": field(type="int"),
    }
    new_fields = {
        "id": field(type="uuid"),
        # "name" removed
        "age": field(type="float"),  # type changed
        "extra": field(type="str"),  # new required field
    }
    changes = _check_schema_fields("S", old_fields, new_fields)
    members = {c.member for c in changes}
    assert members == {"name", "age", "extra"}


# ---------------------------------------------------------------------------
# _check_schemas - whole-schema-set diff
# ---------------------------------------------------------------------------


def test_removed_schema_is_breaking() -> None:
    old_schemas = {"GetUserSchema": SchemaDefinition(fields={"id": field(type="uuid")})}
    new_schemas: Dict[str, SchemaDefinition] = {}
    changes = _check_schemas(old_schemas, new_schemas)
    assert len(changes) == 1
    assert changes[0].subject == "GetUserSchema"
    assert changes[0].member is None
    assert changes[0].reason == "schema was removed entirely"


def test_new_schema_is_safe() -> None:
    old_schemas: Dict[str, SchemaDefinition] = {}
    new_schemas = {"GetUserSchema": SchemaDefinition(fields={"id": field(type="uuid")})}
    assert _check_schemas(old_schemas, new_schemas) == []


def test_unchanged_schema_set_is_fine() -> None:
    schemas = {"GetUserSchema": SchemaDefinition(fields={"id": field(type="uuid")})}
    assert _check_schemas(schemas, schemas) == []


# ---------------------------------------------------------------------------
# _check_enums
# ---------------------------------------------------------------------------


def test_removed_enum_is_breaking() -> None:
    changes = _check_enums({"UserType": ["STAFF", "NORMAL"]}, {})
    assert len(changes) == 1
    assert changes[0].subject == "UserType"
    assert changes[0].member is None
    assert changes[0].reason == "enum was removed entirely"


def test_removed_enum_value_is_breaking() -> None:
    changes = _check_enums({"UserType": ["STAFF", "NORMAL"]}, {"UserType": ["STAFF"]})
    assert len(changes) == 1
    assert changes[0].subject == "UserType"
    assert changes[0].member == "NORMAL"
    assert changes[0].reason == "enum value was removed"


def test_added_enum_value_is_safe() -> None:
    changes = _check_enums({"UserType": ["STAFF"]}, {"UserType": ["STAFF", "NORMAL"]})
    assert changes == []


def test_new_enum_is_safe() -> None:
    changes = _check_enums({}, {"UserType": ["STAFF"]})
    assert changes == []


def test_reordering_enum_values_is_safe() -> None:
    changes = _check_enums({"UserType": ["STAFF", "NORMAL"]}, {"UserType": ["NORMAL", "STAFF"]})
    assert changes == []


# ---------------------------------------------------------------------------
# BreakingChange formatting - the actual message a user sees
# ---------------------------------------------------------------------------


def test_breaking_change_str_includes_field_when_present() -> None:
    change = BreakingChange("GetUserSchema", "age", "field was removed", "Add the field back.")
    text = str(change)
    assert "GetUserSchema.age" in text
    assert "field was removed" in text
    assert "Suggested fix: Add the field back." in text


def test_breaking_change_str_omits_dot_when_no_field() -> None:
    change = BreakingChange("UserType", None, "enum was removed entirely", "Restore this enum.")
    text = str(change)
    assert "UserType:" in text
    assert "UserType." not in text


def test_suggested_fix_never_asks_the_user_to_confirm() -> None:
    # Regression guard: there is no override/confirm mechanism in this tool,
    # so a suggested fix must never imply one exists.
    changes = (
        _check_schemas({"S": SchemaDefinition(fields={"id": field(type="uuid")})}, {})
        + _check_schema_fields("S", {"x": field(type="str")}, {})
        + _check_enums({"E": ["A"]}, {})
        + _check_enums({"E": ["A", "B"]}, {"E": ["A"]})
    )
    assert changes  # sanity: we actually produced some
    for change in changes:
        assert "confirm" not in change.suggested_fix.lower()


# ---------------------------------------------------------------------------
# check_and_snapshot - full integration, real files on disk
# ---------------------------------------------------------------------------


MINIMAL_YAML = """\
enums:
  UserType: [STAFF, NORMAL]

schemas:
  GetUserSchema:
    fields:
      id: {{ type: uuid }}
      age: {{ type: int{age_extra} }}
"""


def write_restfool_yaml(path: Path, age_extra: str = "") -> Path:
    path.write_text(MINIMAL_YAML.format(age_extra=age_extra))
    return path


@pytest.fixture(autouse=True)
def isolated_tracker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point compatibility.BASE_DIR at a throwaway directory, so tests never
    touch this project's own real tracker/.
    """
    monkeypatch.setattr(compatibility, "BASE_DIR", tmp_path)
    return tmp_path


def test_first_run_with_no_tracker_writes_initial_snapshot(tmp_path: Path) -> None:
    yaml_path = write_restfool_yaml(tmp_path / "restfool.yaml")

    check_and_snapshot(yaml_path)

    tracker_dir = tmp_path / "tracker"
    snapshots = list(tracker_dir.iterdir())
    assert len(snapshots) == 1
    assert (snapshots[0] / "schemas" / "get_user_schema.yaml").exists()
    assert (snapshots[0] / "enums" / "user_type.yaml").exists()


def test_rerunning_unchanged_does_not_write_a_new_snapshot(tmp_path: Path) -> None:
    yaml_path = write_restfool_yaml(tmp_path / "restfool.yaml")

    check_and_snapshot(yaml_path)
    check_and_snapshot(yaml_path)
    check_and_snapshot(yaml_path)

    tracker_dir = tmp_path / "tracker"
    assert len(list(tracker_dir.iterdir())) == 1


def test_a_safe_change_writes_a_new_snapshot(tmp_path: Path) -> None:
    # Start with an existing bound so widening it has something to widen -
    # adding a bound that didn't exist before is itself a tightening (see
    # test_adding_a_bound_that_did_not_exist_before_is_breaking), so this
    # must start non-empty to actually exercise the "safe" direction.
    yaml_path = write_restfool_yaml(tmp_path / "restfool.yaml", age_extra=", le: 100")
    check_and_snapshot(yaml_path)

    # Widen the existing bound - safe.
    write_restfool_yaml(yaml_path, age_extra=", le: 200")
    check_and_snapshot(yaml_path)

    tracker_dir = tmp_path / "tracker"
    assert len(list(tracker_dir.iterdir())) == 2


def test_a_breaking_change_raises_and_writes_nothing(tmp_path: Path) -> None:
    yaml_path = write_restfool_yaml(tmp_path / "restfool.yaml")
    check_and_snapshot(yaml_path)

    # Removing the field entirely is breaking.
    yaml_path.write_text(
        "enums:\n  UserType: [STAFF, NORMAL]\nschemas:\n  GetUserSchema:\n    fields:\n      id: { type: uuid }\n"
    )

    with pytest.raises(RestfoolCompatibilityException) as exc_info:
        check_and_snapshot(yaml_path)

    message = str(exc_info.value)
    assert "age" in message
    assert "field was removed" in message
    assert "Suggested fix" in message

    tracker_dir = tmp_path / "tracker"
    assert len(list(tracker_dir.iterdir())) == 1  # nothing new was written


def test_breaking_change_message_names_every_violation(tmp_path: Path) -> None:
    yaml_path = write_restfool_yaml(tmp_path / "restfool.yaml")
    check_and_snapshot(yaml_path)

    # Two breaking changes at once: field removed AND enum value removed.
    yaml_path.write_text(
        "enums:\n  UserType: [STAFF]\nschemas:\n  GetUserSchema:\n    fields:\n      id: { type: uuid }\n"
    )

    with pytest.raises(RestfoolCompatibilityException) as exc_info:
        check_and_snapshot(yaml_path)

    message = str(exc_info.value)
    assert "2 breaking change(s)" in message
    assert "age" in message
    assert "NORMAL" in message


def test_fixing_a_breaking_change_allows_generation_to_proceed(tmp_path: Path) -> None:
    yaml_path = write_restfool_yaml(tmp_path / "restfool.yaml")
    check_and_snapshot(yaml_path)

    yaml_path.write_text(
        "enums:\n  UserType: [STAFF, NORMAL]\nschemas:\n  GetUserSchema:\n    fields:\n      id: { type: uuid }\n"
    )
    with pytest.raises(RestfoolCompatibilityException):
        check_and_snapshot(yaml_path)

    # Revert - back to the original, compatible shape.
    write_restfool_yaml(yaml_path)
    check_and_snapshot(yaml_path)  # should not raise

    tracker_dir = tmp_path / "tracker"
    assert len(list(tracker_dir.iterdir())) == 1  # identical to the original snapshot - nothing new


def test_making_a_field_required_against_history_is_breaking(tmp_path: Path) -> None:
    yaml_path = write_restfool_yaml(tmp_path / "restfool.yaml", age_extra=", optional: true")
    check_and_snapshot(yaml_path)

    write_restfool_yaml(yaml_path)  # drops "optional: true" -> required again
    with pytest.raises(RestfoolCompatibilityException) as exc_info:
        check_and_snapshot(yaml_path)

    assert "optional to required" in str(exc_info.value)
