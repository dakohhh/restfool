"""
Generates pydantic model classes from the Restfool YAML format's `schemas:` section.

Example (restfool.yaml):

    schemas:
      GetUserSchema:
        fields:
          id:   { type: uuid }
          name: { type: str, max_length: 280 }
          note: { type: str, max_length: 280, optional: true }

A field can also be a list of another schema's instances, by name:

      addresses: { type: list, items: AddressSchema }

`items` must name another entry under `schemas:`. The generated field is
typed `List[AddressSchema]`, importing that schema's own generated class.

Each schema becomes its own file under restfool_output/schemas/<snake_case_name>.py
(the class inside still keeps its original PascalCase name).
"""
import os
import yaml
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Literal, Optional, Set, Union

from pydantic import BaseModel, ConfigDict, ValidationError, model_validator

from .exceptions import RestfoolSchemaException
from .utils import ensure_init_py, pascal_to_snake

BASE_DIR: Path = Path(__file__).resolve().parent.parent

# The DSL's allowed `type:` values. "enum" is special: its python type isn't
# fixed, it's whatever `enum:` names (and must be declared in `enums:`). "list"
# is likewise special: its python type is `List[<items>]`, where `items:`
# names another schema declared under `schemas:`.
FieldType = Literal["uuid", "str", "int", "float", "bool", "datetime", "date", "enum", "list"]

# A pydantic Field(...) constraint value, as it appears in the rendered source.
ConstraintValue = Union[int, float, str]


class TypeInfo(BaseModel):
    """What a DSL `type:` name maps to in generated python source."""

    py_type: str
    import_statement: Optional[str] = None


TYPE_MAP: Dict[FieldType, TypeInfo] = {
    "uuid":     TypeInfo(py_type="UUID", import_statement="from uuid import UUID"),
    "str":      TypeInfo(py_type="str"),
    "int":      TypeInfo(py_type="int"),
    "float":    TypeInfo(py_type="float"),
    "bool":     TypeInfo(py_type="bool"),
    "datetime": TypeInfo(py_type="datetime", import_statement="from datetime import datetime"),
    "date":     TypeInfo(py_type="date", import_statement="from datetime import date"),
}


class FieldDefinition(BaseModel):
    """One field entry as written in Restfool YAML, e.g. { type: int, ge: 5, le: 60 }.

    `extra="forbid"` means an unknown key (a typo, or a constraint we don't support)
    fails validation instead of being silently ignored.
    """

    model_config = ConfigDict(extra="forbid")

    type: FieldType
    optional: bool = False
    read_only: bool = False  # metadata only, not a runtime constraint (yet)
    enum: Optional[str] = None  # the enum name, required when type == "enum"
    items: Optional[str] = None  # the referenced schema name, required when type == "list"

    # Constraints passed straight through to pydantic's Field(...)
    ge: Optional[Union[int, float]] = None
    le: Optional[Union[int, float]] = None
    gt: Optional[Union[int, float]] = None
    lt: Optional[Union[int, float]] = None
    multiple_of: Optional[Union[int, float]] = None
    max_length: Optional[int] = None
    min_length: Optional[int] = None
    pattern: Optional[str] = None

    @model_validator(mode="after")
    def _check_enum_usage(self) -> "FieldDefinition":
        if self.type == "enum" and not self.enum:
            raise ValueError("fields with type 'enum' must also set 'enum: <EnumName>'")
        if self.type != "enum" and self.enum is not None:
            raise ValueError("'enum: ...' is only valid when type is 'enum'")
        return self

    @model_validator(mode="after")
    def _check_list_usage(self) -> "FieldDefinition":
        if self.type == "list" and not self.items:
            raise ValueError("fields with type 'list' must also set 'items: <SchemaName>'")
        if self.type != "list" and self.items is not None:
            raise ValueError("'items: ...' is only valid when type is 'list'")
        return self

    def constraints(self) -> Dict[str, ConstraintValue]:
        """The subset of fields that should become Field(...) kwargs, in a fixed order.

        A `list` field skips these entirely - min_length/max_length etc. are
        scalar/string constraints, not list-length ones, so passing them
        through here would silently mean the wrong thing.
        """
        if self.type == "list":
            return {}
        constraint_names = (
            "ge", "le", "gt", "lt", "multiple_of",
            "max_length", "min_length", "pattern",
        )
        return {
            name: value
            for name in constraint_names
            if (value := getattr(self, name)) is not None
        }


class SchemaDefinition(BaseModel):
    """One schema entry as written in Restfool YAML, e.g. GetUserSchema: { fields: {...} }."""

    fields: Dict[str, FieldDefinition]


class SchemaFile(BaseModel):
    """The `enums:` and `schemas:` sections of a Restfool YAML file."""

    enums: Dict[str, List[str]] = {}
    schemas: Dict[str, SchemaDefinition]


@dataclass
class RenderedField:
    """The rendered python source for one field, plus what it needs to import."""

    line: str
    import_statement: Optional[str]
    optional: bool


def parse_schema_file(yaml_path: Path) -> SchemaFile:
    """Load and validate a Restfool YAML file's `schemas:` section."""
    with open(yaml_path, "r") as f:
        raw = yaml.safe_load(f)

    if not isinstance(raw, dict) or "schemas" not in raw:
        raise RestfoolSchemaException("Schema file must have a top-level 'schemas:' section")

    try:
        return SchemaFile(enums=raw.get("enums", {}), schemas=raw["schemas"])
    except ValidationError as exc:
        raise RestfoolSchemaException(
            f"Invalid schema file '{yaml_path}':\n{exc}"
        ) from exc


