"""Canonical Dewey runtime defaults."""

from __future__ import annotations

import os
import re
import secrets
from pathlib import Path

DEFAULT_APP_PORT = 8914
DEFAULT_AUTH_PORT = DEFAULT_APP_PORT
DEFAULT_DB_PORT = 5432
DEFAULT_TAPDB_CONFIG_DIR = Path.home() / ".config" / "tapdb"
DEFAULT_TAPDB_DOMAIN_REGISTRY_PATH = DEFAULT_TAPDB_CONFIG_DIR / "domain_code_registry.json"
DEFAULT_TAPDB_PREFIX_OWNERSHIP_REGISTRY_PATH = (
    DEFAULT_TAPDB_CONFIG_DIR / "prefix_ownership_registry.json"
)
AWS_PROFILE_REQUIRED_MESSAGE = (
    "AWS profile is required; set --profile, DEWEY_AWS_PROFILE, aws.profile, or AWS_PROFILE."
)
DEFAULT_COGNITO_ALLOWED_EMAIL_DOMAINS = (
    "staff.example.invalid",
    "services.example.invalid",
    "science.example.invalid",
    "operator.example.invalid",
)


def default_cognito_redirect_uri() -> str:
    return f"https://localhost:{DEFAULT_AUTH_PORT}/auth/callback"


def default_cognito_logout_url() -> str:
    return f"https://localhost:{DEFAULT_AUTH_PORT}/login"


def default_aws_profile() -> str:
    return str(os.environ.get("AWS_PROFILE") or "").strip()


def resolve_aws_profile(
    *, cli_profile: str | None = None, config_profile: str | None = None
) -> str:
    normalized_cli_profile = str(cli_profile or "").strip()
    if normalized_cli_profile:
        return normalized_cli_profile
    dewey_env_profile = str(os.environ.get("DEWEY_AWS_PROFILE") or "").strip()
    if dewey_env_profile:
        return dewey_env_profile
    normalized_config_profile = str(config_profile or "").strip()
    if normalized_config_profile:
        return normalized_config_profile
    return default_aws_profile()


def build_default_config_template(
    *,
    managed_storage_bucket: str = "",
    managed_storage_prefix: str = "artifacts",
    session_secret_key: str | None = None,
) -> bytes:
    deployment = _sanitize_deployment_code(
        os.environ.get("DEWEY_DEPLOYMENT_CODE")
        or os.environ.get("DEPLOYMENT_CODE")
        or os.environ.get("DAYLILY_DEPLOYMENT_CODE")
    )
    tapdb_config_path = DEFAULT_TAPDB_CONFIG_DIR / "dewey" / "dewey" / "tapdb-config.yaml"
    bucket = str(managed_storage_bucket or "").strip()
    prefix = str(managed_storage_prefix or "artifacts").strip().strip("/") or "artifacts"
    resolved_session_secret_key = session_secret_key or secrets.token_urlsafe(64)
    return f"""# Dewey Configuration
# ===================
# Create this file with:
#   dewey config init
#
# Stored by default at ~/.config/dewey-{deployment}/dewey-config-{deployment}.yaml unless XDG_CONFIG_HOME is set.
#
# Explicit env contract for TapDB/Meridian subprocesses:
# MERIDIAN_DOMAIN_CODE=Z
# TAPDB_OWNER_REPO=dewey

application:
  environment: development
  api_bearer_token: dewey-dev-token
  session_secret_key: {resolved_session_secret_key}
  host: 127.0.0.1
  port: {DEFAULT_APP_PORT}
  verify_ssl: true

auth:
  mode: cognito
  external_broker:
    service_id: dewey
    login_url: ""
    handoff_exchange_url: ""
    service_token: ""
    callback_url: ""
    logout_url: ""
    ca_bundle: ""
    share_login_url: ""
    identity_url: ""
    identity_mint_url: ""
    identity_revoke_url: ""
  cognito:
    domain: dewey-auth.example.com
    app_client_id: dewey-client-id
    app_client_secret: ""
    redirect_uri: {default_cognito_redirect_uri()}
    logout_url: {default_cognito_logout_url()}
    user_pool_id: us-west-2_example
    region: us-west-2
    allowed_email_domains:
      - staff.example.invalid
      - services.example.invalid
      - science.example.invalid
      - operator.example.invalid
    auto_provision_allowed_domains:
      - staff.example.invalid
    group_role_map:
      platform-admin: ADMIN
      dewey-admin: ADMIN
      dewey-readwrite: READ_WRITE
      dewey-readonly: READ_ONLY
      daylily:global-admin: ADMIN
      daylily:internal-user: READ_WRITE
      daylily:dewey:admin: ADMIN
      daylily:dewey:readwrite: READ_WRITE
      daylily:dewey:readonly: READ_ONLY

# Default-off; retain an empty allowlist until an approved service principal exists.
labcore_owner:
  api_enabled: false
  service_principals: []

database:
  backend: tapdb
  target: local
  client_id: dewey
  namespace: dewey
  owner_repo_name: dewey
  domain_code: Z
  # Reserved M requires the approved issuer's profile, supplied separately.
  issuance_profile_path: ""
  domain_registry_path: {DEFAULT_TAPDB_DOMAIN_REGISTRY_PATH}
  prefix_ownership_registry_path: {DEFAULT_TAPDB_PREFIX_OWNERSHIP_REGISTRY_PATH}
  env: dev
  # Explicit env contract for TapDB/Meridian subprocesses:
  # MERIDIAN_DOMAIN_CODE=Z
  # TAPDB_OWNER_REPO=dewey
  config_path: {tapdb_config_path}

aws:
  profile: ""
  region: us-west-2

storage:
  managed_bucket: "{bucket}"
  managed_prefix: {prefix}
  upload_session_ttl_seconds: 900

deployment:
  name: ""
  color: ""
  is_production: false

network:
  allowed_hosts: []
  allowed_domain_suffixes: []

# Exact domain for staff-only operations. Registry visibility uses its own list.
registry:
  staff_domain: ""
  internal_domains: []

# Only configured integrations use these destinations.
qeo_source_share_domains: []
owy_replay_host: ""
owy_replay_directory: ""

# Bind each service to its Login tenant and declare any authorized local producers.
registry_service_principals: {{}}
local_storage_namespaces: {{}}

# Explicit sharing authority must be prepared before starting recipient ingress.
share:
  # Exact domains eligible for indefinite sharing. Empty means finite shares only.
  internal_domains: []
  approved_origins: []
  trusted_proxy_peer: ""
  ingress_assertion_header: X-Dewey-Tailnet-Assertion
  ingress_assertion: ""
  public_ingress_assertion_header: X-Dewey-Recipient-Assertion
  public_ingress_assertion: ""
  application_origin: ""
  content_host_suffix: ""
  session_generation: ""

ui:
  show_environment_chrome: true
""".encode("utf-8")


def _sanitize_deployment_code(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9-]+", "-", str(value or "").strip()).strip("-")
    if not cleaned:
        raise RuntimeError(
            "Dewey deployment code is required. Set DEWEY_DEPLOYMENT_CODE, "
            "DEPLOYMENT_CODE, or DAYLILY_DEPLOYMENT_CODE before generating config."
        )
    return cleaned
