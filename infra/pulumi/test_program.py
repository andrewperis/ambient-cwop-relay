"""Pulumi runtime-mock tests; the mock monitor performs no provider RPCs."""
import runpy
import sys
from pathlib import Path
import unittest

import pulumi.runtime
from pulumi.runtime import Mocks
from pulumi.runtime.config import set_all_config

sys.path.insert(0, str(Path(__file__).parent))


def config_values(**overrides):
    values = {
        "project": "demo-weather-relay",
        "region": "us-central1",
        "firestore_location": "us-central1",
        "image": "us-central1-docker.pkg.dev/demo-weather-relay/cwop/relay@sha256:" + "a" * 64,
        "station_id": "TEST12",
        "station_mac": "AA:BB:CC:DD:EE:FF",
        "latitude": "12.3",
        "longitude": "-45.6",
        "max_age_seconds": "600",
        "request_timeout_seconds": "8",
        "state_collection": "cwop_dry_run_state",
        "state_store_id": "0123456789abcdef0123456789abcdef",
        "ambient_api_secret": "ambient-api-key",
        "ambient_api_secret_version": "1",
        "ambient_application_secret": "ambient-application-key",
        "ambient_application_secret_version": "1",
    }
    values.update(overrides)
    return {f"cwop:{key}": value for key, value in values.items()}


class RecordingMocks(Mocks):
    def __init__(self):
        self.resources = []

    def new_resource(self, args):
        properties = dict(args.inputs)
        self.resources.append({"type": args.typ, "name": args.name,
                               "properties": properties})
        if args.typ == "gcp:serviceaccount/account:Account":
            properties["email"] = f"{args.name}@demo-weather-relay.iam.gserviceaccount.com"
        if args.typ == "gcp:cloudrunv2/service:Service":
            properties["uri"] = "https://cwop-preview.example.invalid"
        return args.name, properties

    def call(self, args):
        return {}


def build_with_mocks(config):
    mocks = RecordingMocks()
    pulumi.runtime.set_mocks(
        mocks, project="cwop-relay-infrastructure", stack="offline-test", preview=True)
    set_all_config(config)
    namespace = runpy.run_path(str(Path(__file__).with_name("__main__.py")))
    return mocks, namespace


