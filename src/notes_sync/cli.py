import json
import logging
from pathlib import Path
from typing import Annotated

import typer
from pydantic import ValidationError
from pydantic_settings import SettingsError

from notes_sync.config.settings import GlobalSettings
from notes_sync.core.logger import validate_log_path
from notes_sync.main import main as core_main
from notes_sync.main import create_diary as core_create_diary

app = typer.Typer(help="Daily Notes Sync Tool")
ConfigPath = Annotated[
    Path,
    typer.Option(
        "--config", "-c", help="Path to the JSON configuration file.",
        exists=True, file_okay=True, dir_okay=False, readable=True,
    ),
]


def load_settings(config_path: Path) -> GlobalSettings:
    """Merge JSON over environment, dotenv, and application defaults."""
    with config_path.open(encoding="utf-8") as config:
        data = json.load(config)
    if not isinstance(data, dict):
        raise ValueError("Configuration must be a JSON object")
    return GlobalSettings(**data)


@app.command()
def run(config: ConfigPath) -> None:
    """Run the sync tool with the specified configuration."""
    try:
        core_main(settings=load_settings(config))
    except ValidationError as error:
        _report_validation(error)
        raise typer.Exit(code=1)
    except Exception as e:
        typing_logger = logging.getLogger("typer")
        typing_logger.error(f"Failed to initialize application: {e}")
        raise typer.Exit(code=1)


@app.command("create-diary")
def create_diary(config: ConfigPath) -> None:
    """Create today's diary in sinks where it is missing."""
    try:
        core_create_diary(settings=load_settings(config))
    except ValidationError as error:
        _report_validation(error)
        raise typer.Exit(code=1)
    except Exception as e:
        logging.getLogger("typer").error(f"Failed to create diary: {e}")
        raise typer.Exit(code=1)


@app.command("validate-config")
def validate_config(config: ConfigPath) -> None:
    """Validate configuration without running a diary workflow."""
    try:
        settings = load_settings(config)
        validate_log_path(settings.log.file_path)
    except ValidationError as error:
        _report_validation(error)
        raise typer.Exit(code=1)
    except (OSError, ValueError, SettingsError) as error:
        logging.getLogger("typer").error("Invalid configuration: %s", error)
        raise typer.Exit(code=1)
    typer.echo("Configuration is valid.")


@app.command()
def version():
    """Show version information."""
    typer.echo("Antigravity Sync Engine v0.1.0")


def _report_validation(error: ValidationError) -> None:
    fields = [
        f"{'.'.join(map(str, item['loc']))}: {item['type']}"
        for item in error.errors(include_input=False, include_context=False)
    ]
    logging.getLogger("typer").error("Invalid configuration: %s", "; ".join(fields))


if __name__ == "__main__":
    app()
