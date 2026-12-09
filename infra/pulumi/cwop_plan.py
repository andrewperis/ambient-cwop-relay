"""Offline validation and a reviewable resource graph for CWOP relay infrastructure.

This module is deliberately independent of Pulumi and Google SDK imports so that
configuration failure cases and the complete intended graph can be checked offline.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Mapping

_PROJECT_ID = re.compile(r"[a-z][a-z0-9-]{4,28}[a-z0-9]\Z")
DEFAULT_COLLECTION = "cwop_dry_run_state"
_MAC = re.compile(r"[0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5}\Z")
_UUID_HEX = re.compile(r"[0-9a-f]{32}\Z")
_COLLECTION = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,99}\Z")
_SECRET = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,254}\Z")
_SECRET_VERSION = re.compile(r"[1-9][0-9]{0,19}\Z")
_STATION = re.compile(r"[A-Z0-9]{3,6}\Z")
_OPERATOR_PRINCIPAL = re.compile(
    r"(?:user:[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}|"
    r"serviceAccount:[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.iam\.gserviceaccount\.com)\Z"
)
_AR_HOST = re.compile(r"[a-z]+(?:-[a-z]+[0-9]+)?-docker\.pkg\.dev\Z")
_IMAGE_COMPONENT = re.compile(r"[a-z0-9]+(?:[._-][a-z0-9]+)*\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_STAGING_CONFIRMATION = "I_APPROVE_STAGING_AMBIENT_READS_AND_DRY_RUN_WRITES"
_MANUAL_PREVIEW_CONFIRMATION = "I_APPROVE_MANUAL_PREVIEW_AMBIENT_READ_AND_DRY_RUN_STATE_WRITE"
_MANUAL_DISABLE_CONFIRMATION = "I_APPROVE_MANUAL_PREVIEW_DISABLE"
_NEVER_ACCEPT = {"enable_transmission", "transmit_enabled", "cwop_endpoint",
                 "cwop_server", "cwop_passcode", "aprs_passcode"}


@dataclass(frozen=True)
class DeploymentConfig:
    project: str
    region: str
    firestore_location: str
    image: str
    stage: str
    station_id: str
    station_mac: str
    latitude: float
    longitude: float
    max_age_seconds: int
    request_timeout_seconds: float
    state_collection: str
    state_store_id: str
    ambient_api_secret: str
    ambient_api_secret_version: str
    ambient_application_secret: str
    ambient_application_secret_version: str
    operator_principal: str | None


REQUIRED = (
    "project", "region", "firestore_location", "image", "station_id",
    "station_mac", "latitude", "longitude", "max_age_seconds",
    "request_timeout_seconds", "state_collection", "state_store_id",
    "ambient_api_secret", "ambient_api_secret_version",
    "ambient_application_secret", "ambient_application_secret_version",
)


def _number(value: Any, name: str, *, integer: bool = False) -> float | int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be numeric")
    if integer and not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    return int(value) if integer else float(value)


def _approved_image(image: Any, expected_project: str) -> bool:
    """Accept only a digest-pinned image under this project's Artifact Registry path."""
    if not isinstance(image, str) or image.count("@sha256:") != 1:
        return False
    reference, digest = image.rsplit("@sha256:", 1)
    if not _SHA256.fullmatch(digest) or "@" in reference:
        return False
    parts = reference.split("/")
    if len(parts) < 4:
        return False
    registry, project, *repository_and_image = parts
    if not _AR_HOST.fullmatch(registry) or project != expected_project:
        return False
    return all(_IMAGE_COMPONENT.fullmatch(part) for part in repository_and_image)


