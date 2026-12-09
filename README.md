# Restfool

Restfool is a YAML DSL -> FastAPI code generator. Describe your schemas,
enums, and API modules once in `restfool.yaml`, and Restfool generates
pydantic schemas, enums, abstract service interfaces, and versioned FastAPI
routers for you - nothing under the generated output is ever meant to be
hand-edited; regenerate it any time your schema changes.

It also tracks your schemas/enums over time under `tracker/`, and checks
every generation against the most recent snapshot for backward/forward
compatibility - a breaking change (a removed field, a tightened constraint,
a field made required) fails generation with the reason and a suggested fix,
instead of silently shipping.

## Install

```bash
pip install restfool
```

## Usage

Describe your API in `restfool.yaml`:

```yaml
enums:
  UserType: [ADMIN, MEMBER]

schemas:
  GetUserSchema:
    fields:
      id: { type: uuid }
      name: { type: str, max_length: 280 }
      user_type: { type: enum, enum: UserType }

modules:
  user:
    operations:
      get_user:
        path_params:
          user_id: { type: uuid }
        output: GetUserSchema
        http: { method: GET, path: '/{user_id}', version: '1', response_wrapper: HttpResponse }
```

Then generate:

```bash
restfool generate
```

This produces pydantic schemas, an abstract `UserServiceBase` for you to
implement, and a versioned FastAPI router under `restfool_output/` - wire
your own concrete service class into the generated `build_router_version_1`
function in your own application code.
