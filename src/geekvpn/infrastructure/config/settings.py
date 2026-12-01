"""Typed, validated configuration.

Rules:
* Configuration comes from the environment only. No config files, no defaults
  that are unsafe in production.
* Secrets are ``SecretStr`` so they cannot be logged by accident.
* Nested sections use a double underscore: ``POSTGRES__PASSWORD``.
* ``get_settings()`` is cached: settings are read once per process.
"""

from __future__ import annotations

import enum
from datetime import timedelta
from functools import lru_cache
from typing import Annotated, Literal

from pydantic import Field, SecretStr, computed_field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

#: Any secret that still equals this is a configuration error in production.
#: pydantic-settings JSON-decodes a complex type straight from the
#: environment, *before* any `mode="before"` validator runs - so a
#: comma-separated value raised SettingsError at the source and the
#: splitter below never saw it. NoDecode hands the raw string over instead,
#: which is what makes `A,B` in a .env file work.
CommaSeparated = Annotated[tuple[str, ...], NoDecode]

INSECURE_SECRET_PREFIX = "insecure-development-key"  # noqa: S105 - a constant name, not a credential
_DEV_SECRET = "insecure-development-key-do-not-use-in-production"  # noqa: S105 - a constant name, not a credential


class Environment(str, enum.Enum):
    LOCAL = "local"
    DEV = "dev"
    STAGING = "staging"
    PRODUCTION = "production"

    @property
    def is_deployed(self) -> bool:
        return self is not Environment.LOCAL


class Section(BaseSettings):
    """Base for every settings group, purely to ignore keys it does not know.

    pydantic-settings forbids unknown fields by default, and a nested model
    receives every `PREFIX__*` variable whether or not it declares one. The
    root `Settings` below deliberately ignores extras; the sections did not,
    so the root's decision never applied to anything.

    What that cost: one `.env` is shared by the api, bot, worker and migrate
    containers, and a blue/green deploy updates their images at different
    moments. Adding a key for a setting a newer image understands therefore
    crash-looped every container still running the older one, with a pydantic
    traceback rather than a message naming the key - the platform taken down by
    a line of configuration that was correct.

    A typo now goes unnoticed here, which is the trade. It is the cheaper half:
    a mistyped key means the real one is absent, and anything that must be set
    is already guarded in `_production_guardrails`.
    """

    model_config = SettingsConfigDict(extra="ignore")


class AppSettings(Section):
    name: str = "geekvpn"
    env: Environment = Environment.LOCAL
    debug: bool = False
    base_url: str = "http://localhost:8000"
    #: Where the admin panel is served, for links that a person opens rather
    #: than a client calls - today, the "choose your password" link a new
    #: reseller is sent. Empty is honest rather than guessed: a link built
    #: against the API's base URL would render, look right, and 404.
    admin_url: str = ""
    request_timeout_seconds: float = 30.0
    #: A directory every API worker of one container can write to. Set when the
    #: container runs several uvicorn workers: each writes its metrics there
    #: and `/metrics` adds them up, because a scrape reaches only one worker
    #: and its numbers alone read to Prometheus as a restart on every scrape.
    #: Empty means one process, whose own registry is the whole answer.
    metrics_dir: str = ""


class LoggingSettings(Section):
    level: str = "INFO"
    #: Shadows the deprecated `BaseModel.json` method. Kept because the name
    #: is the documented `LOGGING__JSON` environment variable, and renaming
    #: the field would silently ignore every existing deployment's setting.
    json: bool = True  # type: ignore[assignment]
    # Values never written to logs, whatever the key path.
    redact_keys: tuple[str, ...] = (
        "password",
        "token",
        "secret",
        "authorization",
        "api_key",
        "init_data",
        "refresh_token",
        "access_token",
        "totp_code",
        "totp_secret",
    )

    @field_validator("level")
    @classmethod
    def _upper(cls, value: str) -> str:
        level = value.upper()
        allowed = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
        if level not in allowed:
            raise ValueError(f"level must be one of {sorted(allowed)}")
        return level


class PostgresSettings(Section):
    host: str = "postgres"
    port: int = 5432
    user: str = "geekvpn"
    password: SecretStr = SecretStr("geekvpn")
    db: str = "geekvpn"
    pool_size: int = 10
    max_overflow: int = 10
    pool_timeout_seconds: int = 10
    pool_recycle_seconds: int = 1800
    echo: bool = False

    def dsn(self, *, driver: str = "postgresql+asyncpg") -> str:
        pwd = self.password.get_secret_value()
        return f"{driver}://{self.user}:{pwd}@{self.host}:{self.port}/{self.db}"

    @computed_field  # type: ignore[prop-decorator]
    @property
    def safe_dsn(self) -> str:
        """DSN with the password masked - safe to log."""
        return f"postgresql+asyncpg://{self.user}:***@{self.host}:{self.port}/{self.db}"


