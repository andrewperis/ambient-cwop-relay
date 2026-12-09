# CWOP relay infrastructure preparation

This Pulumi program describes a private Cloud Run service, Firestore state, a
discard-only manual preview mode, and (for separately approved staging) a paused or
enabled five-minute Cloud Scheduler job. It is code for preview and dry-run services; it does not deploy the live transmitter.

The program requires your own Google Cloud project ID and a digest-pinned image in that project. Its default `deploymentStage=disabled`
sets both application flags to `0`, leaves the Scheduler job paused, and keeps the
Cloud Run IAM check enabled. There is no production/live stage or transmitter
configuration. `cwop.transmit()` remains unconditionally disabled. Setting
`deploymentStage=staging` requires a second explicit configuration value and means
one real Ambient read plus a dry-run-only Firestore write every five minutes. It
does not send CWOP data. That staging value is not itself approval to deploy or
spend; follow the runbook and confirm the deployment and spend before using it.

`deploymentStage=manual-preview` is a separate private, operator-invoked mode. It
enables only `/dry-run`, creates no Scheduler API dependency, job, scheduler service
account, or scheduler invoker grant, and grants `roles/run.invoker` only to the
single exact `operatorPrincipal` in config. It requires a separate approval marker.
That marker guards against accidental configuration; Cloud Run IAM remains the
access control. Each successful manual request performs one bounded Ambient read
and a dry-run Firestore write. A request to `/preflight` is refused before its
Ambient callback runs. The one-call instruction is an operational limit, not a
durable single-use lock: another request can reread Ambient before replay state
rejects a previously seen observation timestamp.

After a manual preview, use `deploymentStage=manual-disabled` to turn off both
service flags, remove the manual operator invoker grant, and keep Scheduler
resources and API absent. This retains the same Cloud Run, Firestore, runtime
identity, and secret-access resources; the expected update changes service flags
and removes the operator IAM member without replacing those resources. Do not use
the general `disabled` stage as this cleanup step: it creates the existing paused
Scheduler resources. `manual-disabled` requires its own confirmation marker.

## Offline graph check

The pure Python validator imports no Pulumi/GCP libraries, reads no credentials,
and makes no network calls. Supply a JSON object with the exact values intended for
the stack; no sample values are supplied for unknown station facts.

```sh
uv venv .venv --python 3.14
uv pip install --python .venv/bin/python -r infra/pulumi/requirements-lock.txt
.venv/bin/python -m unittest discover -s infra/pulumi -p 'test_*.py' -v
.venv/bin/python infra/pulumi/plan_cli.py /secure/path/cwop-stack-config.json
```

The CLI and pure validator tests need only Python. The Pulumi runtime-mock test uses
the locked SDKs and validates the actual program's registered graph without loading
the GCP provider plugin or making cloud calls. The CLI prints resource names and
safe settings only. It rejects missing inputs,
non-digest images, unsafe project/station/state values, unsupported transmission
fields, and unknown stages. The `staging` JSON also requires:

```json
{"deployment_stage":"staging","staging_approval":"I_APPROVE_STAGING_AMBIENT_READS_AND_DRY_RUN_WRITES"}
```

This exact marker prevents accidental enablement; it is not an authorization system.
Manual preview requires:

```json
{"deployment_stage":"manual-preview","manual_preview_approval":"I_APPROVE_MANUAL_PREVIEW_AMBIENT_READ_AND_DRY_RUN_STATE_WRITE","operator_principal":"user:operator@example.invalid"}
```

The `.invalid` identity is a synthetic test value. Configure exactly one
`user:<email>` or `serviceAccount:<email>` principal only after its owner selects it.
For the manual disable transition, remove `operatorPrincipal` and
`manualPreviewApproval`, then set:

```json
{"deployment_stage":"manual-disabled","manual_disable_approval":"I_APPROVE_MANUAL_PREVIEW_DISABLE"}
```
The Cloud Run program uses the pinned provider package `pulumi-gcp==10.2.0` and
Pulumi `3.276.0`; `requirements-lock.txt` records resolved transitive versions.

## Required stack configuration

Required `cwop:` keys (all are mandatory unless listed below):

