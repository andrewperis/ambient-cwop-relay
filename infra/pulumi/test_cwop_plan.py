import unittest

from cwop_plan import load_config, resource_graph, safe_summary


def valid_config(**overrides):
    values = {
        "project": "demo-weather-relay",
        "region": "us-central1",
        "firestore_location": "us-central1",
        "image": "us-central1-docker.pkg.dev/demo-weather-relay/cwop/relay@sha256:" + "a" * 64,
        "station_id": "TEST12",
        "station_mac": "AA:BB:CC:DD:EE:FF",
        "latitude": 12.3,
        "longitude": -45.6,
        "max_age_seconds": 600,
        "request_timeout_seconds": 8.0,
        "state_collection": "cwop_dry_run_state",
        "state_store_id": "0123456789abcdef0123456789abcdef",
        "ambient_api_secret": "ambient-api-key",
        "ambient_api_secret_version": "1",
        "ambient_application_secret": "ambient-application-key",
        "ambient_application_secret_version": "1",
    }
    values.update(overrides)
    return values


class OfflineDeploymentPlanTests(unittest.TestCase):
    def test_required_owner_facts_fail_closed(self):
        values = valid_config()
        del values["firestore_location"]
        with self.assertRaisesRegex(ValueError, "firestore_location"):
            load_config(values)

    def test_service_and_scheduler_default_disabled_and_private(self):
        config = load_config(valid_config())
        summary = safe_summary(config)
        self.assertEqual(config.stage, "disabled")
        self.assertEqual(summary["cloud_run"], {
            "private_iam": True, "min_instances": 0, "max_instances": 1,
            "max_concurrency": 1,
        })
        self.assertTrue(summary["scheduler"]["paused"])
        self.assertEqual(summary["scheduler"]["retries"], 0)
        self.assertEqual(summary["cwop_transmission"],
                         "not_implemented_and_unconditionally_disabled")

    def test_all_resources_are_in_graph_with_required_edges(self):
        graph = {item["name"]: item for item in resource_graph(load_config(valid_config()))}
        self.assertEqual(len(graph), 16)
        self.assertIn("firestore-default", graph["private-cloud-run"]["depends_on"])
        self.assertIn("runtime-state-binding", graph["private-cloud-run"]["depends_on"])
        self.assertIn("private-cloud-run", graph["paused-scheduler"]["depends_on"])
        self.assertIn("scheduler-private-invoker", graph["paused-scheduler"]["depends_on"])
        self.assertNotIn("live-sender", graph)

    def test_staging_requires_explicit_approval_and_is_the_only_enabled_stage(self):
        with self.assertRaisesRegex(ValueError, "staging requires explicit approval"):
            load_config(valid_config(deployment_stage="staging"))
        values = valid_config(
            deployment_stage="staging",
            staging_approval="I_APPROVE_STAGING_AMBIENT_READS_AND_DRY_RUN_WRITES",
        )
        config = load_config(values)
        self.assertEqual(config.stage, "staging")
        self.assertFalse(safe_summary(config)["scheduler"]["paused"])
        with self.assertRaisesRegex(ValueError, "manual-preview"):
            load_config(valid_config(deployment_stage="production"))

    def test_manual_preview_disable_keeps_graph_stable_and_never_registers_scheduler(self):
        base = valid_config(deployment_stage="manual-preview")
        with self.assertRaisesRegex(ValueError, "manual-preview requires explicit approval"):
            load_config(base)
        base["manual_preview_approval"] = (
            "I_APPROVE_MANUAL_PREVIEW_AMBIENT_READ_AND_DRY_RUN_STATE_WRITE")
        with self.assertRaisesRegex(ValueError, "explicitly named"):
            load_config(base)
        base["operator_principal"] = "user:operator@example.invalid"
        config = load_config(base)
        graph = {item["name"]: item for item in resource_graph(config)}
        self.assertEqual(config.operator_principal, "user:operator@example.invalid")
        self.assertNotIn("api-scheduler", graph)
        self.assertNotIn("scheduler-identity", graph)
        self.assertNotIn("scheduler-private-invoker", graph)
        self.assertNotIn("paused-scheduler", graph)
        self.assertIn("manual-operator-private-invoker", graph)
        self.assertTrue(safe_summary(config)["cloud_run"]["private_iam"])
        self.assertFalse(safe_summary(config)["scheduler"]["created"])
        self.assertTrue(safe_summary(config)["scheduler"]["paused"])
        with self.assertRaisesRegex(ValueError, "manual-preview requires"):
            load_config(valid_config(
                deployment_stage="manual-preview",
                manual_preview_approval=(
                    "I_APPROVE_MANUAL_PREVIEW_AMBIENT_READ_AND_DRY_RUN_STATE_WRITE"),
                operator_principal="allUsers"))
        manual_disabled = load_config(valid_config(
            deployment_stage="manual-disabled",
            manual_disable_approval="I_APPROVE_MANUAL_PREVIEW_DISABLE"))
        disabled_graph = {item["name"]: item
                          for item in resource_graph(manual_disabled)}
        preview_graph = {item["name"]: item
                         for item in resource_graph(config)}
        self.assertEqual(set(preview_graph) - {"manual-operator-private-invoker"},
                         set(disabled_graph))
        self.assertTrue(safe_summary(config)["service_enabled"])
        self.assertTrue(safe_summary(config)["dry_run_enabled"])
        self.assertFalse(safe_summary(manual_disabled)["service_enabled"])
        self.assertFalse(safe_summary(manual_disabled)["dry_run_enabled"])
        self.assertFalse(safe_summary(manual_disabled)["scheduler"]["created"])
        with self.assertRaisesRegex(ValueError, "disable confirmation"):
            load_config(valid_config(deployment_stage="manual-disabled"))

    def test_transmit_and_server_fields_are_rejected(self):
        for key in ("enable_transmission", "transmit_enabled", "cwop_endpoint",
                    "cwop_server", "cwop_passcode", "aprs_passcode"):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "unsupported"):
                load_config(valid_config(**{key: "unexpected"}))

    def test_explicit_second_project_with_matching_registry(self):
        config = load_config(valid_config(project='another-project',
            image='us-central1-docker.pkg.dev/another-project/cwop/relay@sha256:' + 'a' * 64))
        self.assertEqual(config.project, 'another-project')

    def test_unsafe_configuration_rejected(self):
        cases = (
            {"project": "another-project"},
            {"image": "us-central1-docker.pkg.dev/demo-weather-relay/cwop/relay:latest"},
            {"image": "attacker.example/docker.pkg.dev/demo-weather-relay/cwop/relay@sha256:" + "a" * 64},
            {"image": "us-central1-docker.pkg.dev/attacker/demo-weather-relay/relay@sha256:" + "a" * 64},
            {"image": "attacker.us-central1-docker.pkg.dev/demo-weather-relay/cwop/relay@sha256:" + "a" * 64},
            {"image": "https://us-central1-docker.pkg.dev/demo-weather-relay/cwop/relay@sha256:" + "a" * 64},
            {"station_id": "TEST12-1"},
            {"station_id": "test12"},
            {"latitude": 91},
            {"station_mac": "not-a-mac"},
            {"state_store_id": "ABCDEF"},
            {"ambient_application_secret": "ambient-api-key"},
            {"ambient_api_secret_version": "latest"},
            {"max_age_seconds": 601},
            {"request_timeout_seconds": 11},
        )
        for override in cases:
            with self.subTest(override=override), self.assertRaises(ValueError):
                load_config(valid_config(**override))


if __name__ == "__main__":
    unittest.main()