class RedisSettings(Section):
    host: str = "redis"
    port: int = 6379
    db: int = 0
    password: SecretStr | None = None
    socket_timeout_seconds: float = 5.0
    max_connections: int = 50

    def dsn(self) -> str:
        auth = f":{self.password.get_secret_value()}@" if self.password else ""
        return f"redis://{auth}{self.host}:{self.port}/{self.db}"


class TelegramSettings(Section):
    bot_token: SecretStr = SecretStr("")
    webhook_base_url: str = ""
    webhook_path: str = "/telegram/webhook"
    webhook_secret: SecretStr = SecretStr("")
    set_webhook_on_startup: bool = False
    #: How updates reach the bot. `webhook` is the normal case: Telegram calls
    #: us. `polling` is for when nothing outside can reach this server - an
    #: Iranian server during an international outage - and the bot fetches its
    #: own updates instead, through the proxy if one is configured. Switching
    #: is a `.env` change and a restart of the bot container, in either
    #: direction: each mode puts the webhooks where it needs them on start-up.
    mode: Literal["webhook", "polling"] = "webhook"
    parse_mode: str = "HTML"
    #: Where the Bot API is. Empty is api.telegram.org. Set it to a relay - a
    #: Cloudflare Worker that forwards to Telegram, see
    #: `docker/cloudflare/telegram-relay.js` - when the server cannot reach
    #: Telegram itself and no proxy gets through.
    api_base_url: str = ""
    #: How old signed Telegram auth data may be before it is rejected.
    auth_max_age_seconds: int = 86_400
    #: The same, for initData presented as a per-request Mini App credential.
    #: Much shorter on purpose; raise it if operators report Mini App sessions
    #: expiring mid-use, since Telegram does not refresh `auth_date` for an
    #: open Mini App.
    mini_app_request_max_age_seconds: int = 900
    #: Where the Mini App is served. The bot publishes this as its menu button
    #: on startup, which is the only route a customer has into the Mini App -
    #: nothing in the product renders a WebApp button, so while this was unset
    #: the Mini App could only be reached by whatever URL happened to be typed
    #: into BotFather by hand. Empty leaves the menu button alone.
    mini_app_url: str = ""
    #: The platform bot's @username, without the @. The Android app's sign-in
    #: link is `t.me/<this>?start=applogin_...`, and the API process has no
    #: bot of its own to ask. Empty disables app sign-in (the start endpoint
    #: answers 503) rather than handing out a link to nowhere.
    bot_username: str = ""
    #: Whether the Mini App, opened in an ordinary browser, offers Telegram's
    #: Login Widget. Off by default because the widget only works once the
    #: bot's domain is linked in BotFather (`/setdomain`) to the host that
    #: serves the Mini App; switched on before that, the button shows Telegram's
    #: "Bot domain invalid" and the customer is stuck on it. Off, the browser
    #: page still explains itself and links back into Telegram.
    login_widget_enabled: bool = False
    #: Sticker pack the bot decorates its screens from, by set name - the
    #: part after `t.me/addstickers/`. Empty disables stickers entirely.
    #:
    #: A name rather than a list of file ids because ids are issued by
    #: Telegram and cannot be written down in advance; the bot reads the
    #: pack once and matches each screen to the sticker whose own emoji
    #: fits it. Swapping packs is then a settings change.
    #: `UtyaDuckFull` rather than `UtyaDuck`: the larger set covers far more
    #: emoji, so more screens get a sticker that is actually about them
    #: instead of falling through to a shared second choice.
    sticker_set: str = "UtyaDuckFull"

    @computed_field  # type: ignore[prop-decorator]
    @property
    def webhook_url(self) -> str:
        return f"{self.webhook_base_url.rstrip('/')}{self.webhook_path}"


