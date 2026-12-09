"""
Generates a versioned FastAPI router per module from the Restfool YAML
format's `modules:` section.

Example (restfool.yaml):

    modules:
      user:
        operations:
          create_user:
            input: CreateUserSchema
            output: GetUserSchema
            http: { method: POST, path: '', status: 201, version: '1' }

          get_user:
            path_params:
              user_id: { type: uuid }
            output: GetUserSchema
            http: { method: GET, path: '/{user_id}', version: '1' }

Produces restfool_output/modules/<module_name>/routers/router_base.py, with
one `build_router_version_{N}(service, prefix, tags) -> VersionRouter`
function per distinct `http.version` used by that module's operations:

    def build_router_version_1(
        service: type[UserServiceBase],
        prefix: str = "user",
        tags: Optional[List[Union[str, Enum]]] = None,
    ) -> VersionRouter:
        router = VersionRouter(version="1", path=prefix, tags=tags)

        @router.post('', status_code=201)
        async def create_user(
            body: CreateUserSchema,
            service: Annotated[UserServiceBase, Depends(service)],
        ) -> GetUserSchema:
            return await service.create_user(body)

        ...

        return router

`prefix` defaults to the module's own name, but can be overridden (e.g.
prefix="users") since it's just the path segment VersionRouter composes
into `/v{version}/{prefix}`. An operation's `http.path` is relative to it
(e.g. prefix="users" + path='' -> /v1/users).

`service` on `build_router_version_1` is the concrete CLASS, not an
instance - passed in at wiring time, e.g. `build_router_version_1(service=RealUserService, ...)`.
Every handler then resolves its own instance via `Annotated[UserServiceBase,
Depends(service)]`, so FastAPI constructs a fresh one per request (letting
the concrete class's own __init__ dependencies, e.g. a DB session, resolve
per-request too) instead of reusing one instance forever. Nothing under
restfool_output/ is ever meant to be hand-edited, including this file - the
concrete class lives entirely in your own app code:

    app.include_router(
        build_router_version_1(service=RealUserService, prefix="users", tags=["Users"])
    )

A custom `depends:` entry (anything other than `pagination`) gets the same
treatment as `service`: it becomes a same-named parameter on
`build_router_version_N`, wired in by the caller, so restfool_output/ never
imports app code.

Every dependency provider must be async (same convention as every service
method and Restfool-generated function) - typed as `Callable[..., Coroutine[Any,
Any, T]]`, what calling an async function actually, statically, returns. A
sync provider is a type error, on purpose: there's no `Union`/"maybe sync"
escape hatch, because that ambiguity is exactly what breaks TypeVar
inference for the bare case below.

  - Typed (`depends: { current_user: CurrentUserSchema }`) -> the parameter
    is `Callable[..., Coroutine[Any, Any, CurrentUserSchema]]`; the handler
    depends on it by name (`Annotated[CurrentUserSchema,
    Depends(current_user)]`) and forwards the resolved value into the
    service method, same as any other argument.

  - Bare (`depends: { rate_limit: }`, no value) -> a guard/side-effect only.
    Its real return type isn't named in the DSL, so a module-level `TypeVar`
    stands in for it (`RateLimitT`); the parameter is `Callable[...,
    Coroutine[Any, Any, RateLimitT]]`, and mypy binds `RateLimitT` from
    whatever's actually passed in at the call site - this only unifies
    cleanly because there's no `Union` branch to disambiguate against (an
    earlier `Union[T, Coroutine[Any, Any, T]]` "maybe sync" attempt made
    mypy infer `Never` instead). The service never sees the value either way.

    app.include_router(
        build_router_version_1(
            service=RealUserService,
            current_user=get_current_user,  # async def get_current_user(...) -> CurrentUserSchema
            rate_limit=my_rate_limiter,      # async def my_rate_limiter(...) -> None
            prefix="users",
            tags=["Users"],
        )
    )
"""
import os
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from .exceptions import RestfoolSchemaException
from .generate_schemas import SchemaDefinition
from .generate_services import (
    ModuleDefinition,
    OperationDefinition,
    RenderedOperation,
    parse_restfool_file,
    render_operation,
)
from .utils import ensure_init_py, snake_to_pascal, snake_to_sentence

BASE_DIR: Path = Path(__file__).resolve().parent.parent

VERSION_ROUTER_IMPORT = "from restfool_output.shared.version_router import VersionRouter"
COMMON_ROUTER_IMPORTS: Set[str] = {
    VERSION_ROUTER_IMPORT,
    "from enum import Enum",
    "from typing import Annotated, Any, Callable, Coroutine, List, Optional, TypeVar, Union",
    # ^ Any/TypeVar are only actually used when a module has custom `depends:`
    # entries - always importing them keeps this set simple; unused imports
    # aren't flagged by mypy --strict.
    "from fastapi import Depends",
}

