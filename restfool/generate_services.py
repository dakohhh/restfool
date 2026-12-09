"""
Generates an abstract service base class per module from the Restfool YAML
format's `modules:` section, cross-checked against its `schemas:` section.

Example (restfool.yaml):

    modules:
      user:
        operations:
          create_user:
            input: CreateUserSchema
            output: GetUserSchema
            http: { method: POST, path: /users, status: 201 }

          list_users:
            depends: { pagination: PageNumberPagination }
            params: CreateUserParamsSchema
            output: GetUserSchema
            http: { method: GET, path: /users }

          get_user:
            depends:
              current_user: CurrentUserSchema  # custom typed dep: real data, passed to the service
              rate_limit:                      # custom bare dep: a guard only, never reaches the service
            path_params:
              user_id: { type: uuid }
            output: GetUserSchema
            http: { method: GET, path: /users/{user_id} }

A `depends:` entry is one of three things:
  - `pagination: <PaginationType>` - Restfool-owned, self-contained (unchanged).
  - `<name>: <SchemaName>` - a custom dependency whose value is real business
    data (named by a `schemas:` entry); it's passed through into the service
    method, and `build_router_version_N(...)` (see generate_routers.py) takes
    a same-named `Callable[..., SchemaName]` parameter so the caller wires in
    the real implementation (e.g. an auth function) - Restfool never imports
    app code, only the schema it generated itself.
  - `<name>:` (no value) - a custom "bare" dependency: a guard/side-effect
    only (e.g. rate limiting), enforced at the router layer and never passed
    to the service, since there's no meaningful value for it to use.

Produces restfool_output/modules/<module_name>/service_base.py, e.g.:

    class UserServiceBase(ABC):
        @abstractmethod
        async def create_user(self, body: CreateUserSchema) -> GetUserSchema: ...

        @abstractmethod
        async def list_users(self, pagination: PageNumberPagination, params: CreateUserParamsSchema) -> PageNumberPaginatorResult[GetUserSchema]: ...

        @abstractmethod
        async def get_user(self, user_id: UUID) -> GetUserSchema: ...
"""
import os
import yaml
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Literal, Optional, Set

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .exceptions import RestfoolSchemaException
from .generate_schemas import FieldDefinition, SchemaDefinition, TYPE_MAP
from .utils import ensure_init_py, pascal_to_snake, snake_to_pascal

BASE_DIR: Path = Path(__file__).resolve().parent.parent

HttpMethod = Literal["GET", "POST", "PUT", "PATCH", "DELETE"]

# A `depends:`/pagination dependency type name -> where its class lives.
PAGINATION_DEPENDENCY_IMPORTS: Dict[str, str] = {
    "PageNumberPagination": "restfool_output.shared.page_number_pagination",
    "CursorPagination": "restfool_output.shared.cursor_pagination",
}

# A pagination dependency type name -> the generic list-result wrapper it pairs
# with, and where that wrapper lives. Only pagination kinds with a matching
# result-wrapper template are listed here; others are left unwrapped.
PAGINATION_RESULT_WRAPPERS: Dict[str, str] = {
    "PageNumberPagination": "PageNumberPaginatorResult",
}
PAGINATION_RESULT_IMPORTS: Dict[str, str] = {
    "PageNumberPaginatorResult": "restfool_output.shared.page_number_paginator_result",
}


class HttpSpec(BaseModel):
    """The `http:` block of an operation."""

    model_config = ConfigDict(extra="forbid")

    method: HttpMethod
    path: str
    status: int = 200
    # Which API version this operation belongs to. Routers group operations
    # by this and emit one `build_router_version_{version}(...)` per group,
    # e.g. version "1" -> served under /v1/<prefix>.
    version: str = Field(default="1", pattern=r"^[1-9]\d*$")
    # Which response-wrapper class the router layer wraps this operation's
    # result in. "HttpResponse" is the only one Restfool supports right now
    # (more may be added later); unset means the handler returns the
    # service's result as-is. Not used by the service layer itself - a
    # service always returns the domain type, routers wrap it for the HTTP layer.
    response_wrapper: Optional[Literal["HttpResponse"]] = None


class OperationDefinition(BaseModel):
    """One named operation under a module, e.g. `create_user:` or `list_users:`."""

    model_config = ConfigDict(extra="forbid")

    depends: Dict[str, Optional[str]] = {}
    params: Optional[str] = None
    input: Optional[str] = None
    output: Optional[str] = None  # None/omitted means the operation returns nothing (e.g. a delete)
    path_params: Dict[str, FieldDefinition] = {}
    http: HttpSpec


class ModuleDefinition(BaseModel):
    """One module entry, e.g. `user: { operations: {...} }`."""

    model_config = ConfigDict(extra="forbid")

    operations: Dict[str, OperationDefinition]


