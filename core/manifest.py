"""Validated provider and strategy metadata loaded from mappings/providers.yml."""

from __future__ import annotations

import functools
import ipaddress
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from schemas.models import AccessType


class StrategyDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    driver: str = Field(min_length=1)
    transport: Literal["httpx", "browser"] = "httpx"
    fallback_on_waf: bool = False
    params: dict[str, Any] = Field(default_factory=dict)


class _SafePatternParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url_include: list[str] = Field(default_factory=list, max_length=100)
    url_exclude: list[str] = Field(default_factory=list, max_length=100)

    @field_validator("url_include", "url_exclude")
    @classmethod
    def validate_url_patterns(cls, values: list[str]) -> list[str]:
        for value in values:
            _compile_safe_pattern(value)
        return values


class _SitemapJsonLdParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sitemap_url: str | None = None
    url_pattern: str | None = None

    @field_validator("url_pattern")
    @classmethod
    def validate_url_pattern(cls, value: str | None) -> str | None:
        if value is not None:
            _compile_safe_pattern(value)
        return value


class _SitemapHtmlParams(_SafePatternParams):
    sitemap_urls: list[str] = Field(default_factory=list, max_length=100)
    robots_url: str | None = None
    max_pages: int = Field(default=500, ge=1, le=500)
    selectors: dict[str, str] = Field(default_factory=dict)
    allow_dom_fallback: bool = True


