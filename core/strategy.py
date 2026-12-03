"""Sequential execution and fallback policy for provider strategies."""

from __future__ import annotations

import json
import tempfile
from collections.abc import Iterator
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from core.drivers import run_driver
from core.exceptions import (
    BrowserUnavailableError,
    HTTPStatusError,
    NetworkError,
    ParsingError,
    QualityGateError,
    UpstreamFormatError,
    WAFChallengeError,
)
from core.manifest import ProviderDefinition, StrategyDefinition, load_provider_manifest
from core.quality import BatchQualityGate
from schemas.models import AccessType, Course
from utils.logger import get_logger

logger = get_logger(__name__)
_TRANSPORT_AWARE_DRIVERS = {
    "sitemap_html",
    "jsonld_itemlist",
    "html_catalog",
    "rss_catalog",
}


class _ObservedSkipUrls(set[str]):
    """Track whether a strategy actually encountered a previously exported URL."""

    observed = False

    def __contains__(self, value: object) -> bool:
        found = super().__contains__(value)
        if found:
            self.observed = True
        return found


def _restore_validated_course(line: str) -> Course:
    """Rebuild a course from our validated stage without running model validators again."""
    data = json.loads(line)
    if not isinstance(data, dict):
        raise ValueError("Staged course record must be a JSON object")
    access_type = data.get("access_type")
    last_seen_at = data.get("last_seen_at")
    if not isinstance(access_type, str) or not isinstance(last_seen_at, str):
        raise ValueError("Staged course is missing typed access or timestamp data")
    data["access_type"] = AccessType(access_type)
    data["last_seen_at"] = datetime.fromisoformat(last_seen_at.replace("Z", "+00:00"))
    return Course.model_construct(**data)