def load_config(values: Mapping[str, Any]) -> DeploymentConfig:
    """Validate an explicit mapping; absent values never inherit unsafe guesses."""
    if not isinstance(values, Mapping):
        raise ValueError("configuration must be a mapping")
    allowed = set(REQUIRED) | {"deployment_stage", "staging_approval",
                               "manual_preview_approval", "manual_disable_approval",
                               "operator_principal"}
    unknown = set(values) - allowed
    if unknown or _NEVER_ACCEPT.intersection(values):
        raise ValueError("unknown, transmission, and CWOP endpoint configuration is unsupported")
    missing = [name for name in REQUIRED if name not in values or values[name] in (None, "")]
    if missing:
        raise ValueError("missing required configuration: " + ", ".join(missing))
    project = values["project"]
    if not isinstance(project, str) or not _PROJECT_ID.fullmatch(project):
        raise ValueError("project must be an explicit Google Cloud project ID")
    region, firestore_location = values["region"], values["firestore_location"]
    if not isinstance(region, str) or not re.fullmatch(r"[a-z]+-[a-z]+[0-9]+", region):
        raise ValueError("region must be an explicit Google Cloud region")
    if not isinstance(firestore_location, str) or not re.fullmatch(r"[a-z0-9-]{2,32}", firestore_location):
        raise ValueError("firestore_location must be an explicit Firestore location")
    image = values["image"]
    if not _approved_image(image, project):
        raise ValueError("image must be an immutable sha256 digest in the approved project Artifact Registry")
    stage = values.get("deployment_stage", "disabled")
    if stage not in ("disabled", "staging", "manual-preview", "manual-disabled"):
        raise ValueError("deployment_stage must be disabled, staging, manual-preview, or manual-disabled; live is not supported")
    if stage == "staging" and values.get("staging_approval") != _STAGING_CONFIRMATION:
        raise ValueError("staging requires explicit approval for live Ambient reads and dry-run Firestore writes")
    operator_principal = None
    if stage == "manual-preview":
        if values.get("manual_preview_approval") != _MANUAL_PREVIEW_CONFIRMATION:
            raise ValueError("manual-preview requires explicit approval for one manual Ambient read and dry-run state write")
        if "manual_disable_approval" in values:
            raise ValueError("manual-preview must not include manual-disabled confirmation")
        if "staging_approval" in values:
            raise ValueError("manual-preview must not include staging approval")
        operator_principal = values.get("operator_principal")
        if (not isinstance(operator_principal, str)
                or not _OPERATOR_PRINCIPAL.fullmatch(operator_principal)):
            raise ValueError("manual-preview requires one explicitly named user or service-account principal")
    elif stage == "manual-disabled":
        if values.get("manual_disable_approval") != _MANUAL_DISABLE_CONFIRMATION:
            raise ValueError("manual-disabled requires explicit disable confirmation")
        if "operator_principal" in values or "manual_preview_approval" in values:
            raise ValueError("manual-disabled must not retain a manual-preview operator grant")
        if "staging_approval" in values:
            raise ValueError("manual-disabled must not include staging approval")
    elif ("operator_principal" in values or "manual_preview_approval" in values
          or "manual_disable_approval" in values):
        raise ValueError("manual-preview approval, principal, and disable confirmation are only valid for manual stages")
    station_id = values["station_id"]
    if not isinstance(station_id, str) or not _STATION.fullmatch(station_id):
        raise ValueError("station_id is invalid")
    station_mac = values["station_mac"]
    if not isinstance(station_mac, str) or not _MAC.fullmatch(station_mac):
        raise ValueError("station_mac must be explicitly pinned as six colon-separated octets")
    lat = _number(values["latitude"], "latitude")
    lon = _number(values["longitude"], "longitude")
    if not -90 <= lat <= 90 or not -180 <= lon <= 180:
        raise ValueError("station coordinates are out of range")
    age = _number(values["max_age_seconds"], "max_age_seconds", integer=True)
    timeout = _number(values["request_timeout_seconds"], "request_timeout_seconds")
    if not 1 <= age <= 600 or not 0.1 <= timeout <= 10:
        raise ValueError("age or request timeout is outside the service contract")
    collection = values["state_collection"]
    if not isinstance(collection, str) or not _COLLECTION.fullmatch(collection):
        raise ValueError("state_collection is invalid")
    store_id = values["state_store_id"]
    if not isinstance(store_id, str) or not _UUID_HEX.fullmatch(store_id):
        raise ValueError("state_store_id must be an explicitly configured 32-character lowercase hex incarnation")
    secret_names = (values["ambient_api_secret"], values["ambient_application_secret"])
    if any(not isinstance(s, str) or not _SECRET.fullmatch(s) for s in secret_names):
        raise ValueError("Ambient Secret Manager secret names are invalid")
    if secret_names[0] == secret_names[1]:
        raise ValueError("Ambient API and application credentials must use separate secrets")
    secret_versions = (values["ambient_api_secret_version"],
                       values["ambient_application_secret_version"])
    if any(not isinstance(v, str) or not _SECRET_VERSION.fullmatch(v)
           for v in secret_versions):
        raise ValueError("Ambient credentials require explicit numeric Secret Manager versions")
    return DeploymentConfig(
        project, region, firestore_location, image, stage, station_id,
        station_mac.lower(), lat, lon, age, timeout, collection, store_id,
        secret_names[0], secret_versions[0], secret_names[1], secret_versions[1],
        operator_principal,
    )