class PulumiProgramMockTests(unittest.TestCase):
    @pulumi.runtime.test
    def test_actual_program_registers_private_disabled_complete_graph(self):
        mocks, namespace = build_with_mocks(config_values())
        def verify(_):
            resources = mocks.resources
            by_name = {item["name"]: item for item in resources}
            self.assertEqual(len(by_name), 16)
            service = by_name["cwop-private-dry-run-service"]["properties"]
            self.assertFalse(service["invokerIamDisabled"])
            self.assertEqual(service["template"]["scaling"], {
                "minInstanceCount": 0.0, "maxInstanceCount": 1.0})
            self.assertEqual(service["template"]["maxInstanceRequestConcurrency"], 1.0)
            env = {item["name"]: item for item in service["template"]["containers"][0]["envs"]}
            self.assertEqual(env["CWOP_SERVICE_ENABLED"]["value"], "0")
            self.assertEqual(env["CWOP_DRY_RUN_ENABLED"]["value"], "0")
            self.assertEqual(env["CWOP_MANUAL_PREVIEW_ONLY"]["value"], "0")
            self.assertEqual(env["AMBIENT_WEATHER_API_KEY"]["valueSource"]["secretKeyRef"]["version"], "1")
            self.assertNotIn("value", env["AMBIENT_WEATHER_API_KEY"])
            scheduler = by_name["cwop-paused-five-minute-dry-run"]["properties"]
            self.assertTrue(scheduler["paused"])
            self.assertEqual(scheduler["retryConfig"]["retryCount"], 0.0)
            target = scheduler["httpTarget"]
            self.assertTrue(target["uri"].endswith("/dry-run"))
            self.assertEqual(target["oidcToken"]["audience"], "https://cwop-preview.example.invalid")
            self.assertNotIn("allUsers", str(resources))
            roles = [item["properties"] for item in resources
                     if item["type"] == "gcp:projects/iAMCustomRole:IAMCustomRole"]
            runtime_role = next(role for role in roles if role["roleId"] == "cwopDryRunRuntime")
            self.assertEqual(set(runtime_role["permissions"]), {
                "datastore.databases.get", "datastore.entities.get", "datastore.entities.update"})
            self.assertFalse({"datastore.entities.create", "datastore.entities.delete"}
                             & set(runtime_role["permissions"]))
        return namespace["job"].urn.apply(verify)

    @pulumi.runtime.test
    def test_explicit_staging_registers_enabled_but_still_discard_only_graph(self):
        mocks, namespace = build_with_mocks(config_values(
            deploymentStage="staging",
            stagingApproval="I_APPROVE_STAGING_AMBIENT_READS_AND_DRY_RUN_WRITES"))
        def verify(_):
            by_name = {item["name"]: item for item in mocks.resources}
            service = by_name["cwop-private-dry-run-service"]["properties"]
            env = {item["name"]: item for item in service["template"]["containers"][0]["envs"]}
            self.assertEqual(env["CWOP_SERVICE_ENABLED"]["value"], "1")
            self.assertEqual(env["CWOP_DRY_RUN_ENABLED"]["value"], "1")
            self.assertEqual(env["CWOP_MANUAL_PREVIEW_ONLY"]["value"], "0")
            scheduler = by_name["cwop-paused-five-minute-dry-run"]["properties"]
            self.assertFalse(scheduler["paused"])
            self.assertEqual(scheduler["retryConfig"]["retryCount"], 0.0)
        return namespace["job"].urn.apply(verify)

    @pulumi.runtime.test
    def test_manual_preview_is_private_manual_only_and_has_no_scheduler_resources(self):
        mocks, namespace = build_with_mocks(config_values(
            deploymentStage="manual-preview",
            manualPreviewApproval=(
                "I_APPROVE_MANUAL_PREVIEW_AMBIENT_READ_AND_DRY_RUN_STATE_WRITE"),
            operatorPrincipal="user:operator@example.invalid"))
        def verify(_):
            by_name = {item["name"]: item for item in mocks.resources}
            service = by_name["cwop-private-dry-run-service"]["properties"]
            self.assertFalse(service["invokerIamDisabled"])
            env = {item["name"]: item for item in service["template"]["containers"][0]["envs"]}
            self.assertEqual(env["CWOP_SERVICE_ENABLED"]["value"], "1")
            self.assertEqual(env["CWOP_DRY_RUN_ENABLED"]["value"], "1")
            self.assertEqual(env["CWOP_MANUAL_PREVIEW_ONLY"]["value"], "1")
            self.assertNotIn("cwop-scheduler-identity", by_name)
            self.assertNotIn("cwop-paused-five-minute-dry-run", by_name)
            self.assertNotIn("cwop-api-cloudscheduler", by_name)
            self.assertIn("cwop-manual-operator-private-invoker", by_name, list(by_name))
            invoker = by_name["cwop-manual-operator-private-invoker"]["properties"]
            self.assertEqual(invoker["member"], "user:operator@example.invalid")
            self.assertEqual(invoker["role"], "roles/run.invoker")
            self.assertNotIn("allUsers", str(mocks.resources))
            self.assertNotIn("cloudscheduler", str(by_name))
        return namespace["private_invoker"].urn.apply(verify)

    @pulumi.runtime.test
    def test_manual_disabled_turns_off_routes_and_removes_only_operator_grant(self):
        mocks, namespace = build_with_mocks(config_values(
            deploymentStage="manual-disabled",
            manualDisableApproval="I_APPROVE_MANUAL_PREVIEW_DISABLE"))
        def verify(_):
            by_name = {item["name"]: item for item in mocks.resources}
            service = by_name["cwop-private-dry-run-service"]["properties"]
            self.assertFalse(service["invokerIamDisabled"])
            env = {item["name"]: item for item in service["template"]["containers"][0]["envs"]}
            self.assertEqual(env["CWOP_SERVICE_ENABLED"]["value"], "0")
            self.assertEqual(env["CWOP_DRY_RUN_ENABLED"]["value"], "0")
            self.assertEqual(env["CWOP_MANUAL_PREVIEW_ONLY"]["value"], "1")
            names = set(by_name)
            self.assertNotIn("cwop-scheduler-identity", names)
            self.assertNotIn("cwop-paused-five-minute-dry-run", names)
            self.assertNotIn("cwop-api-cloudscheduler", names)
            self.assertNotIn("cwop-manual-operator-private-invoker", names)
        return namespace["service"].urn.apply(verify)

    @pulumi.runtime.test
    def test_unsupported_transmission_configuration_fails_before_resource_registration(self):
        config = config_values()
        config["cwop:enableTransmission"] = "true"
        with self.assertRaisesRegex(ValueError, "no transmission path exists"):
            build_with_mocks(config)


if __name__ == "__main__":
    unittest.main()
