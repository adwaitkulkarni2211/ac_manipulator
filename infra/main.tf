data "google_project" "current" {
  project_id = var.project_id
}

locals {
  config_bucket_name = var.config_bucket_name != "" ? var.config_bucket_name : "${var.project_id}-config"
  config_uri         = "gs://${local.config_bucket_name}/${var.config_object_name}"
  service_url        = "https://${var.service_name}-${data.google_project.current.number}.${var.region}.run.app"
  tasks_target_url   = "${local.service_url}/tasks/run-phase"

  required_apis = toset([
    "run.googleapis.com",
    "cloudtasks.googleapis.com",
    "artifactregistry.googleapis.com",
    "secretmanager.googleapis.com",
    "storage.googleapis.com",
  ])

  secret_names = toset([
    "TUYA_ACCESS_ID",
    "TUYA_ACCESS_SECRET",
    "TUYA_DEVICE_ID",
    "GEMINI_API_KEY",
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_WEBHOOK_SECRET",
  ])

  queue_roles = toset([
    "roles/cloudtasks.enqueuer",
    "roles/cloudtasks.viewer",
    "roles/cloudtasks.taskDeleter",
  ])
}

resource "google_project_service" "required" {
  for_each           = local.required_apis
  project            = var.project_id
  service            = each.value
  disable_on_destroy = false
}

resource "google_artifact_registry_repository" "app" {
  project                = var.project_id
  location               = var.region
  repository_id          = var.artifact_repo_id
  description            = "Docker images for ac_controller Cloud Run service"
  format                 = "DOCKER"
  cleanup_policy_dry_run = false

  cleanup_policies {
    id     = "keep-recent"
    action = "KEEP"

    most_recent_versions {
      keep_count = 2
    }
  }

  cleanup_policies {
    id     = "delete-old"
    action = "DELETE"

    condition {
      tag_state  = "ANY"
      older_than = "86400s"
    }
  }

  depends_on = [google_project_service.required]
}

# Bucket and IAM only: config.toml itself is synced manually via sync-config.yml
# so normal Terraform applies never overwrite live operator edits in GCS.
resource "google_storage_bucket" "config" {
  name                        = local.config_bucket_name
  project                     = var.project_id
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false

  depends_on = [google_project_service.required]
}

resource "google_cloud_tasks_queue" "phases" {
  project  = var.project_id
  name     = var.queue_name
  location = var.region

  retry_config {
    max_attempts  = 4
    min_backoff   = "15s"
    max_backoff   = "60s"
    max_doublings = 2
  }

  depends_on = [google_project_service.required]
}

resource "google_service_account" "runtime" {
  project      = var.project_id
  account_id   = "ac-controller-runtime"
  display_name = "Carrier AC Controller Runtime"
}

resource "google_storage_bucket_iam_member" "runtime_config_viewer" {
  bucket = google_storage_bucket.config.name
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:${google_service_account.runtime.email}"
}

data "google_secret_manager_secret" "runtime" {
  for_each  = local.secret_names
  project   = var.project_id
  secret_id = each.value

  depends_on = [google_project_service.required]
}

resource "google_secret_manager_secret_iam_member" "runtime_secret_accessor" {
  for_each  = local.secret_names
  project   = var.project_id
  secret_id = data.google_secret_manager_secret.runtime[each.value].secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.runtime.email}"
}

resource "google_cloud_tasks_queue_iam_member" "runtime_queue_access" {
  for_each = local.queue_roles
  project  = google_cloud_tasks_queue.phases.project
  location = google_cloud_tasks_queue.phases.location
  name     = google_cloud_tasks_queue.phases.name
  role     = each.value
  member   = "serviceAccount:${google_service_account.runtime.email}"
}

resource "google_service_account_iam_member" "runtime_act_as" {
  service_account_id = google_service_account.runtime.name
  role               = "roles/iam.serviceAccountUser"
  member             = "serviceAccount:${google_service_account.runtime.email}"
}

resource "google_cloud_run_v2_service" "app" {
  project             = var.project_id
  name                = var.service_name
  location            = var.region
  ingress             = "INGRESS_TRAFFIC_ALL"
  deletion_protection = false

  template {
    service_account = google_service_account.runtime.email
    timeout         = "60s"

    scaling {
      min_instance_count = 0
      max_instance_count = 2
    }

    containers {
      image = var.image_uri

      ports {
        container_port = 8080
      }

      resources {
        cpu_idle = true
        limits = {
          cpu    = "1"
          memory = "512Mi"
        }
      }

      startup_probe {
        http_get {
          path = "/healthz"
          port = 8080
        }
        initial_delay_seconds = 1
        period_seconds        = 5
        failure_threshold     = 6
      }

      env {
        name  = "AC_CONFIG_URI"
        value = local.config_uri
      }
      env {
        name  = "AC_CONFIG_CACHE_TTL_S"
        value = tostring(var.config_cache_ttl_s)
      }
      env {
        name  = "GCP_PROJECT_ID"
        value = var.project_id
      }
      env {
        name  = "GCP_REGION"
        value = var.region
      }
      env {
        name  = "CLOUD_TASKS_PROJECT_ID"
        value = var.project_id
      }
      env {
        name  = "CLOUD_TASKS_LOCATION"
        value = var.region
      }
      env {
        name  = "CLOUD_TASKS_QUEUE"
        value = google_cloud_tasks_queue.phases.name
      }
      env {
        name  = "CLOUD_TASKS_TARGET_URL"
        value = local.tasks_target_url
      }
      env {
        name  = "CLOUD_TASKS_OIDC_SERVICE_ACCOUNT"
        value = google_service_account.runtime.email
      }
      env {
        name  = "CLOUD_TASKS_OIDC_AUDIENCE"
        value = local.tasks_target_url
      }
      env {
        name  = "TELEGRAM_ALLOWED_CHAT_ID"
        value = var.telegram_allowed_chat_id
      }

      dynamic "env" {
        for_each = local.secret_names
        content {
          name = env.value
          value_source {
            secret_key_ref {
              secret  = data.google_secret_manager_secret.runtime[env.value].secret_id
              version = "latest"
            }
          }
        }
      }
    }
  }

  depends_on = [
    google_project_service.required,
    google_storage_bucket_iam_member.runtime_config_viewer,
    google_secret_manager_secret_iam_member.runtime_secret_accessor,
    google_cloud_tasks_queue_iam_member.runtime_queue_access,
    google_service_account_iam_member.runtime_act_as,
  ]
}

# Telegram webhooks cannot attach Google IAM tokens, so Cloud Run ingress is public.
# /webhook/telegram verifies X-Telegram-Bot-Api-Secret-Token and /tasks/run-phase enforces Google OIDC.
resource "google_cloud_run_v2_service_iam_member" "public_invoker" {
  project  = google_cloud_run_v2_service.app.project
  location = google_cloud_run_v2_service.app.location
  name     = google_cloud_run_v2_service.app.name
  role     = "roles/run.invoker"
  member   = "allUsers"
}