class SecuritySettings(Section):
    secret_key: SecretStr = SecretStr(_DEV_SECRET)
    cors_origins: CommaSeparated = ()

    #: Master secret for data encrypted at rest. Deliberately separate from
    #: ``secret_key``: sharing one secret would couple the two rotations
    #: permanently, so the JWT key could never be rotated without re-encrypting
    #: every stored card number.
    encryption_master_key: SecretStr = SecretStr(_DEV_SECRET)
    encryption_active_key_id: str = "k1"
    #: Keys that must still decrypt but must no longer encrypt, during rotation.
    encryption_retired_key_ids: CommaSeparated = ()

    #: Number of reverse proxies in front of the application. Used to read
    #: ``X-Forwarded-For`` from the right, so a client-supplied leftmost entry
    #: cannot impersonate an allowlisted address. Zero means "trust no
    #: forwarding header at all", which is correct when there is no proxy.
    trusted_proxy_count: int = 0

    #: Explicit CORS lists rather than a wildcard. A wildcard method list also
    #: permits methods the API does not implement, which is free reconnaissance.
    cors_allow_methods: CommaSeparated = ("GET", "POST", "PATCH", "PUT", "DELETE", "OPTIONS")
    cors_allow_headers: CommaSeparated = (
        "Authorization",
        "Content-Type",
        "Idempotency-Key",
        "X-CSRF-Token",
        "X-Device-Label",
        "X-Correlation-Id",
    )

    @field_validator("cors_origins", mode="before")
    @classmethod
    def _split(cls, value: object) -> object:
        if isinstance(value, str):
            return tuple(item.strip() for item in value.split(",") if item.strip())
        return value

    @field_validator(
        "encryption_retired_key_ids",
        "cors_allow_methods",
        "cors_allow_headers",
        mode="before",
    )
    @classmethod
    def _split_tuple(cls, value: object) -> object:
        if isinstance(value, str):
            return tuple(item.strip() for item in value.split(",") if item.strip())
        return value


class AuthSettings(Section):
    """Token lifetimes and admin login hardening.

    Defaults encode a deliberate position:

    * a 15-minute access token bounds the damage of a leaked token while
      keeping the database out of the request path;
    * customers get a 30-day refresh window because forcing a re-login to
      check remaining traffic is hostile;
    * admins get 12 hours, because an admin session is a payment-approval
      session;
    * both have an absolute cap, so no session lives forever by being used.
    """

    #: Separate from SECURITY__SECRET_KEY so JWT signing can be rotated on its
    #: own. Falls back to the application secret when unset.
    jwt_secret_key: SecretStr | None = None
    jwt_issuer: str = "geekvpn"
    jwt_audience: str = "geekvpn-clients"

    access_token_ttl_minutes: int = 15

    user_refresh_ttl_days: int = 30
    user_absolute_ttl_days: int = 180

    admin_refresh_ttl_hours: int = 12
    admin_absolute_ttl_hours: int = 24

    #: Empty means "any IP". Set it and only these addresses may reach the
    #: admin login endpoint.
    admin_ip_allowlist: CommaSeparated = ()

    #: One-time bootstrap of the first super admin. Remove after first boot.
    bootstrap_admin_username: str | None = None
    bootstrap_admin_password: SecretStr | None = None

    @field_validator("admin_ip_allowlist", mode="before")
    @classmethod
    def _split(cls, value: object) -> object:
        if isinstance(value, str):
            return tuple(item.strip() for item in value.split(",") if item.strip())
        return value

    @property
    def access_ttl(self) -> timedelta:
        return timedelta(minutes=self.access_token_ttl_minutes)

    @property
    def user_refresh_ttl(self) -> timedelta:
        return timedelta(days=self.user_refresh_ttl_days)

    @property
    def user_absolute_ttl(self) -> timedelta:
        return timedelta(days=self.user_absolute_ttl_days)

    @property
    def admin_refresh_ttl(self) -> timedelta:
        return timedelta(hours=self.admin_refresh_ttl_hours)

    @property
    def admin_absolute_ttl(self) -> timedelta:
        return timedelta(hours=self.admin_absolute_ttl_hours)


class AppReleaseSettings(Section):
    """Where the Android app learns about its own updates (`GET /api/app/version`).

    The app is not on Google Play, so nothing else tells a customer a new
    version exists. Releases are the GitHub Releases the app's CI publishes
    for a `v*` tag; this API only reads the latest one and hands it on.
    """

    #: `owner/repo` of the app. Empty switches update checks off: the endpoint
    #: answers with no release rather than guessing a repository.
    github_repo: str = ""
    #: A copy of the release files reachable from Iran, e.g.
    #: `https://dl.example.ir/geekvpn`. The APK is then fetched from
    #: `<this>/<file name>` instead of GitHub. The app checks the SHA-256
    #: GitHub publishes for each file, so a mirror cannot swap the content.
    mirror_base_url: str = ""
    #: Versions older than this (e.g. `1.2.0`) are told the update is required.
    min_version: str = ""
    #: How long one answer from GitHub is reused. The unauthenticated API
    #: allows 60 requests an hour per address.
    cache_seconds: int = 600
    #: `owner/repo` of the desktop app (Windows, macOS, Linux). Its release
    #: workflow attaches a signed `latest.json`; `/api/app/desktop/update/...`
    #: hands the matching entry to the app. Empty switches desktop updates off.
    #: The files are fetched from `mirror_base_url` too when it is set; the
    #: app checks each package's minisign signature, so the mirror cannot
    #: swap one.
    desktop_github_repo: str = ""
    #: Desktop versions older than this are told the update is required.
    desktop_min_version: str = ""


