"""CLI commands for managing Basic Memory's config.json (issue #991).

Every user-facing config option previously required hand-editing ``config.json``
or knowing the ``BASIC_MEMORY_*`` env-var naming convention. This module exposes
``bm config list|get|set|unset`` for the scalar subset of ``BasicMemoryConfig``
fields, validating ``set`` through the model itself so invalid values fail with
the same Pydantic error a malformed config.json would produce.
"""

import json
import os
import types
import typing
from dataclasses import asdict, dataclass
from enum import Enum
from typing import Any

import typer
from pydantic import ValidationError
from rich.console import Console
from rich.table import Table

from basic_memory.cli.app import app
from basic_memory.config import BasicMemoryConfig, ConfigManager
from basic_memory.redaction import SECRET_FIELDS, URL_FIELDS, redact_url
from basic_memory.cli.markup import literal

console = Console()

config_app = typer.Typer(help="Manage Basic Memory's config.json settings")
app.add_typer(config_app, name="config")

# Display sentinels — kept as named constants so the CLI and its tests agree on the
# exact strings users see for masked secrets and unset values.
SECRET_MASK = "********"
NOT_SET = "(not set)"

_SCALAR_TYPES = (str, int, float, bool)
_UNION_ORIGINS = (typing.Union, types.UnionType)


# --- Configurable-field discovery ---


def _is_scalar_annotation(annotation: Any) -> bool:
    """Whether a field's type annotation is a plain scalar (or Optional/Literal/Enum of one).

    Excludes structured fields (dict, list, nested models, datetime) that need
    their own dedicated commands (e.g. `projects` -> `bm project add`) or richer
    input parsing than a single CLI string argument can offer.
    """
    origin = typing.get_origin(annotation)
    if origin in _UNION_ORIGINS:
        args = [a for a in typing.get_args(annotation) if a is not type(None)]
        return len(args) == 1 and _is_scalar_annotation(args[0])
    if origin is typing.Literal:
        return True
    if origin is not None:
        return False
    return isinstance(annotation, type) and issubclass(annotation, (*_SCALAR_TYPES, Enum))


def _configurable_fields() -> tuple[str, ...]:
    """Scalar BasicMemoryConfig fields settable via `bm config`, derived from the model."""
    return tuple(
        sorted(
            name
            for name, field in BasicMemoryConfig.model_fields.items()
            if _is_scalar_annotation(field.annotation)
        )
    )


# Derived at import time so the allowlist tracks BasicMemoryConfig automatically
# rather than drifting from a hand-maintained list.
CONFIGURABLE_FIELDS: tuple[str, ...] = _configurable_fields()


# --- Value resolution and display ---


@dataclass(frozen=True, slots=True)
class ConfigSetting:
    """One configurable setting resolved for display.

    ``value`` is already redacted and stringified for output; ``source`` is one of
    ``default`` (unset), ``file`` (present in config.json), or ``env (VAR)`` (an
    environment variable is overriding the file value, which always wins).
    """

    key: str
    value: str
    source: str


def _env_var_name(key: str) -> str:
    return f"BASIC_MEMORY_{key.upper()}"


def _redact_for_display(key: str, raw: str) -> str:
    """Mask secrets and URL credentials with the shared redaction rules (#963)."""
    if key in SECRET_FIELDS:
        return SECRET_MASK
    if key in URL_FIELDS:
        return redact_url(raw)
    return raw


def _render_value(key: str, value: Any) -> str:
    """Render an effective config value for display, masking secrets/URL credentials."""
    if value is None:
        return NOT_SET
    if isinstance(value, Enum):
        value = value.value
    return _redact_for_display(key, str(value))


def _file_keys(config_manager: ConfigManager) -> frozenset[str]:
    """Top-level keys actually present in config.json, to tell `file` from `default`.

    config.json was already parsed by ConfigManager to build the loaded config, so a
    read here does not swallow errors: if the file exists it is valid JSON, and a
    genuine read failure should surface rather than silently mislabel every setting.
    """
    config_file = config_manager.config_file
    if not config_file.exists():
        return frozenset()
    return frozenset(json.loads(config_file.read_text(encoding="utf-8")))


def _resolve_settings() -> list[ConfigSetting]:
    """Resolve every configurable setting to its effective value and source."""
    config_manager = ConfigManager()
    config = config_manager.config
    file_keys = _file_keys(config_manager)

    settings: list[ConfigSetting] = []
    for key in CONFIGURABLE_FIELDS:
        env_var = _env_var_name(key)
        if env_var in os.environ:
            source = f"env ({env_var})"
        elif key in file_keys:
            source = "file"
        else:
            source = "default"
        settings.append(
            ConfigSetting(key=key, value=_render_value(key, getattr(config, key)), source=source)
        )
    return settings


