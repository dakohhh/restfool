"""The `restfool` command: runs every generator, in dependency order, against
a Restfool YAML file.

    restfool generate                      # reads ./restfool.yaml
    restfool generate path/to/restfool.yaml

Order matters: shared infra and enums first (schemas may reference enums),
then schemas (services/routers reference schemas), then services, then
routers (routers reference the service_base.py services generates).

Before any of that, `check_and_snapshot` compares restfool.yaml's `schemas:`
and `enums:` against the most recently tracked snapshot (see
compatibility.py) and aborts generation if it finds a backward/forward-
incompatible change.
"""
from importlib import metadata
from pathlib import Path

import typer

from .compatibility import check_and_snapshot
from .exceptions import RestfoolException
from .generate_enums import generate_enums_from_yaml
from .generate_routers import generate_module_routers_from_yaml
from .generate_schemas import generate_pydantic_schemas_from_yaml
from .generate_services import generate_module_services_from_yaml
from .generate_shared import generate_shared_output

app = typer.Typer()


@app.command()
def generate(
    yaml_path: Path = typer.Argument(
        Path("restfool.yaml"), help="Path to the Restfool schema YAML file."
    ),
) -> None:
    """Generate restfool_output/ from a Restfool YAML file."""
    try:
        check_and_snapshot(yaml_path)
    except RestfoolException as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1)

    generate_enums_from_yaml(yaml_path)
    generate_shared_output()
    generate_pydantic_schemas_from_yaml(yaml_path)
    generate_module_services_from_yaml(yaml_path)
    generate_module_routers_from_yaml(yaml_path)


@app.command()
def version() -> None:
    """Print the installed restfool version."""
    typer.echo(metadata.version("restfool"))


def main() -> None:
    app()


if __name__ == "__main__":
    main()
