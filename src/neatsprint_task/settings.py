from neatsprint_lib.settings import ServiceSettings


class Settings(ServiceSettings):
    service_name: str = "task"
    api_prefix: str = "tasks"
    bootstrap_token: str | None = None
    service_token: str | None = None
    team_internal_url: str = "http://neatsprint-team:8000"
    iam_internal_url: str = "http://neatsprint-iam:8000"
    outbox_enabled: bool = True
    outbox_stream: str = "neatsprint.events"
    events_consumer_enabled: bool = True
    events_consumer_group: str = "task-access-cache"
    s3_endpoint: str | None = None
    s3_public_endpoint: str | None = None
    s3_bucket: str = "neatsprint"
    s3_access_key: str | None = None
    s3_secret_key: str | None = None
    s3_region: str = "us-east-1"
    clamav_host: str | None = None
    clamav_port: int = 3310

    # Seals GitHub webhook secrets at rest (P2-T12). 32 raw bytes or base64.
    integration_encryption_key: str | None = None
    # AI retrieval index (P3-T08). Best effort: failures never fail the write.
    ai_index_enabled: bool = True
    ai_internal_url: str = "http://neatsprint-ai:8000"
    ai_index_timeout_seconds: float = 3.0

    # Public base used to show the copyable GitHub webhook URL.
    public_api_base_url: str = "http://localhost:8000"


settings = Settings()