class RestfoolFile(BaseModel):
    """The parts of a Restfool YAML file this generator cares about: `schemas:`
    (so operations can be validated against the schemas they reference) and
    `modules:`. Other top-level keys (e.g. `version:`) are tolerated.
    """

    model_config = ConfigDict(extra="allow")

    schemas: Dict[str, SchemaDefinition] = {}
    modules: Dict[str, ModuleDefinition] = {}


@dataclass
class RenderedOperation:
    """The rendered python source pieces for one operation's method/handler.

    `params` holds "name: Type" strings for the signature; `param_names` holds
    just the bare names, in the same order, for forwarding as call arguments
    (e.g. a router handler calling `service.create_user(body)`).

    `fastapi_depends_names` marks which of those names need
    `Annotated[Type, Depends(Type)]` *when used in a FastAPI route handler*
    (`depends: { pagination: ... }`, or the `params:` query schema) - these
    are Restfool-owned types that depend on themselves, no wiring needed.

    `custom_depends_names` marks custom typed dependencies (`depends: { name:
    SchemaName }`): real business data, not owned by Restfool, so the router
    handler instead needs `Annotated[SchemaName, Depends(name)]` - depending
    on a same-named parameter that `build_router_version_N(...)` takes, wired
    in by the caller (same pattern as `service`). These ARE included in
    `params`/`param_names`, since the service method needs the value too.

    `bare_depends_names` marks custom bare dependencies (`depends: { name: }`,
    no value): a guard/side-effect only, enforced via `Annotated[<TypeVar>,
    Depends(name)]` at the router layer. These are NOT included in
    `params`/`param_names` - there's no meaningful value to pass to the
    service, and service_base.py's abstract signature stays FastAPI-free.

    None of this applies to service_base.py's plain abstract method
    signature, which only ever uses `params`/`param_names`/`return_type`.
    """

    method_name: str
    params: List[str] = field(default_factory=list)
    param_names: List[str] = field(default_factory=list)
    fastapi_depends_names: Set[str] = field(default_factory=set)
    custom_depends_names: Set[str] = field(default_factory=set)
    bare_depends_names: Set[str] = field(default_factory=set)
    return_type: str = ""
    imports: Set[str] = field(default_factory=set)


def parse_restfool_file(yaml_path: Path) -> RestfoolFile:
    """Load and validate a Restfool YAML file's `schemas:` and `modules:` sections."""
    with open(yaml_path, "r") as f:
        raw = yaml.safe_load(f)

    if not isinstance(raw, dict):
        raise RestfoolSchemaException(f"Invalid schema file '{yaml_path}': not a mapping")

    try:
        return RestfoolFile(**raw)
    except ValidationError as exc:
        raise RestfoolSchemaException(
            f"Invalid schema file '{yaml_path}':\n{exc}"
        ) from exc


def _schema_import(schema_name: str, known_schemas: Dict[str, SchemaDefinition], context: str) -> str:
    if schema_name not in known_schemas:
        raise RestfoolSchemaException(
            f"Unknown schema '{schema_name}' referenced in {context}. "
            f"Known schemas: {', '.join(sorted(known_schemas)) or '(none)'}"
        )
    module_path = f"restfool_output.schemas.{pascal_to_snake(schema_name)}"
    return f"from {module_path} import {schema_name}"


def _resolve_return_type(
    op_name: str, op: OperationDefinition, known_schemas: Dict[str, SchemaDefinition]
) -> tuple[str, Set[str]]:
    imports: Set[str] = set()

    if op.output is None:
        return_type = "None"
    else:
        imports.add(_schema_import(op.output, known_schemas, context=f"operation '{op_name}'.output"))
        return_type = op.output

    pagination_type = op.depends.get("pagination")
    if pagination_type and pagination_type in PAGINATION_RESULT_WRAPPERS:
        wrapper = PAGINATION_RESULT_WRAPPERS[pagination_type]
        imports.add(f"from {PAGINATION_RESULT_IMPORTS[wrapper]} import {wrapper}")
        return f"{wrapper}[{return_type}]", imports

    return return_type, imports


