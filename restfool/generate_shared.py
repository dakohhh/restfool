"""
Renders the "shared infra" Jinja templates (pagination helpers, the HTTP
response wrapper, the versioned router base class) that generated
schemas/services/routers depend on, into restfool_output/shared/.

None of these templates take variables yet, so rendering is just running them
through Jinja for consistency with the rest of the pipeline (main.py).
"""
import os
from pathlib import Path
from typing import Dict

from jinja2 import Environment, FileSystemLoader

from .utils import ensure_init_py

BASE_DIR: Path = Path(__file__).resolve().parent.parent
TEMPLATE_DIR: Path = Path(__file__).resolve().parent / "templates"

# template path (relative to templates/) -> output filename under restfool_output/shared/
SHARED_TEMPLATES: Dict[str, str] = {
    "http_response_wrapper.j2": "http_response_wrapper.py",
    "pagination/page_number_pagniator_schema.j2": "page_number_pagination.py",
    "pagination/page_number_paginator_result.j2": "page_number_paginator_result.py",
    "pagination/cursor_paginaton_schema.j2": "cursor_pagination.py",
    "version_router.j2": "version_router.py",
}


def generate_shared_output() -> None:
    """Render every template in SHARED_TEMPLATES into restfool_output/shared/."""
    jinja_environment = Environment(loader=FileSystemLoader(TEMPLATE_DIR))

    shared_output_dir = Path(BASE_DIR, "restfool_output", "shared")
    os.makedirs(shared_output_dir, exist_ok=True)

    ensure_init_py(Path(BASE_DIR, "restfool_output"))
    ensure_init_py(shared_output_dir)

    for template_name, output_filename in SHARED_TEMPLATES.items():
        template = jinja_environment.get_template(template_name)
        rendered = template.render()

        output_path = shared_output_dir / output_filename
        with open(output_path, "w") as f:
            f.write(rendered)
        print(f"Generated {output_path}")


if __name__ == "__main__":
    generate_shared_output()
