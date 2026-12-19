"""QEO2 package and scoped credential commands."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from cli_core_yo.registry import CommandRegistry
    from cli_core_yo.spec import CliSpec

import typer
from cli_core_yo import ccyo_out
from cli_core_yo.spec import CommandPolicy

from dewey_service.audit import explicit_attribution_context
from dewey_service.cli._registry import REQUIRED_MUTATING
from dewey_service.cli._service import build_cli_service
from dewey_service.qeo_package_contract import PackageRegistration
from dewey_service.qeo_resolver_auth import issue_resolver_credential
from dewey_service.qeo_source import issue_source_credential


def _resolver_credential_create(
    token_output_file: Path = typer.Option(
        ..., help="New absolute private token file; never printed."
    ),
    lifetime_days: int = typer.Option(90, min=1, max=366),
) -> None:
    """Issue a local QEO2 resolver credential without configuring a running service."""
    try:
        result = issue_resolver_credential(token_output_file, lifetime_days=lifetime_days)
    except (ValueError, OSError) as exc:
        ccyo_out.error(f"Resolver credential creation failed: {exc}")
        raise typer.Exit(1) from exc
    ccyo_out.emit_json(result)


def _source_credential_create(
    token_output_file: Path = typer.Option(
        ..., help="New absolute private QEO2 source token file; never printed."
    ),
    lifetime_days: int = typer.Option(90, min=1, max=366),
) -> None:
    try:
        result = issue_source_credential(token_output_file, lifetime_days=lifetime_days)
    except (ValueError, OSError) as exc:
        ccyo_out.error(f"Source credential creation failed: {exc}")
        raise typer.Exit(1) from exc
    ccyo_out.emit_json(result)


def _package_register(
    attribution: Path = typer.Option(
        ..., help="Absolute native Attribution JSON for the initiating actor."
    ),
    manifest: Path = typer.Option(..., help="Absolute JSON manifest of existing artifact EUIDs."),
    idempotency_key: str | None = typer.Option(
        None,
        help="Optional exact owner-computed registration key; normally omit.",
    ),
) -> None:
    """Atomically register an explicit complete MultiQC package and member lineage."""
    try:
        if not manifest.is_absolute():
            raise ValueError("An absolute manifest is required")
        request = PackageRegistration.model_validate_json(manifest.read_text())
        if not attribution.is_absolute():
            raise ValueError("An absolute attribution envelope is required")
        with explicit_attribution_context(attribution):
            _, result = build_cli_service().register_qeo_package(
                request, idempotency_key=idempotency_key
            )
    except Exception as exc:
        ccyo_out.error(f"Package registration failed: {exc}")
        raise typer.Exit(1) from exc
    ccyo_out.emit_json(result)


def register(registry: CommandRegistry, spec: CliSpec) -> None:
    """Register QEO2 package and scoped credential commands."""

    _ = spec
    registry.add_command(
        "qeo",
        "resolver-credential-create",
        _resolver_credential_create,
        help_text="Create a dedicated resolver token in a new private local file.",
        policy=CommandPolicy(runtime_guard="exempt", mutates_state=True, supports_json=True),
    )
    registry.add_command(
        "qeo",
        "source-credential-create",
        _source_credential_create,
        help_text="Create a scoped QEO2 internal MultiQC source credential in a private file.",
        policy=CommandPolicy(runtime_guard="exempt", mutates_state=True, supports_json=True),
    )
    registry.add_command(
        "qeo",
        "package-register",
        _package_register,
        help_text="Register a complete MultiQC package of existing Dewey artifacts.",
        policy=REQUIRED_MUTATING,
    )


__all__ = ["register"]
