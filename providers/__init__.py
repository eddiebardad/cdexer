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


def get_provider_for_url(url: str) -> ProviderBase | None:
    """Find and instantiate the first provider that can handle the URL."""
    for provider_cls in ProviderBase._registry:
        if provider_cls.can_handle(url):
            return provider_cls()
    hostname = (urlsplit(url).hostname or "").casefold()
    for definition in load_provider_manifest().values():
        if hostname in definition.allowed_hosts:
            return ManifestProvider(definition)
    return None

def get_provider_by_name(name: str) -> ProviderBase | None:
    """Find and instantiate a provider explicitly by its class or provider_name."""
    name_normalized = _normalize_provider_name(name)
    for provider_cls in ProviderBase._registry:
        registered_names = {
            _normalize_provider_name(provider_cls.provider_name),
            _normalize_provider_name(provider_cls.__name__),
            *(
                _normalize_provider_name(alias)
                for alias in provider_cls.provider_aliases
            ),
        }
        if name_normalized in registered_names:
            return provider_cls()
    for provider_id, definition in load_provider_manifest().items():
        if name_normalized in {
            _normalize_provider_name(provider_id),
            _normalize_provider_name(definition.name),
        }:
            return ManifestProvider(definition)
    return None


def _normalize_provider_name(name: str) -> str:
    return re.sub(r"[\s_-]+", "", name).casefold()
