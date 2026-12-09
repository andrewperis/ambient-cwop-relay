"""Pulumi graph for a private, disabled-by-default CWOP dry-run deployment.

`deployment_stage=disabled` is the default. `manual-preview` is a private,
operator-invoked discard-only mode; `staging` is the separately approved scheduled
mode. There is deliberately no live sender stage or CWOP network destination.
"""
import pulumi
import pulumi_gcp as gcp

from cwop_plan import REQUIRED, load_config


cfg = pulumi.Config("cwop")
for unsupported in ("enableTransmission", "transmitEnabled", "cwopEndpoint",
                    "cwopServer", "cwopPasscode", "aprsPasscode"):
    if cfg.get(unsupported) is not None:
        raise ValueError(f"cwop:{unsupported} is unsupported; no transmission path exists")
raw = {key: cfg.require(key) for key in REQUIRED}
raw["deployment_stage"] = cfg.get("deploymentStage") or "disabled"
if raw["deployment_stage"] == "staging":
    raw["staging_approval"] = cfg.require("stagingApproval")
if raw["deployment_stage"] == "manual-preview":
    raw["manual_preview_approval"] = cfg.require("manualPreviewApproval")
    raw["operator_principal"] = cfg.require("operatorPrincipal")
if raw["deployment_stage"] == "manual-disabled":
    raw["manual_disable_approval"] = cfg.require("manualDisableApproval")
for key in ("latitude", "longitude", "max_age_seconds", "request_timeout_seconds"):
    try:
        raw[key] = float(raw[key])
    except (TypeError, ValueError):
        raise ValueError(f"cwop:{key} must be numeric") from None
if raw["max_age_seconds"].is_integer():
    raw["max_age_seconds"] = int(raw["max_age_seconds"])
deployment = load_config(raw)
project, region = deployment.project, deployment.region
enabled = deployment.stage in ("staging", "manual-preview")
manual_mode = deployment.stage in ("manual-preview", "manual-disabled")
scheduled = not manual_mode

apis = [
    gcp.projects.Service(f"cwop-api-{api.split('.')[0]}",
        project=project, service=api, disable_on_destroy=False)
    for api in (
        "run.googleapis.com",
        *(('cloudscheduler.googleapis.com',) if scheduled else ()),
        "firestore.googleapis.com", "secretmanager.googleapis.com",
        "iam.googleapis.com",
    )
]

# The default database is persistent and location is a required, owner-confirmed
# value. Protect + ABANDON prevent accidental deletion through this Pulumi stack.
database = gcp.firestore.Database(
    "cwop-firestore-default",
    project=project,
    name="(default)",
    location_id=deployment.firestore_location,
    type="FIRESTORE_NATIVE",
    delete_protection_state="DELETE_PROTECTION_ENABLED",
    deletion_policy="ABANDON",
    opts=pulumi.ResourceOptions(protect=True, depends_on=apis),
)

runtime = gcp.serviceaccount.Account(
    "cwop-runtime-identity",
    project=project,
    account_id="cwop-runtime",
    display_name="CWOP relay dry-run runtime",
    description="Runtime identity for disabled-by-default CWOP dry-run only.",
    opts=pulumi.ResourceOptions(protect=True, depends_on=apis),
)
if scheduled:
    scheduler = gcp.serviceaccount.Account(
        "cwop-scheduler-identity",
        project=project,
        account_id="cwop-scheduler",
        display_name="CWOP relay private scheduler caller",
        description="Can invoke only the CWOP relay Cloud Run service.",
        opts=pulumi.ResourceOptions(protect=True, depends_on=apis),
    )

runtime_role_id = "cwopDryRunRuntime"
runtime_role = gcp.projects.IAMCustomRole(
    "cwop-dry-run-runtime-role",
    project=project,
    role_id=runtime_role_id,
    title="CWOP dry-run state runtime",
    description="Read and update Firestore state; cannot create or delete records.",
    permissions=["datastore.databases.get", "datastore.entities.get",
                 "datastore.entities.update"],
    stage="GA",
    opts=pulumi.ResourceOptions(depends_on=apis),
)
runtime_state = gcp.projects.IAMMember(
    "cwop-dry-run-runtime-state-binding",
    project=project,
    role=f"projects/{project}/roles/{runtime_role_id}",
    member=runtime.email.apply(lambda email: f"serviceAccount:{email}"),
    opts=pulumi.ResourceOptions(depends_on=[runtime_role, database]),
)

# Bootstrap permission is created as a custom role but is intentionally not
# assigned to a service account or any user by this stack.
bootstrap_role = gcp.projects.IAMCustomRole(
    "cwop-dry-run-bootstrap-role",
    project=project,
    role_id="cwopDryRunBootstrap",
    title="CWOP dry-run one-time bootstrap",
    description="Temporary operator-only initialization of empty dry-run state.",
    permissions=["datastore.databases.get", "datastore.entities.get",
                 "datastore.entities.create"],
    stage="GA",
    opts=pulumi.ResourceOptions(depends_on=apis),
)

