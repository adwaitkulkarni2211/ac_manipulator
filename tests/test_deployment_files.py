"""Structural invariant tests for Dockerfile, .dockerignore, Terraform, and GitHub Workflows."""

from __future__ import annotations

import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


class ContainerPackagingTests(unittest.TestCase):
    def test_dockerfile_uses_slim_python_non_root_and_port_env(self) -> None:
        dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("FROM python:3.12-slim", dockerfile)
        self.assertIn("useradd", dockerfile)
        self.assertIn("USER app", dockerfile)
        self.assertIn("ac_controller.server:app", dockerfile)
        self.assertIn("${PORT:-8080}", dockerfile)
        self.assertNotIn(".env", dockerfile)

    def test_dockerignore_excludes_secrets_and_non_runtime_dirs(self) -> None:
        lines = {
            line.strip()
            for line in (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        }
        required = {
            ".env*",
            ".venv/",
            "recon/",
            "tests/",
            "openspec/",
            "plan/",
            "infra/",
            ".github/",
            "notes.txt",
        }
        self.assertTrue(required.issubset(lines), f"Missing entries: {required - lines}")


class TerraformInvariantTests(unittest.TestCase):
    def _read_all_tf(self) -> str:
        infra_dir = REPO_ROOT / "infra"
        parts = []
        for name in ("versions.tf", "variables.tf", "main.tf", "outputs.tf"):
            path = infra_dir / name
            self.assertTrue(path.is_file(), f"Missing Terraform file: {path}")
            parts.append(path.read_text(encoding="utf-8"))
        return "\n".join(parts)

    def test_remote_gcs_backend_and_no_secret_or_config_object_resources(self) -> None:
        hcl = self._read_all_tf()
        self.assertIn('backend "gcs" {}', hcl)
        self.assertNotIn("google_storage_bucket_object", hcl)
        self.assertNotIn("google_secret_manager_secret_version", hcl)

    def test_required_apis_secrets_scale_to_zero_and_cleanup_policy(self) -> None:
        hcl = self._read_all_tf()
        for api in (
            "run.googleapis.com",
            "cloudtasks.googleapis.com",
            "artifactregistry.googleapis.com",
            "secretmanager.googleapis.com",
            "storage.googleapis.com",
        ):
            self.assertIn(api, hcl)

        for secret in (
            "TUYA_ACCESS_ID",
            "TUYA_ACCESS_SECRET",
            "TUYA_DEVICE_ID",
            "GEMINI_API_KEY",
            "TELEGRAM_BOT_TOKEN",
            "TELEGRAM_WEBHOOK_SECRET",
        ):
            self.assertIn(secret, hcl)

        self.assertIn('data "google_secret_manager_secret" "runtime"', hcl)
        self.assertIn("keep_count = 2", hcl)
        self.assertIn("max_attempts  = 4", hcl)
        self.assertIn("min_instance_count = 0", hcl)
        self.assertIn("max_instance_count = 2", hcl)
        self.assertIn("TELEGRAM_ALLOWED_CHAT_ID", hcl)
        self.assertIn("ac-controller-runtime", hcl)
        self.assertIn("CLOUD_TASKS_TARGET_URL", hcl)
        self.assertIn("CLOUD_TASKS_OIDC_AUDIENCE", hcl)
        self.assertIn("data.google_project.current.number", hcl)
        self.assertIn('path = "/health"', hcl)
        self.assertNotIn("/healthz", hcl)


class GitHubWorkflowInvariantTests(unittest.TestCase):
    def _read_workflow(self, name: str) -> str:
        path = REPO_ROOT / ".github" / "workflows" / name
        self.assertTrue(path.is_file(), f"Missing workflow file: {path}")
        return path.read_text(encoding="utf-8")

    def test_ci_workflow_validates_tests_docker_and_terraform(self) -> None:
        ci = self._read_workflow("ci.yml")
        self.assertIn("pull_request:", ci)
        self.assertIn("python -m unittest discover -s tests -v", ci)
        self.assertIn("docker build", ci)
        self.assertIn("terraform fmt -check", ci)
        self.assertIn("terraform validate", ci)
        self.assertIn("terraform plan", ci)
        self.assertNotIn("credentials_json", ci)
        self.assertNotIn("storage cp config.toml", ci)

    def test_deploy_workflow_uses_wif_checks_health_sets_webhook_and_skips_config_upload(self) -> None:
        deploy = self._read_workflow("deploy.yml")
        self.assertIn("push:", deploy)
        self.assertIn("branches: [main]", deploy)
        self.assertIn("workflow_dispatch:", deploy)
        self.assertIn("google-github-actions/auth@v2", deploy)
        self.assertIn("workload_identity_provider", deploy)
        self.assertNotIn("credentials_json", deploy)
        self.assertIn("python -m unittest discover -s tests -v", deploy)
        self.assertIn("terraform apply", deploy)
        self.assertIn("/health", deploy)
        self.assertNotIn("/healthz", deploy)
        self.assertIn("tr -d '\\r\\n'", deploy)
        self.assertIn("python -m ac_controller.cli set-webhook", deploy)
        self.assertIn("::add-mask::", deploy)
        self.assertNotIn("storage cp config.toml", deploy)
        self.assertNotIn("gsutil cp", deploy)

    def test_sync_config_workflow_is_manual_only(self) -> None:
        sync_cfg = self._read_workflow("sync-config.yml")
        self.assertIn("workflow_dispatch:", sync_cfg)
        self.assertIn("google-github-actions/auth@v2", sync_cfg)
        self.assertIn("gcloud storage cp config.toml", sync_cfg)
        # Ensure no automatic triggers appear in the YAML trigger section (ignoring comments).
        non_comment_lines = [
            line.strip()
            for line in sync_cfg.splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        self.assertFalse(any(line.startswith("push:") for line in non_comment_lines))
        self.assertFalse(any(line.startswith("pull_request:") for line in non_comment_lines))
        self.assertFalse(any(line.startswith("schedule:") for line in non_comment_lines))
        self.assertNotIn("credentials_json", sync_cfg)


if __name__ == "__main__":
    unittest.main()
