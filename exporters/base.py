import os
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path

from schemas.models import Course
from utils.logger import get_logger

logger = get_logger(__name__)


@contextmanager
def atomic_output_path(
    destination: str,
    should_publish: Callable[[], bool] | None = None,
) -> Iterator[Path]:
    output = Path(destination)
    part = output.with_name(f"{output.name}.part")
    try:
        yield part
        if should_publish is not None and not should_publish():
            part.unlink(missing_ok=True)
            return
        with part.open("rb+") as temporary:
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(part, output)
    except BaseException:
        try:
            part.unlink(missing_ok=True)
        except OSError as cleanup_error:
            logger.error("Could not remove temporary output %s: %s", part, cleanup_error)
        raise


def deduplicate_courses(courses: Iterable[Course]) -> list[Course]:
    return list(iter_unique_courses(courses))


def iter_unique_courses(courses: Iterable[Course]) -> Iterator[Course]:
    seen_urls: set[str] = set()
    for course in courses:
        if course.canonical_url in seen_urls:
            continue
        seen_urls.add(course.canonical_url)
        yield course


class BaseExporter(ABC):
    def __init__(self) -> None:
        self.record_count = 0
        self.needs_review_count = 0
        self.url_error_count = 0
        self.enumeration_complete = True
        self.allow_incomplete = False
        self.status_source: object | None = None

    def iter_unique_courses(self, courses: Iterable[Course]) -> Iterator[Course]:
        self.record_count = 0
        self.needs_review_count = 0
        for course in iter_unique_courses(courses):
            self.record_count += 1
            if course.needs_review:
                self.needs_review_count += 1
            yield course

    def enumeration_is_complete(self) -> bool:
        if self.status_source is None:
            return self.enumeration_complete
        return bool(
            getattr(self.status_source, "enumeration_complete", self.enumeration_complete)
        )

    @abstractmethod
    def export(self, courses: Iterable[Course], destination: str) -> None:
        pass
