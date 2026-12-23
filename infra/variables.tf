variable "project_id" {
  description = "GCP project ID hosting the AC controller."
  type        = string
}

variable "region" {
  description = "GCP region for Cloud Run, Cloud Tasks, Artifact Registry, and GCS config bucket."
  type        = string
  default     = "asia-south1"
}

variable "service_name" {
  description = "Cloud Run v2 service name."
  type        = string
  default     = "ac-controller"
}

variable "artifact_repo_id" {
  description = "Artifact Registry Docker repository ID."
  type        = string
  default     = "ac-controller"
}

variable "queue_name" {
  description = "Cloud Tasks queue name for chained AC phase execution."
  type        = string
  default     = "ac-phase-queue"
}

variable "image_uri" {
  description = "Fully qualified Artifact Registry container image URI (pinned by SHA tag)."
  type        = string
}

variable "telegram_allowed_chat_id" {
  description = "Allowlisted Telegram numeric chat ID (or comma-separated list)."
  type        = string
}

variable "config_bucket_name" {
  description = "Optional override for the private GCS config bucket name (defaults to <project_id>-config)."
  type        = string
  default     = ""
}

variable "config_object_name" {
  description = "Object path inside the GCS config bucket (not managed by Terraform)."
  type        = string
  default     = "config.toml"
}

variable "config_cache_ttl_s" {
  description = "TTL in seconds for in-memory config.toml caching."
  type        = number
  default     = 60
}