def _resolve_field_type(
    field_name: str,
    schema_name: str,
    field_def: FieldDefinition,
    known_enums: Dict[str, List[str]],
    known_schemas: Dict[str, "SchemaDefinition"],
) -> TypeInfo:
    """What python type + import a field's `type:` (scalar, enum or list) resolves to."""
    if field_def.type == "list":
        item_schema = field_def.items
        assert item_schema is not None  # guaranteed by FieldDefinition's validator
        if item_schema not in known_schemas:
            raise RestfoolSchemaException(
                f"Field '{field_name}' references unknown schema '{item_schema}' as 'items'. "
                f"Known schemas: {', '.join(sorted(known_schemas)) or '(none)'}"
            )
        if item_schema == schema_name:
            raise RestfoolSchemaException(
                f"Field '{field_name}' on schema '{schema_name}' lists itself as 'items' - "
                "a schema can't be a list of its own instances (the generated file would "
                "import itself)."
            )
        return TypeInfo(
            py_type=f"List[{item_schema}]",
            import_statement=f"from restfool_output.schemas.{pascal_to_snake(item_schema)} import {item_schema}",
        )

    if field_def.type != "enum":
        return TYPE_MAP[field_def.type]

    enum_name = field_def.enum
    assert enum_name is not None  # guaranteed by FieldDefinition's validator
    if enum_name not in known_enums:
        raise RestfoolSchemaException(
            f"Field '{field_name}' references unknown enum '{enum_name}'. "
            f"Known enums: {', '.join(sorted(known_enums)) or '(none)'}"
        )
    return TypeInfo(
        py_type=enum_name,
        import_statement=f"from restfool_output.enums.{pascal_to_snake(enum_name)} import {enum_name}",
    )


def _render_field(
    field_name: str,
    schema_name: str,
    field_def: FieldDefinition,
    known_enums: Dict[str, List[str]],
    known_schemas: Dict[str, "SchemaDefinition"],
) -> RenderedField:
    """Build the annotation + Field(...) call for one field."""
    type_info = _resolve_field_type(field_name, schema_name, field_def, known_enums, known_schemas)
    py_type = type_info.py_type

    kwargs: List[str] = [
        f"{key}={value!r}" if isinstance(value, str) else f"{key}={value}"
        for key, value in field_def.constraints().items()
    ]

    if field_def.optional:
        kwargs.insert(0, "default=None")
        annotation = f"Optional[{py_type}]"
    else:
        annotation = py_type

    field_call = f"Field({', '.join(kwargs)})" if kwargs else "Field()"

    return RenderedField(
        line=f"    {field_name}: {annotation} = {field_call}",
        import_statement=type_info.import_statement,
        optional=field_def.optional,
    )


def generate_schema_class(
    schema_name: str,
    schema_def: SchemaDefinition,
    known_enums: Dict[str, List[str]],
    known_schemas: Dict[str, SchemaDefinition],
) -> str:
    """Render one pydantic BaseModel class as python source for a single Restfool schema."""
    if not schema_def.fields:
        raise RestfoolSchemaException(f"Schema '{schema_name}' has no 'fields'")

    lines: List[str] = []
    extra_imports: Set[str] = set()
    needs_optional = False
    needs_list = False

    for field_name, field_def in schema_def.fields.items():
        rendered = _render_field(field_name, schema_name, field_def, known_enums, known_schemas)
        lines.append(rendered.line)
        if rendered.import_statement:
            extra_imports.add(rendered.import_statement)
        if rendered.optional:
            needs_optional = True
        if field_def.type == "list":
            needs_list = True

    header = ['"""This is auto generated by Restfool, please don\'t edit"""']
    typing_imports = [name for name, needed in (("Optional", needs_optional), ("List", needs_list)) if needed]
    if typing_imports:
        header.append(f"from typing import {', '.join(typing_imports)}")
    header.extend(sorted(extra_imports))
    header.append("from pydantic import BaseModel, Field")
    header.append("")
    header.append(f"class {schema_name}(BaseModel):")

    body = "\n\n".join(lines) if lines else "    pass"

    return "\n".join(header) + "\n" + body + "\n"


def generate_pydantic_schemas_from_yaml(yaml_path: Path) -> None:
    """Read a Restfool YAML file's `schemas:` section and write one pydantic model file
    per schema under restfool_output/schemas/<snake_case_name>.py
    """
    schema_file = parse_schema_file(yaml_path)

    restfool_output_dir = Path(BASE_DIR, "restfool_output")
    schemas_output_dir = restfool_output_dir / "schemas"
    os.makedirs(schemas_output_dir, exist_ok=True)

    ensure_init_py(restfool_output_dir)
    ensure_init_py(schemas_output_dir)

    for schema_name, schema_def in schema_file.schemas.items():
        source = generate_schema_class(schema_name, schema_def, schema_file.enums, schema_file.schemas)
        file_name = pascal_to_snake(schema_name)
        output_path = os.path.join(schemas_output_dir, f"{file_name}.py")
        with open(output_path, "w") as f:
            f.write(source)
        print(f"Generated {output_path}")


if __name__ == "__main__":
    generate_pydantic_schemas_from_yaml(Path(BASE_DIR, "restfool.yaml"))
