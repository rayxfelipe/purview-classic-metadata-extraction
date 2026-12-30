from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import os
from pathlib import Path
import re
from typing import Any

from azure.core.credentials import TokenCredential

import yaml


class ExportError(Exception):
    """An operator-actionable failure with a safe message."""


type Json = dict[str, Any]


def object_data(value: object, context: str) -> Json:
    if not isinstance(value, dict):
        raise ExportError(f"{context}: expected a JSON object")
    return value


def records(value: object, context: str) -> list[Json]:
    if not isinstance(value, list):
        raise ExportError(f"{context}: expected a JSON array")
    return [object_data(row, context) for row in value]


def required_text(value: object, context: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ExportError(f"{context}: expected nonempty text")
    return value


def collection_id(value: object, context: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", value):
        raise ExportError(f"{context}: use a valid collection ID, not a display name")
    return value


@dataclass(frozen=True)
class Settings:
    endpoint: str
    authority: str
    scope: str
    output_folder: Path | None
    expected_collections: dict[str, int | None]
    business_asset_types: tuple[str, ...]
    requests_per_second: int
    batch_size: int

    @classmethod
    def load(cls, path: Path) -> Settings:
        try:
            data = object_data(yaml.safe_load(path.read_text(encoding="utf-8-sig")), "settings")
        except yaml.YAMLError:
            raise ExportError("settings: could not parse YAML") from None
        allowed = {
            "purview_endpoint", "cloud", "purview_token_scope", "output_folder",
            "expected_collections", "business_asset_types", "requests_per_second", "batch_size",
        }
        if data.keys() - allowed:
            raise ExportError("settings: unknown field; use only the keys in settings.example.yaml")
        cloud = data.get("cloud")
        if cloud not in ("commercial", "government"):
            raise ExportError("cloud must explicitly be commercial or government")
        suffix, authority = (
            ("com", "login.microsoftonline.com") if cloud == "commercial"
            else ("us", "login.microsoftonline.us")
        )
        endpoint = required_text(data.get("purview_endpoint"), "purview_endpoint").lower()
        match = re.fullmatch(rf"https://([a-z0-9][a-z0-9-]*\.purview\.azure\.{suffix})(?:/datamap)?/?", endpoint)
        if not match:
            raise ExportError(f"purview_endpoint must be the account HTTPS endpoint for the {cloud} profile")
        scope = data.get("purview_token_scope", "https://purview.azure.net/.default" if cloud == "commercial" else None)
        scope = required_text(scope, "purview_token_scope")
        if not re.fullmatch(r"https://[a-zA-Z0-9.-]+/\.default", scope):
            raise ExportError("purview_token_scope must be an HTTPS resource followed by /.default")
        if cloud == "commercial" and scope != "https://purview.azure.net/.default":
            raise ExportError("the commercial profile requires the documented Purview token scope")

        inventory = object_data(data.get("expected_collections", {}), "expected_collections")
        for key, count in inventory.items():
            collection_id(key, "expected_collections key")
            if count is not None and (type(count) is not int or count < 0):
                raise ExportError("expected_collections values must be nonnegative counts or null for a pilot")
        types = data.get("business_asset_types", [])
        if not isinstance(types, list) or any(not isinstance(item, str) or not item.strip() for item in types):
            raise ExportError("business_asset_types must be a list of entity type names")
        folder = data.get("output_folder")
        return cls(
            f"https://{match[1]}", authority, scope,
            Path(required_text(folder, "output_folder")) if folder is not None else None,
            inventory, tuple(sorted(set(types))),
            setting_int(data, "requests_per_second", 10, 24),
            setting_int(data, "batch_size", 25, 100),
        )

    def output_root(self, settings_path: Path) -> Path:
        if self.output_folder is None or not self.output_folder.is_absolute():
            raise ExportError("run requires an explicit, approved absolute output_folder")
        target = self.output_folder.resolve()
        if not target.is_dir():
            raise ExportError("create the approved output_folder before starting the run")
        bases = (Path.cwd().resolve(), settings_path.resolve().parent, target)
        if target.is_relative_to(bases[0]) or any(
            target.is_relative_to(p) for base in bases for p in (base, *base.parents) if (p / ".git").exists()
        ):
            raise ExportError("output_folder must be outside repositories and the current working directory")
        known_sync_roots = [os.environ.get(name) for name in ("OneDrive", "OneDriveCommercial", "OneDriveConsumer")]
        if any(part.casefold().startswith("onedrive") for part in target.parts) or any(
            target.is_relative_to(Path(folder).resolve()) for folder in known_sync_roots if folder
        ):
            raise ExportError("output_folder must not be in OneDrive")
        return target


def setting_int(data: Mapping[str, object], key: str, default: int, maximum: int) -> int:
    value = data.get(key, default)
    if type(value) is not int or not 1 <= value <= maximum:
        raise ExportError(f"{key} must be an integer from 1 to {maximum}")
    return value


def service_principal(settings: Settings) -> TokenCredential:
    from azure.core.exceptions import AzureError
    from azure.identity import CertificateCredential, ClientSecretCredential

    tenant = os.environ.get("AZURE_TENANT_ID")
    client = os.environ.get("AZURE_CLIENT_ID")
    secret = os.environ.get("AZURE_CLIENT_SECRET")
    cert = os.environ.get("AZURE_CLIENT_CERTIFICATE_PATH")
    if not tenant or not client or bool(secret) == bool(cert):
        raise ExportError("set tenant ID, client ID and exactly one certificate path or client secret")
    try:
        if cert:
            return CertificateCredential(
                tenant, client, certificate_path=cert, authority=settings.authority,
                password=os.environ.get("AZURE_CLIENT_CERTIFICATE_PASSWORD"),
            )
        if secret:
            return ClientSecretCredential(tenant, client, secret, authority=settings.authority)
    except (AzureError, ValueError, OSError):
        raise ExportError("could not load the service principal credential; check the IDs and certificate settings") from None
    raise ExportError("no service principal credential configured")