class _SitemapJsonDetailParams(_SafePatternParams):
    sitemap_urls: list[str] = Field(default_factory=list, max_length=100)
    robots_url: str | None = None
    max_pages: int = Field(default=100, ge=1, le=500)
    api_url_template: str = Field(min_length=1, max_length=2048)
    headers: dict[str, str] = Field(default_factory=dict, max_length=30)
    record_path: str = Field(default="", max_length=200)
    field_map: dict[str, str] = Field(min_length=1, max_length=20)
    slug_regex: str | None = None

    @field_validator("api_url_template")
    @classmethod
    def validate_api_url_template(cls, value: str) -> str:
        if value.count("{slug}") != 1 or "{" in value.replace("{slug}", "") or "}" in value.replace("{slug}", ""):
            raise ValueError("api_url_template must contain exactly one {slug} placeholder")
        sample_url = value.replace("{slug}", "sample-slug")
        _validate_profile_url(sample_url, "api_url_template")
        if "{slug}" not in urlsplit(value).path:
            raise ValueError("api_url_template must place {slug} in the URL path")
        return value

    @field_validator("record_path")
    @classmethod
    def validate_record_path(cls, value: str) -> str:
        if value and not re.fullmatch(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*", value):
            raise ValueError("record_path must be a dotted JSON object path")
        return value

    @field_validator("field_map")
    @classmethod
    def validate_field_map(cls, value: dict[str, str]) -> dict[str, str]:
        supported_fields = {
            "name",
            "description",
            "summary",
            "learning_goals",
            "keywords",
            "category_hint",
            "duration",
            "educational_level",
            "image",
            "in_language",
            "in_languages",
        }
        unknown = set(value) - supported_fields
        if unknown:
            raise ValueError(f"Unsupported field_map targets: {', '.join(sorted(unknown))}")
        if "name" not in value:
            raise ValueError("field_map must map the required name field")
        for path in value.values():
            if not re.fullmatch(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*", path):
                raise ValueError("field_map values must be dotted JSON object paths")
        return value

    @field_validator("headers")
    @classmethod
    def validate_headers(cls, value: dict[str, str]) -> dict[str, str]:
        header_name = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
        forbidden = {
            "authorization",
            "connection",
            "content-length",
            "cookie",
            "host",
            "proxy-authorization",
            "transfer-encoding",
        }
        for name, header_value in value.items():
            if (
                not header_name.fullmatch(name)
                or name.casefold() in forbidden
                or len(header_value) > 1000
                or "\r" in header_value
                or "\n" in header_value
            ):
                raise ValueError("headers contain an invalid or restricted HTTP header")
        return value

    @field_validator("slug_regex")
    @classmethod
    def validate_slug_regex(cls, value: str | None) -> str | None:
        if value is not None:
            _compile_safe_pattern(value)
        return value


class _JsonLdItemListParams(_SafePatternParams):
    seed_urls: list[str] = Field(default_factory=list, max_length=50)
    base_url: str | None = None
    max_pages: int = Field(default=500, ge=1, le=500)
    follow_detail: bool = True


class _HtmlCatalogParams(_SafePatternParams):
    seed_urls: list[str] = Field(default_factory=list, max_length=50)
    base_url: str | None = None
    course_info_fallback_hosts: list[str] = Field(default_factory=list, max_length=50)
    next_page_selector: str | None = None
    max_pages: int = Field(default=100, ge=1, le=500)
    complete_when_exhausted: bool = True
    selectors: dict[str, str] = Field(default_factory=dict)
    allow_dom_fallback: bool = True


class _RssCatalogParams(_SafePatternParams):
    feed_urls: list[str] = Field(default_factory=list, max_length=50)
    seed_urls: list[str] = Field(default_factory=list, max_length=50)
    max_pages: int = Field(default=100, ge=1, le=100)
    follow_detail: bool = True


_DRIVER_PARAM_MODELS: dict[str, type[BaseModel]] = {
    "sitemap_jsonld": _SitemapJsonLdParams,
    "sitemap_html": _SitemapHtmlParams,
    "sitemap_json_detail": _SitemapJsonDetailParams,
    "jsonld_itemlist": _JsonLdItemListParams,
    "html_catalog": _HtmlCatalogParams,
    "rss_catalog": _RssCatalogParams,
}

_SELECTOR_KEYS = {
    "title",
    "description",
    "course_marker",
    "language",
    "level",
    "duration",
    "category",
    "author",
    "image",
}


def _compile_safe_pattern(value: str) -> re.Pattern[str]:
    if not isinstance(value, str) or not value or len(value) > 256:
        raise ValueError("URL patterns must contain 1 to 256 characters")
    if value == ".*":
        return re.compile(value)
    in_class = False
    escaped = False
    index = 0
    while index < len(value):
        character = value[index]
        if escaped:
            escaped = False
            index += 1
            continue
        if character == "\\":
            escaped = True
            index += 1
            continue
        if character == "[":
            in_class = True
        elif character == "]":
            in_class = False
        elif not in_class and character == "{":
            quantifier = re.match(r"\{(\d+),(\d+)\}", value[index:])
            if (
                quantifier is None
                or index == 0
                or value[index - 1] != "]"
                or int(quantifier.group(2)) > 256
                or int(quantifier.group(1)) > int(quantifier.group(2))
            ):
                raise ValueError(
                    "URL patterns only allow bounded repetition of character classes"
                )
            index += quantifier.end()
            continue
        elif not in_class and character in "*+?{}()|":
            raise ValueError(
                "URL patterns use a bounded subset; quantifiers, groups, and alternation are not allowed"
            )
        index += 1
    try:
        return re.compile(value)
    except re.error as exc:
        raise ValueError(f"Invalid URL pattern: {exc}") from exc


def _validate_profile_url(value: str, field_name: str) -> str:
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"{field_name} must be a valid HTTPS URL") from exc
    host = (parsed.hostname or "").casefold().rstrip(".")
    if (
        parsed.scheme.casefold() != "https"
        or not host
        or parsed.username is not None
        or parsed.password is not None
        or port not in {None, 443}
        or host == "localhost"
        or host.endswith((".localhost", ".local"))
    ):
        raise ValueError(f"{field_name} must be a public HTTPS URL without credentials")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None and not address.is_global:
        raise ValueError(f"{field_name} must not use a non-public IP address")
    return value


def _validate_selectors(selectors: dict[str, str]) -> dict[str, str]:
    import soupsieve

    unknown = set(selectors) - _SELECTOR_KEYS
    if unknown:
        raise ValueError(f"Unsupported selector fields: {', '.join(sorted(unknown))}")
    for field_name, selector in selectors.items():
        if not selector or len(selector) > 200:
            raise ValueError("CSS selectors must contain 1 to 200 characters")
        try:
            soupsieve.compile(selector)
        except soupsieve.SelectorSyntaxError as exc:
            raise ValueError(f"Invalid CSS selector for {field_name}: {exc}") from exc
    return selectors


def _validate_strategy_params(
    driver: str,
    params: dict[str, Any],
    allowed_hosts: list[str],
) -> dict[str, Any]:
    model = _DRIVER_PARAM_MODELS.get(driver)
    if model is None:
        return params
    validated = model.model_validate(params).model_dump(exclude_none=True)
    for key in ("sitemap_url", "robots_url", "base_url"):
        value = validated.get(key)
        if isinstance(value, str):
            _validate_profile_url(value, key)
            host = (urlsplit(value).hostname or "").casefold().rstrip(".")
            if not _host_matches(host, allowed_hosts):
                raise ValueError(f"{key} host must be included in allowed_hosts")
    for key in ("sitemap_urls", "seed_urls", "feed_urls"):
        for value in validated.get(key, []):
            _validate_profile_url(value, key)
            host = (urlsplit(value).hostname or "").casefold().rstrip(".")
            if not _host_matches(host, allowed_hosts):
                raise ValueError(f"{key} host must be included in allowed_hosts")
    api_url_template = validated.get("api_url_template")
    if isinstance(api_url_template, str):
        sample_url = api_url_template.replace("{slug}", "sample-slug")
        _validate_profile_url(sample_url, "api_url_template")
        host = (urlsplit(sample_url).hostname or "").casefold().rstrip(".")
        if not _host_matches(host, allowed_hosts):
            raise ValueError("api_url_template host must be included in allowed_hosts")
    for key in ("selectors",):
        if key in validated:
            _validate_selectors(validated[key])
    next_selector = validated.get("next_page_selector")
    if next_selector is not None:
        _validate_selectors({"course_marker": next_selector})
    return validated


def _host_matches(host: str, allowed_hosts: list[str]) -> bool:
    return any(host == allowed or host.endswith(f".{allowed}") for allowed in allowed_hosts)


class ProviderDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    name: str = Field(min_length=1)
    base_url: str
    allowed_hosts: list[str]
    default_language: str
    recommended_limit: int
    requires_browser: bool
    datacenter_waf_sensitive: bool
    default_access_type: AccessType = AccessType.free_with_certificate
    access_type_mode: Literal["fixed", "detect"] = "detect"
    strategies: list[StrategyDefinition]
    enabled: bool = True

    @field_validator("id")
    @classmethod
    def validate_id(cls, value: str) -> str:
        if not re.fullmatch(r"[a-z][a-z0-9_]*", value):
            raise ValueError("provider id must be a lowercase snake-case identifier")
        return value

    @field_validator("base_url")
    @classmethod
    def validate_https_base_url(cls, value: str) -> str:
        return _validate_profile_url(value, "base_url")

    @field_validator("allowed_hosts")
    @classmethod
    def validate_allowed_hosts(cls, values: list[str]) -> list[str]:
        if not values:
            raise ValueError("allowed_hosts must not be empty")
        normalized: list[str] = []
        for value in values:
            host = value.casefold().strip().rstrip(".")
            try:
                address = ipaddress.ip_address(host)
            except ValueError:
                address = None
            if address is not None:
                if not address.is_global:
                    raise ValueError("allowed_hosts must not contain non-public IP addresses")
                host = str(address)
            else:
                labels = host.split(".")
                if (
                    not host
                    or len(host) > 253
                    or any(
                        not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                        for label in labels
                    )
                ):
                    raise ValueError(
                        "allowed_hosts entries must be valid hostnames without schemes or ports"
                    )
            if not host:
                raise ValueError(
                    "allowed_hosts entries must be valid hostnames without schemes or ports"
                )
            normalized.append(host)
        if len(set(normalized)) != len(normalized):
            raise ValueError("allowed_hosts entries must be unique")
        return normalized

    @field_validator("default_language")
    @classmethod
    def validate_default_language(cls, value: str) -> str:
        language = value.strip().casefold()
        if not re.fullmatch(r"[a-z]{2,3}", language):
            raise ValueError(
                "default_language must be a two- or three-letter BCP 47 primary subtag"
            )
        return language

    @field_validator("recommended_limit")
    @classmethod
    def validate_recommended_limit(cls, value: int) -> int:
        if value < 0:
            raise ValueError("recommended_limit must not be negative")
        return value

    @model_validator(mode="after")
    def validate_base_host(self) -> ProviderDefinition:
        base_host = (urlsplit(self.base_url).hostname or "").casefold().rstrip(".")
        if not _host_matches(base_host, self.allowed_hosts):
            raise ValueError("base_url hostname must be included in allowed_hosts")
        if not self.strategies:
            raise ValueError("providers must define at least one strategy")
        for strategy in self.strategies:
            strategy.params = _validate_strategy_params(
                strategy.driver,
                strategy.params,
                self.allowed_hosts,
            )
        return self


_ACTIVE_PROVIDER: ContextVar[ProviderDefinition | None] = ContextVar(
    "cdexer_active_provider",
    default=None,
)


@contextmanager
def provider_definition_scope(
    definition: ProviderDefinition,
) -> Iterator[None]:
    token = _ACTIVE_PROVIDER.set(definition)
    try:
        yield
    finally:
        _ACTIVE_PROVIDER.reset(token)


def _resolved_manifest_path(path: Path | None) -> Path:
    if path is not None:
        return path.expanduser().resolve()
    configured = os.environ.get("CDEXER_PROVIDERS_FILE", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    return Path(__file__).resolve().parent.parent / "mappings" / "providers.yml"


def load_provider_manifest(path: Path | None = None) -> dict[str, ProviderDefinition]:
    """Load the single authoritative provider manifest selected for this run."""
    return _load_provider_manifest_cached(str(_resolved_manifest_path(path)))


def clear_provider_manifest_cache() -> None:
    _load_provider_manifest_cached.cache_clear()


@functools.lru_cache(maxsize=16)
def _load_provider_manifest_cached(path_text: str) -> dict[str, ProviderDefinition]:
    path = Path(path_text)
    if not path.is_file():
        raise FileNotFoundError(f"Provider manifest not found: {path}")
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not isinstance(raw.get("providers"), list):
        raise ValueError("providers.yml must contain a 'providers' list")

    return validate_provider_manifest_data(raw)


def validate_provider_manifest_data(
    raw: object,
) -> dict[str, ProviderDefinition]:
    """Validate an in-memory providers.yml document and return its definitions."""
    if not isinstance(raw, dict) or not isinstance(raw.get("providers"), list):
        raise ValueError("providers.yml must contain a 'providers' list")

    definitions: dict[str, ProviderDefinition] = {}
    names: dict[str, str] = {}
    hosts: dict[str, str] = {}
    from core.drivers import available_drivers

    registered_drivers = set(available_drivers())
    for entry in raw["providers"]:
        definition = ProviderDefinition.model_validate(entry)
        if definition.id in definitions:
            raise ValueError(f"Duplicate provider id: {definition.id}")
        normalized_name = " ".join(definition.name.casefold().split())
        if normalized_name in names:
            raise ValueError(
                f"Duplicate provider name: {definition.name!r} "
                f"(already used by {names[normalized_name]!r})"
            )
        for host in definition.allowed_hosts:
            for existing_host, existing_id in hosts.items():
                if (
                    host == existing_host
                    or host.endswith(f".{existing_host}")
                    or existing_host.endswith(f".{host}")
                ):
                    raise ValueError(
                        f"Ambiguous allowed_hosts between providers "
                        f"{definition.id!r} and {existing_id!r}: {host!r}, {existing_host!r}"
                    )
        for strategy in definition.strategies:
            if strategy.driver not in registered_drivers:
                raise ValueError(
                    f"Unknown strategy driver {strategy.driver!r} for provider {definition.id!r}"
                )
        names[normalized_name] = definition.id
        hosts.update({host: definition.id for host in definition.allowed_hosts})
        definitions[definition.id] = definition
    return definitions


def resolve_provider_access_type(
    provider_id: str,
    detected: AccessType | None = None,
) -> AccessType:
    """Apply a provider's fixed access type or use its default when detection is absent."""
    provider = _ACTIVE_PROVIDER.get()
    if provider is None or provider.id != provider_id:
        provider = load_provider_manifest()[provider_id]
    if provider.access_type_mode == "fixed" or detected is None:
        return provider.default_access_type
    return detected