| Key | Meaning |
| --- | --- |
| `project` | An explicit Google Cloud project ID. |
| `region` | Explicit Cloud Run and Scheduler region. No region is inferred. |
| `firestore_location` | Explicit location of the persistent default database. It is a one-time location choice. |
| `image` | Existing image URI in this project’s Artifact Registry, pinned with `@sha256:<64 lowercase hex>`. |
| `station_id` | The CWOP ID, copied from the owner-verified registration record. |
| `station_mac` | The exact Ambient device MAC, explicitly verified against the selected physical station. |
| `latitude`, `longitude` | Owner-verified station coordinates, not estimated. |
| `max_age_seconds` | 1–600, matching the application contract. |
| `request_timeout_seconds` | 0.1–10, matching the application contract. |
| `state_collection` | Dedicated dry-run collection name, matching the application validator. |
| `state_store_id` | New, independently generated 32-character lowercase hex store incarnation. |
| `ambient_api_secret` | Existing Secret Manager secret ID for the Ambient API key. |
| `ambient_api_secret_version` | Existing numeric version ID; `latest` is rejected. |
| `ambient_application_secret` | Separate existing secret ID for the Ambient application key. |
| `ambient_application_secret_version` | Existing numeric version ID; `latest` is rejected. |
| `deploymentStage` | Optional; defaults to `disabled`. Accepts `disabled`, `manual-preview`, `manual-disabled`, or explicitly approved `staging`. |
| `stagingApproval` | Required only for staging; use the exact marker above after owner approval. |
| `manualPreviewApproval` | Required only for manual-preview; use the exact manual marker above after owner approval. |
| `operatorPrincipal` | Required only for manual-preview; one exact user or service-account principal. |
| `manualDisableApproval` | Required only for manual-disabled; use the exact disable marker above. |

Secret **values** are never Pulumi config, output, or source. Create/version the two
secrets out of band before deployment and provide only their names and numeric
version IDs. This code creates a Secret Accessor binding for the runtime identity
on each named secret; it does not create secret values or read them.

## Owner-only commissioning runbook

1. Confirm that the configured project is your intended project, has billing enabled, and
   determine whether its default Firestore database already exists. If it exists,
   verify its mode and location, then import/adopt it into state before any update.
   Never attempt to replace it to change its location. The program enables Firestore
   deletion protection and Pulumi resource protection; the database deletion policy
   is `ABANDON`.
2. Verify the CWOP registration ID and exact registered station coordinates,
   elevation, instrument model, sensor placement, and which Ambient device MAC
   represents the registered station. None of those physical/configuration facts
   are inferred here. Validate measurement/provenance coverage in the existing
   architecture docs before any staging read.
3. Resolve the current CWOP submission protocol from an authoritative CWOP operator
   source: destination host/port, required login/passcode or other authorization,
   station format, and rate/duplicate behavior. Generic APRS-IS guidance requires
   TNC2 CRLF lines no longer than 512 bytes and verified clients for sending, but
   that alone does not establish the current CWOP endpoint or auth contract. Do not
   add a destination or credentials until independently confirmed. No sender exists
   in this package.
4. Verify the project Artifact Registry repository exists, build the repository's
   Python 3.14 container, push it, and record the immutable digest. Confirm the two
   Secret Manager versions already exist and contain the intended Ambient key pair.
   Do not put secret values into shell history, Pulumi configuration, CI logs, or PRs.
5. Generate the dry-run store UUID independently, choose the dedicated state
   collection, and validate every setting locally with `plan_cli.py`. Inspect the
   printed graph: the Cloud Run service must be private, max one instance, zero min
   instances, concurrency one; the Scheduler must be paused with zero retries.
6. Run an offline code review and then, only after separate owner approval, a
   cloud-connected `pulumi preview --diff`. This preparation task did not run one.
   Review API enablement, project IAM role scope, secret bindings, Firestore
   database location, immutable image, and any create/import/replace operation.
   Stop on any unexpected resource or destructive diff. A new project may need
   Cloud Scheduler's managed service agent initialized; verify the documented
   service-agent role and its ability to mint the Scheduler caller's OIDC token.
   Do not add project-wide or `allUsers` invocation grants.
7. Before applying the disabled stack, create and verify the default Firestore
   database and its location choice. Apply only after checking that Pulumi's plan
   preserves the intended existing database or creates the approved one. Populate
   Firestore state through the existing explicit bootstrap method using a
   short-lived operator identity with only the bootstrap custom role; the normal
   runtime role has `datastore.databases.get`, `datastore.entities.get`, and
   `datastore.entities.update` only. Revoke temporary bootstrap permission after
   the one-time initialization. Runtime IAM has no create/delete permissions.
8. The first deployment remains disabled and the Scheduler job paused. Check service
   IAM: only the dedicated Scheduler service account gets `roles/run.invoker` on
   this service; the service runtime identity is separate and has no invoke role.
   Confirm no `allUsers` or `allAuthenticatedUsers` binding. Confirm the job OIDC
   audience is the Cloud Run base URL, with `/dry-run` only in the target URI.
9. For a manual preview, configure `manual-preview` with the selected exact
   operator principal and approval marker. **Before applying**, confirm Cloud Run
   IAM is private, the planned service-level grant names only that principal, and
   there are no broad inherited `allUsers`, `allAuthenticatedUsers`, or project-level
   invoker grants. Apply only after separate owner approval. **After applying**, read
   the service IAM policy and confirm the exact operator grant, private IAM check,
   and absence of broad invocation grants before requesting anything. No Scheduler
   API, job, identity, or grant exists in this stage.