def render_operation(
    op_name: str, op: OperationDefinition, known_schemas: Dict[str, SchemaDefinition]
) -> RenderedOperation:
    """Build the params/return type/imports for one operation.

    Shared between service_base generation (which only needs the signature)
    and router generation (which also needs `param_names` to forward the
    call into a service method).
    """
    params: List[str] = []
    param_names: List[str] = []
    fastapi_depends_names: Set[str] = set()
    custom_depends_names: Set[str] = set()
    bare_depends_names: Set[str] = set()
    imports: Set[str] = set()

    # Path params first, in declared order, e.g. get_user(self, user_id: UUID)
    for field_name, field_def in op.path_params.items():
        type_info = TYPE_MAP[field_def.type]
        params.append(f"{field_name}: {type_info.py_type}")
        param_names.append(field_name)
        if type_info.import_statement:
            imports.add(type_info.import_statement)

    # Then dependencies, in declared order, e.g. list_users(self, pagination: PageNumberPagination)
    for dep_name, dep_type in op.depends.items():
        if dep_name == "pagination":
            if dep_type is None:
                raise RestfoolSchemaException(
                    f"operation '{op_name}'.depends.pagination must name a pagination type"
                )
            params.append(f"{dep_name}: {dep_type}")
            param_names.append(dep_name)
            fastapi_depends_names.add(dep_name)
            if dep_type in PAGINATION_DEPENDENCY_IMPORTS:
                imports.add(f"from {PAGINATION_DEPENDENCY_IMPORTS[dep_type]} import {dep_type}")
            continue

        if dep_type is None:
            # Bare dependency: a guard/side-effect only (e.g. rate limiting).
            # No meaningful value to pass, so the service never sees it.
            bare_depends_names.add(dep_name)
            continue

        # Custom typed dependency (e.g. auth): real business data, named by
        # a `schemas:` entry, passed through to the service like any other param.
        params.append(f"{dep_name}: {dep_type}")
        param_names.append(dep_name)
        custom_depends_names.add(dep_name)
        imports.add(_schema_import(dep_type, known_schemas, context=f"operation '{op_name}'.depends.{dep_name}"))

    # Then the query/params schema, always named `params`
    if op.params:
        params.append(f"params: {op.params}")
        param_names.append("params")
        fastapi_depends_names.add("params")
        imports.add(_schema_import(op.params, known_schemas, context=f"operation '{op_name}'.params"))

    # Then the request body schema, always named `body`
    if op.input:
        params.append(f"body: {op.input}")
        param_names.append("body")
        imports.add(_schema_import(op.input, known_schemas, context=f"operation '{op_name}'.input"))

    return_type, return_imports = _resolve_return_type(op_name, op, known_schemas)
    imports |= return_imports

    return RenderedOperation(
        method_name=op_name, params=params, param_names=param_names,
        fastapi_depends_names=fastapi_depends_names,
        custom_depends_names=custom_depends_names,
        bare_depends_names=bare_depends_names,
        return_type=return_type, imports=imports,
    )


def generate_module_service_base(
    module_name: str, module_def: ModuleDefinition, known_schemas: Dict[str, SchemaDefinition]
) -> str:
    """Render one abstract service base class as python source for a single module."""
    if not module_def.operations:
        raise RestfoolSchemaException(f"Module '{module_name}' has no 'operations'")

    rendered_ops = [
        render_operation(op_name, op_def, known_schemas)
        for op_name, op_def in module_def.operations.items()
    ]

    all_imports: Set[str] = set()
    for op in rendered_ops:
        all_imports |= op.imports

    class_name = f"{snake_to_pascal(module_name)}ServiceBase"

    header = ['"""This is auto generated by Restfool, please don\'t edit"""', "from abc import ABC, abstractmethod"]
    header.extend(sorted(all_imports))
    header.append("")
    header.append(f"class {class_name}(ABC):")

    blocks: List[str] = []
    for op in rendered_ops:
        signature = ", ".join(["self", *op.params])
        blocks.append(
            "    @abstractmethod\n"
            f"    async def {op.method_name}({signature}) -> {op.return_type}: ..."
        )

    body = "\n\n".join(blocks)

    return "\n".join(header) + "\n" + body + "\n"


def generate_module_services_from_yaml(yaml_path: Path) -> None:
    """Read a Restfool YAML file's `modules:` section and write one
    service_base.py per module under restfool_output/modules/<module_name>/.
    """
    restfool_file = parse_restfool_file(yaml_path)

    restfool_output_dir = Path(BASE_DIR, "restfool_output")
    modules_output_dir = restfool_output_dir / "modules"
    os.makedirs(modules_output_dir, exist_ok=True)

    ensure_init_py(restfool_output_dir)
    ensure_init_py(modules_output_dir)

    for module_name, module_def in restfool_file.modules.items():
        module_dir = modules_output_dir / module_name
        os.makedirs(module_dir, exist_ok=True)
        ensure_init_py(module_dir)

        source = generate_module_service_base(module_name, module_def, restfool_file.schemas)
        output_path = module_dir / "service_base.py"
        with open(output_path, "w") as f:
            f.write(source)
        print(f"Generated {output_path}")


if __name__ == "__main__":
    generate_module_services_from_yaml(Path(BASE_DIR, "restfool.yaml"))