def _require_known_key(key: str) -> None:
    """Exit with guidance unless `key` is a configurable scalar setting."""
    if key not in CONFIGURABLE_FIELDS:
        console.print(f"[red]Error: '{literal(key)}' is not a recognized setting.[/red]")
        console.print("[dim]Run 'bm config list' to see all available settings.[/dim]")
        raise typer.Exit(1)


# --- Commands ---


@config_app.command("list")
def config_list(
    json_output: bool = typer.Option(False, "--json", help="Output in JSON format"),
) -> None:
    """List every configurable setting with its effective value and source."""
    settings = _resolve_settings()

    if json_output:
        print(json.dumps([asdict(setting) for setting in settings], indent=2))
        return

    table = Table(title="Basic Memory Configuration")
    table.add_column("Setting", style="cyan")
    table.add_column("Value", style="green")
    table.add_column("Source", style="yellow")
    for setting in settings:
        table.add_row(setting.key, setting.value, setting.source)
    console.print(table)


@config_app.command("get")
def config_get(
    key: str = typer.Argument(..., help="Config setting name (see 'bm config list')"),
) -> None:
    """Show the effective value of one config setting."""
    _require_known_key(key)

    config = ConfigManager().config
    console.print(f"{literal(key)} = {literal(_render_value(key, getattr(config, key)))}")

    env_var = _env_var_name(key)
    if env_var in os.environ:
        env_value = _redact_for_display(key, os.environ[env_var])
        console.print(f"[yellow]Overridden by ${literal(env_var)} = {literal(env_value)}[/yellow]")


@config_app.command("set")
def config_set(
    key: str = typer.Argument(..., help="Config setting name (see 'bm config list')"),
    value: str = typer.Argument(..., help="New value"),
) -> None:
    """Set a config value, validated through BasicMemoryConfig before writing.

    Invalid values (e.g. `cli_output_style` outside rich|plain) fail with the
    Pydantic validation error instead of being written to config.json.
    """
    _require_known_key(key)

    config_manager = ConfigManager()
    saved_value: list[Any] = []
    validation_failed = False

    def _apply(config: BasicMemoryConfig) -> bool:
        nonlocal validation_failed
        target_value = value
        # Trigger: the setting is default_project
        # Why: the model's load-time validator replaces an unknown default with the
        #      first project so stale config files still load. An explicit `set` must
        #      not get that silent substitution (#1635). A display name such as
        #      "My Project" names the same project as its key `my-project`, as in
        #      `bm project default`.
        # Outcome: the value is stored as the canonical config key, or the command
        #          exits nonzero with the known projects and config.json is untouched
        if key == "default_project":
            project_key, _ = config_manager._find_project_in_config(config, target_value)
            if project_key is None:
                console.print(
                    f"[red]Error: '{literal(target_value)}' is not a configured project.[/red]"
                )
                console.print(
                    f"[dim]Known projects: {literal(', '.join(sorted(config.projects)))}[/dim]"
                )
                validation_failed = True
                return False
            target_value = project_key

        # Validate the whole config with the candidate applied, so `value` is coerced and
        # constrained by the same rules that guard a hand-edited config.json.
        candidate = config.model_dump(mode="json")
        candidate[key] = target_value
        try:
            validated = BasicMemoryConfig.model_validate(candidate)
        except ValidationError as e:
            console.print(f"[red]Error: invalid value for '{literal(key)}':[/red]")
            console.print(f"[red]{literal(e)}[/red]")
            validation_failed = True
            return False

        setattr(config, key, getattr(validated, key))
        saved_value.append(getattr(config, key))
        return True

    # The named key is written even when its env var overrides it; every other
    # env-overridden setting keeps its on-disk value (#1631).
    result_err = config_manager.update_config(_apply, persist_env_keys={key})
    if validation_failed:
        raise typer.Exit(1)
    if result_err is not None:
        console.print(f"[red]Error: could not save config: {literal(str(result_err))}[/red]")
        raise typer.Exit(1)

    rendered_value = saved_value[0] if saved_value else getattr(config_manager.config, key)
    console.print(f"[green]{literal(key)} = {literal(_render_value(key, rendered_value))}[/green]")

    env_var = _env_var_name(key)
    if env_var in os.environ:
        console.print(
            f"[yellow]Note: ${literal(env_var)} is set and will override this file value "
            "until the environment variable is unset.[/yellow]"
        )


@config_app.command("unset")
def config_unset(
    key: str = typer.Argument(..., help="Config setting name (see 'bm config list')"),
) -> None:
    """Revert a config setting to its default value."""
    _require_known_key(key)

    config_manager = ConfigManager()
    default_value = BasicMemoryConfig.model_fields[key].get_default(call_default_factory=True)
    result_err = config_manager.update_config(
        lambda config: setattr(config, key, default_value),
        persist_env_keys={key},
    )
    if result_err is not None:
        console.print(f"[red]Error: could not save config: {literal(str(result_err))}[/red]")
        raise typer.Exit(1)

    console.print(
        f"[green]{literal(key)} reverted to default: {literal(_render_value(key, default_value))}[/green]"
    )
