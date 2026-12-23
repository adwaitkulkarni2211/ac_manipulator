output "service_url" {
  description = "Public Cloud Run service base URL."
  value       = google_cloud_run_v2_service.app.uri
}

output "webhook_url" {
  description = "Telegram webhook endpoint URL."
  value       = "${google_cloud_run_v2_service.app.uri}/webhook/telegram"
}

output "tasks_target_url" {
  description = "Deterministic Cloud Tasks target URL and OIDC audience."
  value       = local.tasks_target_url
}

output "artifact_registry_repository_url" {
  description = "Artifact Registry Docker repository base URL."
  value       = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.app.repository_id}"
}

output "config_bucket_name" {
  description = "Private GCS bucket holding config.toml."
  value       = google_storage_bucket.config.name
}

output "cloud_tasks_queue_id" {
  description = "Full resource ID of the Cloud Tasks queue."
  value       = google_cloud_tasks_queue.phases.id
}

output "runtime_service_account_email" {
  description = "Least-privilege Cloud Run runtime service account email."
  value       = google_service_account.runtime.email
}
