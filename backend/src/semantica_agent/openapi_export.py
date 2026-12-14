"""Deterministic OpenAPI schema exporter for frontend contract type generation."""

import argparse
import json
from pathlib import Path
from typing import Any

from semantica_agent.app import create_app
from semantica_agent.config import Settings


def build_openapi_document() -> dict[str, Any]:
    """Generate the FastAPI OpenAPI document using an isolated test Settings instance."""
    settings = Settings(
        app_env="test",
        app_version="0.1.0",
        git_sha="contract",
        database_url="sqlite:///:memory:",
    )
    app = create_app(settings)
    return app.openapi()


def export_openapi_schema(output_path: Path) -> Path:
    """Write deterministic formatted OpenAPI JSON to output_path."""
    doc = build_openapi_document()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return output_path


def main() -> None:
    parser = argparse.ArgumentParser(description="Export Semantica OpenAPI schema")
    parser.add_argument(
        "output",
        nargs="?",
        default="../web/contract/openapi.json",
        help="Target path for openapi.json",
    )
    args = parser.parse_args()
    written = export_openapi_schema(Path(args.output))
    print(f"Exported OpenAPI schema to {written}")


if __name__ == "__main__":
    main()