# A `response_wrapper:` name -> where its class lives. "HttpResponse" is the
# only one Restfool supports right now; more may be added here later.
RESPONSE_WRAPPER_IMPORTS: Dict[str, str] = {
    "HttpResponse": "restfool_output.shared.http_response_wrapper",
}


def _service_class_name(module_name: str) -> str:
    return f"{snake_to_pascal(module_name)}ServiceBase"


def _bare_dep_type_var(dep_name: str) -> str:
    """The module-level TypeVar name standing in for a bare dep's real (DSL-unnamed) type."""
    return f"{snake_to_pascal(dep_name)}T"


def _dependency_callable_type(type_str: str) -> str:
    """The type a wired-in dependency callable is declared as on build_router_version_N.

    Every dependency provider must be async - `Coroutine[Any, Any, T]` is
    what calling an async function actually, statically, returns.
    """
    return f"Callable[..., Coroutine[Any, Any, {type_str}]]"


def _register_version_dependency(
    version_typed_deps: Dict[str, Dict[str, str]],
    version_bare_deps: Dict[str, Set[str]],
    module_name: str,
    version: str,
    dep_name: str,
    dep_type: Optional[str],
) -> None:
    """Record one operation's custom dependency against its version group,
    checking it against every other operation already seen for that version -
    they all share one build_router_version_N(...) wiring parameter, so a
    dependency must mean the same thing (typed the same, or bare) everywhere
    it's used within a version.
    """
    if dep_type is not None:
        if dep_name in version_bare_deps[version]:
            raise RestfoolSchemaException(
                f"Module '{module_name}' version '{version}': dependency '{dep_name}' is bare "
                "('depends: { " + dep_name + ": }') in one operation and typed "
                f"('{dep_type}') in another - it must be consistent within a version."
            )
        existing = version_typed_deps[version].get(dep_name)
        if existing is not None and existing != dep_type:
            raise RestfoolSchemaException(
                f"Module '{module_name}' version '{version}': dependency '{dep_name}' is typed "
                f"'{existing}' in one operation and '{dep_type}' in another - it must be "
                "consistent within a version."
            )
        version_typed_deps[version][dep_name] = dep_type
    else:
        if dep_name in version_typed_deps[version]:
            raise RestfoolSchemaException(
                f"Module '{module_name}' version '{version}': dependency '{dep_name}' is typed "
                f"('{version_typed_deps[version][dep_name]}') in one operation and bare in "
                "another - it must be consistent within a version."
            )
        version_bare_deps[version].add(dep_name)


def _render_route(
    op_name: str,
    op: OperationDefinition,
    rendered: RenderedOperation,
    service_class: str,
) -> Tuple[str, Set[str]]:
    """Render one route (decorator + handler) and the extra imports it needs."""
    imports: Set[str] = set()

    decorator_args = [repr(op.http.path)]
    if op.http.status != 200:
        decorator_args.append(f"status_code={op.http.status}")

    wrapper = op.http.response_wrapper
    if wrapper:
        imports.add(f"from {RESPONSE_WRAPPER_IMPORTS[wrapper]} import {wrapper}")
        return_type = f"{wrapper}[{rendered.return_type}]"
        decorator_args.append(f"response_model={return_type}")
    else:
        return_type = rendered.return_type

    decorator = f"    @router.{op.http.method.lower()}({', '.join(decorator_args)})"

    # A `depends:` entry (e.g. pagination) or the `params:` query schema needs
    # Annotated[Type, Depends(Type)] so FastAPI decomposes its fields into
    # query params - service_base.py's abstract signature intentionally has
    # no such default. A custom typed dep instead depends on the same-named
    # build_router_version_N parameter (Depends(name), not Depends(Type)),
    # since Restfool doesn't own its implementation - same pattern as `service`.
    signature_params = []
    for name, param in zip(rendered.param_names, rendered.params):
        if name in rendered.fastapi_depends_names:
            _, _, type_str = param.partition(": ")
            signature_params.append(f"{name}: Annotated[{type_str}, Depends({type_str})]")
        elif name in rendered.custom_depends_names:
            _, _, type_str = param.partition(": ")
            signature_params.append(f"{name}: Annotated[{type_str}, Depends({name})]")
        else:
            signature_params.append(param)

    # A bare dep (`depends: { name: }`) is a guard only - its value never
    # reaches the service, so it's not in rendered.params at all; its type is
    # whatever TypeVar build_router_version_N binds for this name.
    for bare_name in sorted(rendered.bare_depends_names):
        type_var_name = _bare_dep_type_var(bare_name)
        signature_params.append(f"{bare_name}: Annotated[{type_var_name}, Depends({bare_name})]")

    # `service` resolves a fresh instance per request via Depends on the
    # concrete class that build_router_version_N itself was called with.
    signature_params.append(f"service: Annotated[{service_class}, Depends(service)]")
    handler_params = ", ".join(signature_params)
    call_args = ", ".join(rendered.param_names)

    if wrapper:
        message = snake_to_sentence(op_name)
        body = (
            f"        result = await service.{op_name}({call_args})\n"
            f"        return {wrapper}(message={message!r}, data=result, status_code={op.http.status})"
        )
    else:
        body = f"        return await service.{op_name}({call_args})"

    source = (
        f"{decorator}\n"
        f"    async def {op_name}({handler_params}) -> {return_type}:\n"
        f"{body}"
    )
    return source, imports


