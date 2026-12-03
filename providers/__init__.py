import importlib
import pkgutil
import re
from collections.abc import Iterator
from urllib.parse import urlsplit

from core.manifest import ProviderDefinition, load_provider_manifest
from schemas.models import Course

from .base import ProviderBase

# Auto-import all modules in this package so their __init_subclass__ runs
for module_info in pkgutil.iter_modules(__path__):
    importlib.import_module(f".{module_info.name}", package=__name__)


class ManifestProvider(ProviderBase):
    """Generic adapter for providers whose strategy is fully declarative."""

    provider_name = "Base"

    def __init__(self, definition: ProviderDefinition) -> None:
        super().__init__()
        self.definition = definition
        self.provider_name = definition.name
        self.default_url = definition.base_url

    @classmethod
    def can_handle(cls, url: str) -> bool:
        del url
        return False

    def scrape(
        self,
        url: str,
        render: bool = False,
        limit: int = 0,
        enable_modules: bool = False,
    ) -> Iterator[Course]:
        del render
        from core.strategy import StrategyRunner

        yield from StrategyRunner({self.definition.id: self.definition}).run_streaming(
            self.definition.id,
            self,
            url,
            limit=limit,
            enable_modules=enable_modules,
        )


def _host_matches(hostname: str, allowed_hosts: tuple[str, ...] | list[str]) -> bool:
    host = hostname.casefold().rstrip(".")
    return any(
        host == allowed.casefold().rstrip(".")
        or host.endswith(f".{allowed.casefold().rstrip('.')}")
        for allowed in allowed_hosts
    )


def _provider_class(provider_id: str) -> type[ProviderBase] | None:
    return next(
        (
            provider_cls
            for provider_cls in ProviderBase._registry
            if provider_cls.provider_id == provider_id
        ),
        None,
    )


def _instantiate_provider(definition: ProviderDefinition) -> ProviderBase:
    provider_cls = _provider_class(definition.id)
    if provider_cls is not None:
        instance = provider_cls()
        instance.default_url = definition.base_url
        return instance
    return ManifestProvider(definition)


def get_provider_for_url(
    url: str,
    manifest: dict[str, ProviderDefinition] | None = None,
) -> ProviderBase | None:
    """Resolve URLs only through enabled definitions in the active manifest."""
    definitions = manifest if manifest is not None else load_provider_manifest()
    hostname = (urlsplit(url).hostname or "").casefold()
    for definition in definitions.values():
        if definition.enabled and _host_matches(hostname, definition.allowed_hosts):
            return _instantiate_provider(definition)
    if manifest is None:
        for provider_cls in ProviderBase._registry:
            if provider_cls.provider_id is None and provider_cls.can_handle(url):
                return provider_cls()
    return None


def get_provider_by_name(
    name: str,
    manifest: dict[str, ProviderDefinition] | None = None,
    *,
    allow_disabled: bool = False,
) -> ProviderBase | None:
    """Resolve aliases only for providers present in the active manifest."""
    definitions = manifest if manifest is not None else load_provider_manifest()
    name_normalized = _normalize_provider_name(name)
    for provider_id, definition in definitions.items():
        provider_cls = _provider_class(provider_id)
        accepted_names = {
            _normalize_provider_name(provider_id),
            _normalize_provider_name(definition.name),
        }
        if provider_cls is not None:
            accepted_names.update(
                _normalize_provider_name(alias)
                for alias in (
                    provider_cls.provider_name,
                    provider_cls.__name__,
                    *provider_cls.provider_aliases,
                )
            )
        if name_normalized in accepted_names:
            if not definition.enabled and not allow_disabled:
                return None
            return _instantiate_provider(definition)
    if manifest is None:
        for provider_cls in ProviderBase._registry:
            if provider_cls.provider_id is None:
                accepted_names = {
                    _normalize_provider_name(provider_cls.provider_name),
                    _normalize_provider_name(provider_cls.__name__),
                    *(
                        _normalize_provider_name(alias)
                        for alias in provider_cls.provider_aliases
                    ),
                }
                if name_normalized in accepted_names:
                    return provider_cls()
    return None


def _normalize_provider_name(name: str) -> str:
    return re.sub(r"[\s_-]+", "", name).casefold()