class StrategyRunner:
    def __init__(
        self,
        manifest: dict[str, ProviderDefinition] | None = None,
    ) -> None:
        self.manifest = manifest if manifest is not None else load_provider_manifest()

    def run(
        self,
        provider_id: str,
        adapter: object,
        url: str,
        *,
        limit: int = 0,
        enable_modules: bool = False,
        since: str | None = None,
        cache_dir: str | None = None,
    ) -> list[Course]:
        provider = self.manifest[provider_id]
        blocked_hosts: set[str] = set()
        http_waf_hosts: set[str] = set()
        last_error: Exception | None = None
        enrichment_fallback: list[Course] | None = None
        strategies = provider.strategies

        for index, strategy in enumerate(strategies):
            target_host = self._strategy_host(provider, strategy)
            if target_host in blocked_hosts or (
                target_host in http_waf_hosts
                and strategy.transport != "browser"
                and not strategy.fallback_on_waf
            ):
                logger.warning(
                    "StrategyRunner skipped provider=%s driver=%s host=%s reason=waf_blocked",
                    provider_id,
                    strategy.driver,
                    target_host,
                )
                continue

            try:
                driver_options: dict[str, Any] = {}
                if since is not None:
                    driver_options["since"] = since
                if cache_dir is not None:
                    driver_options["cache_dir"] = cache_dir
                if strategy.driver in _TRANSPORT_AWARE_DRIVERS:
                    driver_options["transport"] = strategy.transport
                raw_courses = run_driver(
                    strategy.driver,
                    adapter,
                    url,
                    provider,
                    strategy.params,
                    limit,
                    enable_modules,
                    **driver_options,
                )
                normalized_courses = [
                    Course.model_validate(
                        {
                            **course.model_dump(),
                            "provider": provider.name,
                            "in_language": course.in_language or provider.default_language,
                            "access_type": (
                                provider.default_access_type
                                if provider.access_type_mode == "fixed"
                                else course.access_type
                            ),
                        }
                    )
                    for course in raw_courses
                ]
                courses = BatchQualityGate.validate(normalized_courses, provider)
            except HTTPStatusError as exc:
                last_error = exc
                if exc.waf_blocked and exc.host:
                    if strategy.transport == "browser":
                        blocked_hosts.add(exc.host)
                    else:
                        http_waf_hosts.add(exc.host)
                self._warn(provider_id, strategy, exc)
                continue
            except WAFChallengeError as exc:
                last_error = exc
                if exc.host:
                    if strategy.transport == "browser":
                        blocked_hosts.add(exc.host)
                    else:
                        http_waf_hosts.add(exc.host)
                self._warn(provider_id, strategy, exc)
                continue
            except (
                BrowserUnavailableError,
                NetworkError,
                UpstreamFormatError,
                ParsingError,
                QualityGateError,
            ) as exc:
                last_error = exc
                self._warn(provider_id, strategy, exc)
                continue

            if not courses:
                logger.warning(
                    "StrategyRunner warning provider=%s driver=%s reason=zero_courses",
                    provider_id,
                    strategy.driver,
                )
                continue

            if (
                len(courses) >= 5
                and all(not course.description for course in courses)
                and index + 1 < len(strategies)
            ):
                enrichment_fallback = courses
                logger.warning(
                    "StrategyRunner warning provider=%s driver=%s "
                    "reason=description_enrichment_fallback",
                    provider_id,
                    strategy.driver,
                )
                continue

            if enrichment_fallback is not None:
                return self._merge_enrichment(enrichment_fallback, courses)
            return courses

        if enrichment_fallback is not None:
            return enrichment_fallback
        if last_error is not None:
            raise last_error
        return []

    def run_streaming(
        self,
        provider_id: str,
        adapter: object,
        url: str,
        *,
        limit: int = 0,
        enable_modules: bool = False,
        since: str | None = None,
        skip_urls: set[str] | None = None,
        cache_dir: str | None = None,
    ) -> Iterator[Course]:
        """Yield one strategy's quality-checked results without holding its batch in RAM."""
        provider = self.manifest[provider_id]
        blocked_hosts: set[str] = set()
        http_waf_hosts: set[str] = set()
        last_error: Exception | None = None

        for strategy in provider.strategies:
            target_host = self._strategy_host(provider, strategy)
            if target_host in blocked_hosts or (
                target_host in http_waf_hosts
                and strategy.transport != "browser"
                and not strategy.fallback_on_waf
            ):
                logger.warning(
                    "StrategyRunner skipped provider=%s driver=%s host=%s reason=waf_blocked",
                    provider_id,
                    strategy.driver,
                    target_host,
                )
                continue
            observed_skip_urls = _ObservedSkipUrls(skip_urls or ())
            try:
                with tempfile.TemporaryFile(
                    mode="w+",
                    encoding="utf-8",
                    newline="\n",
                ) as stage:
                    if strategy.driver in _TRANSPORT_AWARE_DRIVERS:
                        raw_courses = run_driver(
                            strategy.driver,
                            adapter,
                            url,
                            provider,
                            strategy.params,
                            limit,
                            enable_modules,
                            since,
                            observed_skip_urls,
                            cache_dir,
                            strategy.transport,
                        )
                    else:
                        raw_courses = run_driver(
                            strategy.driver,
                            adapter,
                            url,
                            provider,
                            strategy.params,
                            limit,
                            enable_modules,
                            since,
                            observed_skip_urls,
                            cache_dir,
                        )

                    def normalized_courses(
                        candidates=raw_courses,
                    ):
                        for course in candidates:
                            yield Course.model_validate(
                                {
                                    **course.model_dump(),
                                    "provider": provider.name,
                                    "in_language": (
                                        course.in_language or provider.default_language
                                    ),
                                    "access_type": (
                                        provider.default_access_type
                                        if provider.access_type_mode == "fixed"
                                        else course.access_type
                                    ),
                                }
                            )

                    count = BatchQualityGate.validate_to_stream(
                        normalized_courses(),
                        provider,
                        stage,
                        prior_valid_count=len(skip_urls or ()),
                        observed_skip_urls=observed_skip_urls,
                    )
                    if count == 0:
                        if observed_skip_urls.observed:
                            return
                        logger.warning(
                            "StrategyRunner warning provider=%s driver=%s reason=zero_courses",
                            provider_id,
                            strategy.driver,
                        )
                        continue
                    stage.seek(0)
                    for line in stage:
                        yield _restore_validated_course(line)
                return
            except HTTPStatusError as exc:
                last_error = exc
                if exc.waf_blocked and exc.host:
                    if strategy.transport == "browser":
                        blocked_hosts.add(exc.host)
                    else:
                        http_waf_hosts.add(exc.host)
                self._warn(provider_id, strategy, exc)
            except WAFChallengeError as exc:
                last_error = exc
                if exc.host:
                    if strategy.transport == "browser":
                        blocked_hosts.add(exc.host)
                    else:
                        http_waf_hosts.add(exc.host)
                self._warn(provider_id, strategy, exc)
            except (
                BrowserUnavailableError,
                NetworkError,
                UpstreamFormatError,
                ParsingError,
                QualityGateError,
            ) as exc:
                last_error = exc
                self._warn(provider_id, strategy, exc)

        if last_error is not None:
            raise last_error

    @staticmethod
    def _strategy_host(
        provider: ProviderDefinition,
        strategy: StrategyDefinition,
    ) -> str:
        target = (
            strategy.params.get("url")
            or strategy.params.get("sitemap_url")
            or next(iter(strategy.params.get("sitemap_urls", [])), None)
            or next(iter(strategy.params.get("feed_urls", [])), None)
            or next(iter(strategy.params.get("seed_urls", [])), None)
            or strategy.params.get("host")
            or provider.base_url
        )
        target_text = str(target)
        if "://" not in target_text:
            target_text = f"https://{target_text}"
        return (urlsplit(target_text).hostname or "").casefold()

    @staticmethod
    def _warn(
        provider_id: str,
        strategy: StrategyDefinition,
        exc: Exception,
    ) -> None:
        logger.warning(
            "StrategyRunner warning provider=%s driver=%s error=%s",
            provider_id,
            strategy.driver,
            exc,
        )

    @staticmethod
    def _merge_enrichment(
        original: list[Course],
        enriched: list[Course],
    ) -> list[Course]:
        enriched_by_url = {course.canonical_url: course for course in enriched}
        merged: list[Course] = []
        for course in original:
            additional = enriched_by_url.get(course.canonical_url)
            if additional and additional.description:
                merged.append(
                    Course.model_validate(
                        {
                            **course.model_dump(),
                            "description": additional.description,
                        }
                    )
                )
            else:
                merged.append(course)
        known_urls = {course.canonical_url for course in merged}
        for course in enriched:
            if course.canonical_url not in known_urls:
                merged.append(course)
                known_urls.add(course.canonical_url)
        return merged
