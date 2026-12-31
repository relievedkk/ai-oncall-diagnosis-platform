"""Resolve alert labels to metrics, logs, and ownership configuration."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

from loguru import logger

from app.config import config
from app.services.catalog_schema import load_catalog

_KNOWN_REMEDIATION_ACTIONS = {
    "restart_instance",
    "scale_out",
    "rollback_revision",
}
_DISABLED_REMEDIATION = {"enabled": False, "allowed_actions": []}


class ServiceCatalog:
    def __init__(self, path: str | None = None):
        self.path = (
            Path(path)
            if path is not None
            else config.resolve_config_path(config.service_catalog_path)
        )
        self._services: dict[str, dict[str, Any]] = {}
        self.reload()

    def reload(self) -> None:
        try:
            self._services = load_catalog(self.path)
            self.available = True
        except (OSError, ValueError, RecursionError) as exc:
            logger.error(
                "Service catalog unavailable ({}) valid catalog required", type(exc).__name__
            )
            self._services = {}
            self.available = False

    def resolve(self, labels: dict[str, str] | None) -> tuple[str, dict[str, Any]]:
        labels = labels or {}
        candidates = [
            labels.get("service", ""),
            labels.get("job", ""),
            labels.get("app", ""),
            labels.get("instance", ""),
        ]
        # Explicit service labels take priority over a shared exporter job.
        for candidate in candidates:
            if candidate:
                for name, entry in self._services.items():
                    aliases = (name, entry.get("prometheus_job", ""), *entry.get("aliases", []))
                    if any(candidate.casefold() == alias.casefold() for alias in aliases):
                        return name, dict(entry)

        fallback = next((candidate for candidate in candidates if candidate), "unknown")
        return fallback, {
            "display_name": fallback,
            "aliases": [],
            "prometheus_job": labels.get("job") or labels.get("service") or fallback,
            "metrics": {},
            "cls": {},
            "owner": "unknown",
        }

    def resolve_name(self, service_name: str) -> tuple[str, dict[str, Any]]:
        return self.resolve({"service": service_name, "job": service_name})

    def list_services(self) -> dict[str, dict[str, Any]]:
        """Return configured applications without exposing mutable catalog state."""
        return deepcopy(self._services)

    def remediation_policy(self, service_name: str) -> dict[str, Any]:
        """Return a validated service policy, defaulting to deny on ambiguity."""
        service = self._services.get(service_name)
        if not isinstance(service, dict):
            return dict(_DISABLED_REMEDIATION)

        policy = service.get("remediation")
        if not isinstance(policy, dict):
            return dict(_DISABLED_REMEDIATION)

        enabled = policy.get("enabled")
        allowed_actions = policy.get("allowed_actions")
        if not isinstance(enabled, bool) or not isinstance(allowed_actions, list):
            return dict(_DISABLED_REMEDIATION)
        if any(
            not isinstance(action, str) or action not in _KNOWN_REMEDIATION_ACTIONS
            for action in allowed_actions
        ):
            return dict(_DISABLED_REMEDIATION)

        return dict(policy)


service_catalog = ServiceCatalog()