class PushSettings(Section):
    """Firebase Cloud Messaging for the Android app (e.g. support replies).

    The service account's JSON key from the Firebase console (Project
    settings -> Service accounts -> Generate new private key), either as the
    JSON itself or base64 of it. Empty switches app push off; Telegram
    delivery is unaffected either way.
    """

    fcm_service_account: SecretStr = SecretStr("")


class ProxySettings(Section):
    """A SOCKS5 proxy for the hosts an Iranian server cannot reach directly.

    `socks5://user:pass@host:port`. Empty, every call goes direct. Which hosts
    use it is decided in `infrastructure/outbound_proxy.py`; `extra_hosts` adds
    to that list, comma-separated.
    """

    url: SecretStr = SecretStr("")
    extra_hosts: str = ""


class Settings(BaseSettings):
    """Root settings object. Inject it; never read ``os.environ`` elsewhere."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_nested_delimiter="__",
        extra="ignore",
        frozen=True,
    )

    app: AppSettings = Field(default_factory=AppSettings)
    logging: LoggingSettings = Field(default_factory=LoggingSettings)
    postgres: PostgresSettings = Field(default_factory=PostgresSettings)
    redis: RedisSettings = Field(default_factory=RedisSettings)
    telegram: TelegramSettings = Field(default_factory=TelegramSettings)
    security: SecuritySettings = Field(default_factory=SecuritySettings)
    auth: AuthSettings = Field(default_factory=AuthSettings)
    app_release: AppReleaseSettings = Field(default_factory=AppReleaseSettings)
    push: PushSettings = Field(default_factory=PushSettings)
    proxy: ProxySettings = Field(default_factory=ProxySettings)

    @property
    def jwt_secret(self) -> str:
        secret = self.auth.jwt_secret_key or self.security.secret_key
        return secret.get_secret_value()

    @model_validator(mode="after")
    def _production_guardrails(self) -> Settings:
        """Fail fast at boot rather than leak an insecure default into production."""
        if not self.app.env.is_deployed:
            return self

        problems: list[str] = []
        if self.app.debug:
            problems.append("APP__DEBUG must be false outside local")
        if not self.logging.json:
            problems.append("LOGGING__JSON must be true outside local")
        if self.security.secret_key.get_secret_value().startswith(INSECURE_SECRET_PREFIX):
            problems.append("SECURITY__SECRET_KEY must be set")
        if self.jwt_secret.startswith(INSECURE_SECRET_PREFIX):
            # The value shipped in .env.example. Checked separately from
            # SECURITY__SECRET_KEY because jwt_secret falls back to it, so a
            # deployment could pass that check and still sign tokens with
            # the placeholder from the repository.
            problems.append("AUTH__JWT_SECRET_KEY must be set")
        if len(self.jwt_secret) < 32:
            problems.append("The JWT signing secret must be at least 32 characters")
        if self.postgres.password.get_secret_value() in {"", "geekvpn", "postgres"}:
            problems.append("POSTGRES__PASSWORD must not be a default value")
        if not self.telegram.bot_token.get_secret_value():
            problems.append("TELEGRAM__BOT_TOKEN is required to verify Telegram logins")
        if not self.telegram.webhook_secret.get_secret_value():
            problems.append("TELEGRAM__WEBHOOK_SECRET is required")
        if self.auth.bootstrap_admin_password is not None:
            problems.append("AUTH__BOOTSTRAP_ADMIN_PASSWORD must be removed after the first boot")
        master_key = self.security.encryption_master_key.get_secret_value()
        if master_key.startswith(INSECURE_SECRET_PREFIX):
            problems.append("SECURITY__ENCRYPTION_MASTER_KEY must be set")
        if len(master_key) < 32:
            problems.append("SECURITY__ENCRYPTION_MASTER_KEY must be at least 32 characters")
        if master_key == self.security.secret_key.get_secret_value():
            # Not a style rule. Sharing one secret means the JWT key can never be
            # rotated without re-encrypting every stored card number, so the two
            # rotations become permanently coupled and neither ever happens.
            problems.append("SECURITY__ENCRYPTION_MASTER_KEY must differ from SECURITY__SECRET_KEY")
        if "*" in self.security.cors_origins:
            problems.append("SECURITY__CORS_ORIGINS must list exact origins, never '*'")
        if problems:
            raise ValueError("Invalid production configuration: " + "; ".join(problems))
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Process-wide settings singleton. Call ``get_settings.cache_clear()`` in tests."""
    return Settings()
