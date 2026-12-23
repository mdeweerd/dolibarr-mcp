"""Configuration management for Dolibarr MCP Server."""

# pylint: disable=duplicate-code,f-string-without-interpolation,no-member

# pylint: disable=duplicate-code,f-string-without-interpolation,no-member

import os
import sys
from typing import List

from dotenv import load_dotenv
from pydantic import AliasChoices, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Load environment variables from .env file
load_dotenv()


class Config(BaseSettings):
    """Configuration for Dolibarr MCP Server."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        validate_assignment=True,
        extra="ignore",
    )

    dolibarr_url: str = Field(
        description="Dolibarr API URL",
        default="",
    )

    dolibarr_api_key: str = Field(
        description="Dolibarr API key",
        default="",
        validation_alias=AliasChoices("dolibarr_api_key", "api_key"),
    )

    log_level: str = Field(
        description="Logging level",
        default="INFO",
    )

    mcp_transport: str = Field(
        description="Transport for MCP server (stdio or http)",
        default="stdio",
    )

    mcp_http_host: str = Field(
        description="HTTP host/interface for MCP server",
        default="127.0.0.1",
    )

    mcp_http_port: int = Field(
        description="HTTP port for MCP server",
        default=8080,
    )

    mcp_http_token: str = Field(
        description=(
            "Bearer token required on every HTTP request (Authorization: Bearer <token>). "
            "Mandatory when the HTTP listener is not bound to a loopback address."
        ),
        default="",
    )

    mcp_public_url: str = Field(
        description=(
            "Public URL of this MCP server as clients reach it, e.g. "
            "https://mcp.example.com/. Published as the RFC 9728 'resource' "
            "identifier on /.well-known/oauth-protected-resource so clients "
            "behind a reverse proxy can validate the origin. Defaults to the "
            "raw http://host:port binding."
        ),
        default="",
    )

    mcp_auth_mode: str = Field(
        description=(
            "Authentication mode for the HTTP listener: 'token' (default) keeps the legacy "
            "static MCP_HTTP_TOKEN bearer; 'oauth' (opt-in) validates SmartAuth (Dolibarr "
            "module) OAuth2 access tokens."
        ),
        default="token",
    )

    oauth_issuer: str = Field(
        description=(
            "OAuth2 issuer URL of the SmartAuth provider. Empty = derived from "
            "DOLIBARR_URL (SmartAuth defaults its issuer to the Dolibarr root URL)."
        ),
        default="",
    )

    oauth_jwks_uri: str = Field(
        description="JWKS endpoint of the issuer. Empty = <issuer>/.well-known/jwks.json",
        default="",
    )

    oauth_audience: str = Field(
        description=(
            "Expected 'aud' claim of access tokens (the OAuth client_id registered for "
            "the MCP server in SmartAuth admin). Empty = no audience check."
        ),
        default="",
    )

    oauth_required_scopes: str = Field(
        description="Comma-separated scopes every access token must carry (empty = none required)",
        default="",
    )

    oauth_jwks_cache_seconds: int = Field(
        description="How long the fetched JWKS is cached before being refreshed",
        default=300,
    )

    oauth_api_key_cache_ttl_seconds: int = Field(
        description="TTL (seconds) of the cached per-user DOLIBARR_API_KEY resolved after OAuth validation",
        default=300,
    )

    oauth_allow_server_key_fallback: bool = Field(
        description=(
            "Allow tool calls to fall back to the configured DOLIBARR_API_KEY when the "
            "OAuth-authenticated user's own key cannot be resolved. Default false: the "
            "request is rejected 403 instead (fail closed)."
        ),
        default=False,
    )

    oauth_leeway_seconds: int = Field(
        description="Clock-skew leeway (seconds) applied to exp/nbf/iat claim checks",
        default=30,
    )

    mcp_cors_origins: str = Field(
        description="Comma-separated list of allowed CORS origins (empty = CORS disabled)",
        default="",
    )

    mcp_read_only: bool = Field(
        description="Expose only read tools (no create/update/delete/validate)",
        default=False,
    )

    mcp_enable_raw_api: bool = Field(
        description="Expose the dolibarr_raw_api escape-hatch tool",
        default=False,
    )

    allow_ref_autogen: bool = Field(
        description="Allow automatic generation of reference fields when missing",
        default=False,
    )

    ref_autogen_prefix: str = Field(
        description="Prefix to use when auto-generating references",
        default="AUTO",
    )

    debug_mode: bool = Field(
        description="Enable verbose debug logging without exposing secrets",
        default=False,
    )

    max_retries: int = Field(
        description="Maximum retries for transient HTTP errors",
        default=2,
    )

    retry_backoff_seconds: float = Field(
        description="Base backoff (seconds) for retry strategy",
        default=0.5,
    )

    mcp_api_max_concurrent: int = Field(
        description=(
            "Maximum concurrent Dolibarr API requests across all tool calls (FR-14). "
            "Excess requests wait in a fair per-user/per-tool queue; 0 disables throttling."
        ),
        default=50,
    )

    @field_validator("dolibarr_url")
    @classmethod
    def validate_dolibarr_url(cls, v: str) -> str:
        """Validate Dolibarr URL."""
        if not v:
            v = (
                os.getenv("DOLIBARR_URL")
                or os.getenv("DOLIBARR_BASE_URL")  # noqa: W503
                or os.getenv("DOLIBARR_SHOP_URL")  # noqa: W503
                or ""  # noqa: W503
            )
            if not v:
                # Print warning but don't fail
                print(
                    "⚠️ DOLIBARR_URL/DOLIBARR_BASE_URL not configured - API calls will fail",
                    file=sys.stderr,
                )
                return "https://your-dolibarr-instance.com/api/index.php"

        if not v.startswith(("http://", "https://")):
            raise ValueError("DOLIBARR_URL must start with http:// or https://")

        # Remove trailing slash if present
        v = v.rstrip("/")

        # Ensure it ends with the proper API path
        if not v.endswith("/api/index.php"):
            if "/api" in v:
                if not v.endswith("/index.php"):
                    if v.endswith("/index.php/"):
                        v = v[:-1]
                    elif not v.endswith("/index.php"):
                        v = v + "/index.php"
            else:
                v = v + "/api/index.php"

        return v

    @field_validator("dolibarr_api_key")
    @classmethod
    def validate_api_key(cls, v: str) -> str:
        """Validate API key."""
        if not v:
            v = os.getenv("DOLIBARR_API_KEY", "")
            if not v:
                print(
                    "⚠️ DOLIBARR_API_KEY not configured - API authentication will fail",
                    file=sys.stderr,
                )
                print(
                    "📝 Please set DOLIBARR_API_KEY in your .env file or Claude configuration",
                    file=sys.stderr,
                )
                return "placeholder_api_key"

        if v == "your_dolibarr_api_key_here":
            print(
                "⚠️ Using placeholder API key - please configure a real API key",
                file=sys.stderr,
            )

        return v

    @field_validator("log_level")
    @classmethod
    def validate_log_level(cls, v: str) -> str:
        """Validate log level."""
        if not v:
            v = os.getenv("LOG_LEVEL", "INFO")

        valid_levels = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
        if v.upper() not in valid_levels:
            print(f"⚠️ Invalid LOG_LEVEL '{v}', using INFO", file=sys.stderr)
            return "INFO"
        return v.upper()

    @field_validator("mcp_transport")
    @classmethod
    def validate_transport(cls, v: str) -> str:
        """Validate MCP transport selection."""
        if not v:
            v = os.getenv("MCP_TRANSPORT", "stdio")
        normalized = v.lower()
        if normalized not in {"stdio", "http"}:
            print(f"⚠️ Invalid MCP_TRANSPORT '{v}', defaulting to stdio", file=sys.stderr)
            return "stdio"
        return normalized

    @field_validator("mcp_http_host")
    @classmethod
    def validate_http_host(cls, v: str) -> str:
        """Validate HTTP host."""
        return v or os.getenv("MCP_HTTP_HOST", "127.0.0.1")

    @field_validator("mcp_auth_mode")
    @classmethod
    def validate_auth_mode(cls, v: str) -> str:
        """Validate the HTTP authentication mode."""
        normalized = (v or "token").lower()
        if normalized not in {"oauth", "token"}:
            print(f"⚠️ Invalid MCP_AUTH_MODE '{v}', defaulting to token", file=sys.stderr)
            return "token"
        return normalized

    @property
    def cors_origins(self) -> List[str]:
        """Parsed list of allowed CORS origins."""
        return [o.strip() for o in str(self.mcp_cors_origins).split(",") if o.strip()]

    @property
    def derived_oauth_issuer(self) -> str:
        """SmartAuth issuer derived from DOLIBARR_URL (the Dolibarr root URL).

        SmartAuth defaults its issuer to the Dolibarr base URL, so
        ``https://erp.example.com/api/index.php`` yields ``https://erp.example.com``.
        Returns "" when no real Dolibarr URL is configured.
        """
        url = self.dolibarr_url or ""
        if "your-dolibarr-instance.com" in url or not url.startswith(("http://", "https://")):
            return ""
        for suffix in ("/api/index.php", "/api/index.php/", "/api"):
            if url.endswith(suffix):
                return url[: -len(suffix)].rstrip("/")
        return url.rstrip("/")

    @property
    def effective_oauth_issuer(self) -> str:
        """Explicit OAUTH_ISSUER when set, otherwise derived from DOLIBARR_URL."""
        return (self.oauth_issuer or self.derived_oauth_issuer).rstrip("/")

    @property
    def effective_oauth_jwks_uri(self) -> str:
        """Explicit OAUTH_JWKS_URI when set, otherwise the issuer's well-known JWKS."""
        return self.oauth_jwks_uri or f"{self.effective_oauth_issuer}/.well-known/jwks.json"

    @property
    def oauth_required_scope_list(self) -> List[str]:
        """Parsed list of scopes required on access tokens."""
        return [s.strip() for s in str(self.oauth_required_scopes).replace(",", " ").split() if s.strip()]

    @model_validator(mode="after")
    def validate_auth_mode_exclusivity(self) -> "Config":
        """The two HTTP auth modes are mutually exclusive; fail fast on ambiguity.

        Setting MCP_AUTH_MODE=oauth together with MCP_HTTP_TOKEN is rejected, and
        MCP_AUTH_MODE=token without MCP_HTTP_TOKEN is rejected. There is no silent
        fallback between modes in either direction.
        """
        if self.mcp_auth_mode == "oauth" and self.mcp_http_token:
            raise ValueError(
                "MCP_AUTH_MODE=oauth and MCP_HTTP_TOKEN are mutually exclusive: "
                "unset MCP_HTTP_TOKEN to use OAuth2 (SmartAuth), or set MCP_AUTH_MODE=token."
            )
        if self.mcp_auth_mode == "token" and not self.mcp_http_token:
            raise ValueError("MCP_AUTH_MODE=token requires MCP_HTTP_TOKEN to be set.")
        return self

    @property
    def effective_auth_mode(self) -> str:
        """Auth mode actually applied. Modes are exclusive: no silent fallback."""
        return self.mcp_auth_mode

    @property
    def oauth_enabled(self) -> bool:
        """True when OAuth2 (SmartAuth) authentication is active for the HTTP listener."""
        return self.effective_auth_mode == "oauth" and bool(self.effective_oauth_issuer)

    @property
    def http_auth_active(self) -> bool:
        """True when the HTTP listener enforces some authentication."""
        return self.oauth_enabled or (self.effective_auth_mode == "token" and bool(self.mcp_http_token))

    @property
    def http_host_is_loopback(self) -> bool:
        """True when the HTTP listener is only reachable locally."""
        return self.mcp_http_host in {"127.0.0.1", "localhost", "::1"}

    @property
    def effective_public_url(self) -> str:
        """Public resource URL: explicit MCP_PUBLIC_URL, else the raw binding."""
        if self.mcp_public_url:
            return self.mcp_public_url.rstrip("/") + "/"
        return f"http://{self.mcp_http_host}:{self.mcp_http_port}/"

    @field_validator("mcp_http_port")
    @classmethod
    def validate_http_port(cls, v: int) -> int:
        """Validate HTTP port."""
        try:
            port = int(v)
        except Exception as exc:
            raise ValueError(f"Invalid MCP_HTTP_PORT '{v}': {exc}") from exc
        if not 1 <= port <= 65535:
            raise ValueError("MCP_HTTP_PORT must be between 1 and 65535")
        return port

    @field_validator("mcp_api_max_concurrent")
    @classmethod
    def validate_api_max_concurrent(cls, v: int) -> int:
        """Validate the API throttle cap (0 disables throttling)."""
        if v < 0:
            raise ValueError("MCP_API_MAX_CONCURRENT must be >= 0 (0 disables throttling)")
        return v

    @classmethod
    def from_env(cls) -> "Config":
        """Create configuration from environment variables with validation."""
        try:
            config = cls(
                dolibarr_url=(
                    os.getenv("DOLIBARR_URL")
                    or os.getenv("DOLIBARR_BASE_URL")  # noqa: W503
                    or os.getenv("DOLIBARR_SHOP_URL")  # noqa: W503
                    or ""  # noqa: W503
                ),
                dolibarr_api_key=os.getenv("DOLIBARR_API_KEY", ""),
                log_level=os.getenv("LOG_LEVEL", "INFO"),
            )
            if os.getenv("DEBUG_CONFIG"):
                print("✅ Config loaded:", file=sys.stderr)
                print(f"   URL: {config.dolibarr_url}", file=sys.stderr)
                print(
                    f"   API Key: {'*' * 10 if config.dolibarr_api_key else 'NOT SET'}",
                    file=sys.stderr,
                )
            return config
        except Exception as e:
            print(f"❌ Configuration Error: {e}", file=sys.stderr)
            print(file=sys.stderr)
            print("💡 Quick Setup Guide:", file=sys.stderr)
            print("1. Copy .env.example to .env", file=sys.stderr)
            print("2. Edit .env with your Dolibarr details:", file=sys.stderr)
            print(
                "   DOLIBARR_URL=https://your-dolibarr-instance.com",
                file=sys.stderr,
            )
            print(
                "   (or DOLIBARR_BASE_URL=https://your-dolibarr-instance.com/api/index.php/)",
                file=sys.stderr,
            )
            print("   DOLIBARR_API_KEY=your_api_key_here", file=sys.stderr)
            print(file=sys.stderr)
            print("🔧 Dolibarr API Key Setup:", file=sys.stderr)
            print("   1. Login to Dolibarr as admin", file=sys.stderr)
            print("   2. Go to: Home → Setup → Modules", file=sys.stderr)
            print("   3. Enable: 'Web Services API REST (developer)'", file=sys.stderr)
            print("   4. Go to: Home → Setup → API/Web services", file=sys.stderr)
            print("   5. Create a new API key", file=sys.stderr)
            print(file=sys.stderr)
            raise

    def validate_config(self) -> None:
        """Validate current configuration values."""
        self.dolibarr_url = type(self).validate_dolibarr_url(self.dolibarr_url)
        self.dolibarr_api_key = type(self).validate_api_key(self.dolibarr_api_key)
        self.log_level = type(self).validate_log_level(self.log_level)

        if self.dolibarr_url.endswith("your-dolibarr-instance.com/api/index.php") or self.dolibarr_api_key in {
            "",
            "placeholder_api_key",
            "your_dolibarr_api_key_here",
        }:
            raise ValueError("Dolibarr configuration is incomplete")

    @property
    def api_key(self) -> str:
        """Backward compatibility for api_key property."""
        return self.dolibarr_api_key

    @api_key.setter
    def api_key(self, value: str) -> None:
        """Allow updating the API key via legacy attribute."""
        self.dolibarr_api_key = value