api_secret = gcp.secretmanager.SecretIamMember(
    "cwop-runtime-api-secret-access",
    project=project,
    secret_id=deployment.ambient_api_secret,
    role="roles/secretmanager.secretAccessor",
    member=runtime.email.apply(lambda email: f"serviceAccount:{email}"),
    opts=pulumi.ResourceOptions(depends_on=[runtime, *apis]),
)
application_secret = gcp.secretmanager.SecretIamMember(
    "cwop-runtime-application-secret-access",
    project=project,
    secret_id=deployment.ambient_application_secret,
    role="roles/secretmanager.secretAccessor",
    member=runtime.email.apply(lambda email: f"serviceAccount:{email}"),
    opts=pulumi.ResourceOptions(depends_on=[runtime, *apis]),
)

def secret_env(name, secret_id, version):
    return {
        "name": name,
        "value_source": {"secret_key_ref": {
            "secret": f"projects/{project}/secrets/{secret_id}",
            "version": version,
        }},
    }


environment = [
    {"name": "CWOP_SERVICE_ENABLED", "value": "1" if enabled else "0"},
    {"name": "CWOP_DRY_RUN_ENABLED", "value": "1" if enabled else "0"},
    {"name": "CWOP_MANUAL_PREVIEW_ONLY", "value": "1" if manual_mode else "0"},
    {"name": "CWOP_STATION_ID", "value": deployment.station_id},
    {"name": "CWOP_STATION_LATITUDE", "value": str(deployment.latitude)},
    {"name": "CWOP_STATION_LONGITUDE", "value": str(deployment.longitude)},
    {"name": "AMBIENT_WEATHER_DEVICE_MAC", "value": deployment.station_mac},
    {"name": "CWOP_MAX_AGE_SECONDS", "value": str(deployment.max_age_seconds)},
    {"name": "CWOP_REQUEST_TIMEOUT_SECONDS", "value": str(deployment.request_timeout_seconds)},
    {"name": "CWOP_STATE_PROJECT", "value": project},
    {"name": "CWOP_DRY_RUN_STATE_COLLECTION", "value": deployment.state_collection},
    {"name": "CWOP_DRY_RUN_STORE_ID", "value": deployment.state_store_id},
    secret_env("AMBIENT_WEATHER_API_KEY", deployment.ambient_api_secret,
               deployment.ambient_api_secret_version),
    secret_env("AMBIENT_WEATHER_APPLICATION_KEY", deployment.ambient_application_secret,
               deployment.ambient_application_secret_version),
]

service = gcp.cloudrunv2.Service(
    "cwop-private-dry-run-service",
    project=project,
    name="cwop-relay",
    location=region,
    ingress="INGRESS_TRAFFIC_ALL",
    invoker_iam_disabled=False,
    deletion_protection=True,
    scaling={"max_instance_count": 1},
    template={
        "service_account": runtime.email,
        "timeout": "30s",
        "max_instance_request_concurrency": 1,
        "scaling": {"min_instance_count": 0, "max_instance_count": 1},
        "containers": [{
            "image": deployment.image,
            "resources": {"limits": {"cpu": "1", "memory": "512Mi"},
                          "cpu_idle": True, "startup_cpu_boost": False},
            "envs": environment,
        }],
    },
    opts=pulumi.ResourceOptions(
        protect=True,
        depends_on=[database, runtime_state, api_secret, application_secret, *apis],
    ),
)

if deployment.stage == "manual-preview":
    private_invoker = gcp.cloudrunv2.ServiceIamMember(
        "cwop-manual-operator-private-invoker",
        project=project,
        location=region,
        name=service.name,
        role="roles/run.invoker",
        member=deployment.operator_principal,
        opts=pulumi.ResourceOptions(depends_on=[service]),
    )
elif deployment.stage != "manual-disabled":
    private_invoker = gcp.cloudrunv2.ServiceIamMember(
        "cwop-scheduler-private-invoker",
        project=project,
        location=region,
        name=service.name,
        role="roles/run.invoker",
        member=scheduler.email.apply(lambda email: f"serviceAccount:{email}"),
        opts=pulumi.ResourceOptions(depends_on=[service, scheduler]),
    )

if scheduled:
    job = gcp.cloudscheduler.Job(
        "cwop-paused-five-minute-dry-run",
        project=project,
        region=region,
        name="cwop-relay-dry-run-5m",
        description="Private, discard-only CWOP relay rehearsal; paused until staging approval.",
        schedule="*/5 * * * *",
        time_zone="Etc/UTC",
        paused=not enabled,
        attempt_deadline="30s",
        retry_config={"retry_count": 0},
        http_target={
            "http_method": "POST",
            "uri": service.uri.apply(lambda uri: f"{uri}/dry-run"),
            "oidc_token": {
                "service_account_email": scheduler.email,
                "audience": service.uri,
            },
        },
        opts=pulumi.ResourceOptions(depends_on=[service, private_invoker, scheduler, *apis]),
    )

pulumi.export("deployment_stage", deployment.stage)
pulumi.export("service_uri", service.uri)
pulumi.export("scheduler_created", scheduled)
if scheduled:
    pulumi.export("scheduler_paused", job.paused)
pulumi.export("transmission", "unimplemented-disabled")
