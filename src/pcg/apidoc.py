"""Generate the admin section of ``docs/API.md`` from the OpenAPI schema (M5.1).

``python -m pcg.apidoc`` rewrites the section between the markers; ``--check`` exits 1 when
the file is out of date (a test runs the same check). Only ``/pcg/*`` routes are rendered: the
proxy routes take provider-native bodies that OpenAPI does not describe.
"""

import argparse
import sys
from pathlib import Path
from typing import Any

BEGIN = "<!-- BEGIN GENERATED: admin API (python -m pcg.apidoc) -->"
END = "<!-- END GENERATED: admin API -->"
API_MD = Path(__file__).resolve().parents[2] / "docs" / "API.md"
PREFIX = "/pcg"


def openapi_schema() -> dict[str, Any]:
    """The schema of an app built with default settings and no database or network."""
    from pcg.admin import InvalidateRequest
    from pcg.config import Settings
    from pcg.gateway import create_app

    # No .env: the schema must not depend on the local configuration.
    settings = Settings(_env_file=None, admin_token=None, tenant_hash_salt=None)  # type: ignore[call-arg]
    schema = create_app(settings).openapi()
    # The invalidation body is validated by hand (for its error shape), so add its model here.
    schema["components"]["schemas"]["InvalidateRequest"] = InvalidateRequest.model_json_schema()
    return schema


def _type(schema: dict[str, Any]) -> str:
    if "$ref" in schema:
        return f"`{schema['$ref'].rsplit('/', 1)[-1]}`"
    if "anyOf" in schema:
        return " or ".join(_type(part) for part in schema["anyOf"])
    kind = schema.get("type", "object")
    if kind == "array":
        return f"list of {_type(schema.get('items', {}))}"
    if kind == "object" and "additionalProperties" in schema:
        return f"map of {_type(schema['additionalProperties'])}"
    return str(kind)


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def _models(schema: dict[str, Any], root: str, seen: list[str]) -> None:
    """Every model reachable from ``root``, in first-use order."""
    if root in seen:
        return
    seen.append(root)
    model = schema["components"]["schemas"][root]
    stack = list(model.get("properties", {}).values())
    while stack:
        part = stack.pop(0)
        if "$ref" in part:
            _models(schema, part["$ref"].rsplit("/", 1)[-1], seen)
        stack.extend(part.get("anyOf", []))
        if "items" in part:
            stack.append(part["items"])
        if isinstance(part.get("additionalProperties"), dict):
            stack.append(part["additionalProperties"])


def render(schema: dict[str, Any]) -> str:
    lines = [BEGIN, ""]
    used: list[str] = []
    paths = sorted(path for path in schema["paths"] if path.startswith(PREFIX))
    for path in paths:
        for method, operation in schema["paths"][path].items():
            lines.append(f"#### `{method.upper()} {path}`")
            lines.append(operation.get("summary", ""))
            lines.append("")
            params = [p for p in operation.get("parameters", []) if p["in"] in ("query", "path")]
            params = [p for p in params if p["name"] != "authorization"]
            if params:
                lines += [
                    "| Parameter | In | Type | Default | Description |",
                    "|---|---|---|---|---|",
                ]
                for param in params:
                    spec = param.get("schema", {})
                    default = spec.get("default")
                    bounds = [
                        f"{'min' if key == 'minimum' else 'max'} {spec[key]}"
                        for key in ("minimum", "maximum")
                        if key in spec
                    ]
                    description = param.get("description", "")
                    if bounds:
                        description = f"{description} ({', '.join(bounds)})".strip()
                    lines.append(
                        f"| `{param['name']}` | {param['in']} | {_type(spec)} | "
                        f"{'' if default is None else f'`{default}`'} | {_cell(description)} |"
                    )
                lines.append("")
            body = operation.get("requestBody")
            if body is not None:
                lines.append("Body: JSON object, see `InvalidateRequest`.")
                lines.append("")
                _models(schema, "InvalidateRequest", used)
            ok = operation["responses"].get("200", {})
            ref = ok.get("content", {}).get("application/json", {}).get("schema", {})
            if "$ref" in ref:
                name = ref["$ref"].rsplit("/", 1)[-1]
                lines.append(f"Returns `{name}`.")
                lines.append("")
                _models(schema, name, used)
    lines += ["### Admin models", ""]
    for name in used:
        model = schema["components"]["schemas"][name]
        note = f": {_cell(model['description'])}" if "description" in model else ""
        lines.append(f"**`{name}`**{note}")
        lines.append("")
        lines += ["| Field | Type | Description |", "|---|---|---|"]
        for field, spec in model.get("properties", {}).items():
            lines.append(f"| `{field}` | {_type(spec)} | {_cell(spec.get('description', ''))} |")
        lines.append("")
    lines.append(END)
    return "\n".join(lines)


def splice(document: str, section: str) -> str:
    start, end = document.index(BEGIN), document.index(END) + len(END)
    return document[:start] + section + document[end:]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m pcg.apidoc", description=__doc__)
    parser.add_argument("--check", action="store_true", help="exit 1 if API.md is out of date")
    parser.add_argument("--path", type=Path, default=API_MD)
    args = parser.parse_args(argv)
    current = args.path.read_text(encoding="utf-8")
    updated = splice(current, render(openapi_schema()))
    if args.check:
        if updated != current:
            print(f"{args.path} is out of date: run python -m pcg.apidoc", file=sys.stderr)
            return 1
        return 0
    args.path.write_text(updated, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