def generate_module_router_source(
    module_name: str, module_def: ModuleDefinition, known_schemas: Dict[str, SchemaDefinition]
) -> str:
    """Render restfool_output/modules/<module_name>/routers/router_base.py as python source."""
    if not module_def.operations:
        raise RestfoolSchemaException(f"Module '{module_name}' has no 'operations'")

    service_class = _service_class_name(module_name)

    all_imports: Set[str] = set(COMMON_ROUTER_IMPORTS)
    all_imports.add(f"from restfool_output.modules.{module_name}.service_base import {service_class}")

    # Render every operation's route first (collecting imports as we go),
    # grouped by version - the header can only be built once all imports,
    # including ones a response_wrapper pulls in, are known. Also aggregate
    # each version's custom dependencies: every operation in a version shares
    # one build_router_version_N(...) wiring parameter per dependency name,
    # so they're collected (and cross-checked for consistency) across all of
    # that version's operations here, not per-operation.
    by_version: Dict[str, List[str]] = defaultdict(list)
    version_typed_deps: Dict[str, Dict[str, str]] = defaultdict(dict)
    version_bare_deps: Dict[str, Set[str]] = defaultdict(set)
    for op_name, op_def in module_def.operations.items():
        rendered = render_operation(op_name, op_def, known_schemas)
        all_imports |= rendered.imports

        version = op_def.http.version
        for dep_name in rendered.custom_depends_names:
            dep_type = op_def.depends[dep_name]
            assert dep_type is not None  # guaranteed: custom_depends_names only holds typed deps
            _register_version_dependency(
                version_typed_deps, version_bare_deps, module_name, version, dep_name, dep_type
            )
        for dep_name in rendered.bare_depends_names:
            _register_version_dependency(
                version_typed_deps, version_bare_deps, module_name, version, dep_name, None
            )

        route_source, route_imports = _render_route(op_name, op_def, rendered, service_class)
        all_imports |= route_imports
        by_version[op_def.http.version].append(route_source)

    header = ['"""This is auto generated by Restfool, please don\'t edit"""']
    header.extend(sorted(all_imports))

    all_bare_dep_names: Set[str] = set().union(*version_bare_deps.values()) if version_bare_deps else set()
    if all_bare_dep_names:
        header.append("")
        header.extend(
            f'{_bare_dep_type_var(name)} = TypeVar("{_bare_dep_type_var(name)}")'
            for name in sorted(all_bare_dep_names)
        )

    functions: List[str] = []
    for version in sorted(by_version, key=int):
        dep_params: List[str] = []
        for dep_name, dep_type in sorted(version_typed_deps[version].items()):
            dep_params.append(f"    {dep_name}: {_dependency_callable_type(dep_type)},")
        for dep_name in sorted(version_bare_deps[version]):
            dep_params.append(f"    {dep_name}: {_dependency_callable_type(_bare_dep_type_var(dep_name))},")

        lines = [
            f"def build_router_version_{version}(",
            f"    service: type[{service_class}],",
            *dep_params,
            f"    prefix: str = {module_name!r},",
            "    tags: Optional[List[Union[str, Enum]]] = None,",
            ") -> VersionRouter:",
            f'    router = VersionRouter(version="{version}", path=prefix, tags=tags)',
            "",
        ]
        for route_source in by_version[version]:
            lines.append(route_source)
            lines.append("")
        lines.append("    return router")
        functions.append("\n".join(lines))

    return "\n".join(header) + "\n\n\n" + "\n\n\n".join(functions) + "\n"


def generate_module_routers_from_yaml(yaml_path: Path) -> None:
    """Read a Restfool YAML file's `modules:` section and write one
    routers/router_base.py per module under restfool_output/modules/<module_name>/.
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

        routers_dir = module_dir / "routers"
        os.makedirs(routers_dir, exist_ok=True)
        ensure_init_py(routers_dir)

        source = generate_module_router_source(module_name, module_def, restfool_file.schemas)
        output_path = routers_dir / "router_base.py"
        with open(output_path, "w") as f:
            f.write(source)
        print(f"Generated {output_path}")


if __name__ == "__main__":
    generate_module_routers_from_yaml(Path(BASE_DIR, "restfool.yaml"))