10. Invoke `/dry-run` manually once. The response includes a redacted packet preview
   and `packet_format_verified`; that result means encoded fields matched normalized
   inputs and the packet parsed and reconstructed byte-for-byte. It does not
   independently prove meteorological correctness. The preview masks station ID and
   coordinates, returns weather values only to the authenticated caller, and is not
   persisted or logged by the application. Confirm deployed response-body logging
   is disabled before invoking. Repeated requests can reread Ambient before replay
   state rejects a duplicate timestamp.
11. **Disable the manual preview** by removing `operatorPrincipal` and
   `manualPreviewApproval`, setting `deploymentStage=manual-disabled`, and supplying
   `manualDisableApproval`. Review the update before applying: expect both service
   flags to become `0`, removal of only the manual service invoker binding, and no
   Scheduler resources/API; the existing Cloud Run service and its dependencies
   should not be replaced. After applying, inspect effective Cloud Run IAM again:
   confirm the manual grant is gone, no broad invoker grants remain, and both route
   flags are off. `manual-disabled` is the safe post-preview resting stage and keeps
   Scheduler absent. Do not switch to `disabled` unless intentionally restoring its
   paused Scheduler resources.
12. Only after a separate owner decision, set staging config with the marker. This
   turns on `/dry-run` and unpauses the five-minute job: it performs real Ambient
   reads and writes only dry-run replay state to Firestore, then invokes the
   discard-only sender. Observe logs/quotas and validate measurements; do not treat
   the packet preview as CWOP delivery. Return the stage to disabled and pause the
   job when staging is complete.
13. Live transmission is a separate future design/review/deployment gate. It needs
    confirmed CWOP endpoint/auth protocol, user-approved credential handling,
    packet correctness, legal/operational station verification, duplicate/retry
    policy, a new namespace and durable attempt semantics, explicit owner approval,
    a safety plan, and independent review. This stack rejects live stages and does
    not contain a transport.

## Budget feasibility (not a promise or cap)

The schedule is one five-minute job, 8,640 invocations in a 30-day month. With one
1-vCPU/512-MiB Cloud Run instance, a deliberately conservative **30 seconds billed
per invocation** is 259,200 vCPU-seconds and 129,600 GiB-seconds. At the published
request-based reference rates ($0.000024/vCPU-second, $0.0000025/GiB-second,
$0.40/million requests), and assuming the project/account has the normal free-tier
allowances available, CPU is about $1.90 above the 180,000 vCPU-second allowance;
RAM and 8,640 requests remain under their listed allowances. Actual duration should
be lower. One Scheduler job is $0.10/month if all three billing-account free jobs
are already used (otherwise $0). Firestore's forecast is only about 1,152 reads
and 288 writes/day at four reads and one write per run, well below its listed
50,000 reads/day and 20,000 writes/day free allowance. Worst-case two secret
accesses per invocation are 17,280 accesses, about $0.022 above the 10,000/month
free Secret Manager allowance. This yields roughly $2.03/month under these
assumptions, before storage, registry, logs, egress, or any other project activity.

This does **not** guarantee a bill below $5: Cloud Run pricing varies by region;
free allowances can be consumed by other projects/services; Artifact Registry
storage, logging, external egress, secret versions/accesses, Firestore location,
and unusual latency/errors can add cost. Artifact Registry and Cloud Logging have
their own free quotas, which are account/project-wide as specified by Google. Cloud
Budgets send alerts and do not hard-cap spend. No budget/account access or live cost
estimate was performed, and no resource or cost was incurred by this code change.

### Official sources consulted

- [Cloud Run pricing](https://cloud.google.com/run/pricing)
- [Cloud Scheduler pricing](https://cloud.google.com/scheduler/pricing)
- [Firestore pricing](https://cloud.google.com/firestore/pricing)
- [Secret Manager pricing](https://cloud.google.com/secret-manager/pricing)
- [Artifact Registry pricing](https://cloud.google.com/artifact-registry/pricing)
- [Cloud Logging pricing](https://cloud.google.com/products/observability/pricing)
- [Pulumi GCP Cloud Run v2 Service](https://www.pulumi.com/registry/packages/gcp/api-docs/cloudrunv2/service/)
- [Pulumi Cloud Scheduler Job](https://www.pulumi.com/registry/packages/gcp/api-docs/cloudscheduler/job/)
- [Pulumi Firestore Database](https://www.pulumi.com/registry/packages/gcp/api-docs/firestore/database/)
- [Cloud Scheduler authenticated HTTP targets](https://docs.cloud.google.com/scheduler/docs/http-target-auth)
- [Cloud Run access control](https://docs.cloud.google.com/run/docs/securing/managing-access)
- [APRS-IS connection rules](https://www.aprs-is.net/Connecting.aspx)