def resource_graph(config: DeploymentConfig) -> list[dict[str, Any]]:
    """Describe all resources and security-relevant settings without cloud access."""
    base = [
        ("api-run", "gcp:projects/service:Service", []),
        *([] if config.stage in ("manual-preview", "manual-disabled") else
          [("api-scheduler", "gcp:projects/service:Service", [])]),
        ("api-firestore", "gcp:projects/service:Service", []),
        ("api-secretmanager", "gcp:projects/service:Service", []),
        ("api-iam", "gcp:projects/service:Service", []),
        ("firestore-default", "gcp:firestore/database:Database", ["api-firestore"]),
        ("runtime-identity", "gcp:serviceaccount/account:Account", ["api-iam"]),
        *([] if config.stage in ("manual-preview", "manual-disabled") else
          [("scheduler-identity", "gcp:serviceaccount/account:Account", ["api-iam"])]),
        ("runtime-state-role", "gcp:projects/iAMCustomRole:IAMCustomRole", ["api-iam"]),
        ("runtime-state-binding", "gcp:projects/iAMMember:IAMMember", ["runtime-state-role", "runtime-identity"]),
        ("bootstrap-state-role", "gcp:projects/iAMCustomRole:IAMCustomRole", ["api-iam"]),
        ("runtime-api-secret-access", "gcp:secretmanager/secretIamMember:SecretIamMember", ["api-secretmanager", "runtime-identity"]),
        ("runtime-application-secret-access", "gcp:secretmanager/secretIamMember:SecretIamMember", ["api-secretmanager", "runtime-identity"]),
        ("private-cloud-run", "gcp:cloudrunv2/service:Service", ["api-run", "firestore-default", "runtime-identity", "runtime-state-binding", "runtime-api-secret-access", "runtime-application-secret-access"]),
        *(([("manual-operator-private-invoker", "gcp:cloudrunv2/serviceIamMember:ServiceIamMember", ["private-cloud-run"])]
           if config.stage == "manual-preview" else
           ([] if config.stage == "manual-disabled" else
           [("scheduler-private-invoker", "gcp:cloudrunv2/serviceIamMember:ServiceIamMember", ["private-cloud-run", "scheduler-identity"]),
            ("paused-scheduler", "gcp:cloudscheduler/job:Job", ["api-scheduler", "private-cloud-run", "scheduler-identity", "scheduler-private-invoker"])]))),
    ]
    return [{"name": n, "type": t, "depends_on": d} for n, t, d in base]


def safe_summary(config: DeploymentConfig) -> dict[str, Any]:
    """Return safe defaults without exposing station details, names, or secret values."""
    return {
        "project": config.project,
        "region": config.region,
        "firestore_location": config.firestore_location,
        "stage": config.stage,
        "cloud_run": {"private_iam": True, "min_instances": 0, "max_instances": 1,
                      "max_concurrency": 1},
        "service_enabled": config.stage in ("staging", "manual-preview"),
        "dry_run_enabled": config.stage in ("staging", "manual-preview"),
        "scheduler": {"created": config.stage not in ("manual-preview", "manual-disabled"),
                      "paused": config.stage != "staging", "retries": 0,
                      "period_minutes": 5},
        "manual_operator_principal_configured": config.operator_principal is not None,
        "ambient_secrets_are_references_only": True,
        "cwop_transmission": "not_implemented_and_unconditionally_disabled",
        "resources": resource_graph(config),
    }
