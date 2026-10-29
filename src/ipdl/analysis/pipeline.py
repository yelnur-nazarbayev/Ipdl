"""Построение аналитического портрета: поиск → загрузка → санкции → факты → оценка.

Каждый этап сообщает прогресс (для интерфейса) и деградирует мягко: недоступен SearXNG —
портрет строится по санкционным спискам и данным аналитика; недоступна LLM — источники
и скрининг есть, факты не извлечены; всё это попадает в ``warnings`` портрета.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from enum import StrEnum
from typing import Protocol
from urllib.parse import urljoin, urlsplit

from lxml import etree, html

from ipdl.analysis.aggregate import build_identity, build_timeline, merge_facts
from ipdl.analysis.conclusion import LIMITATIONS, headline_of, write_conclusion
from ipdl.analysis.methodology import Jurisdictions, RiskModel
from ipdl.analysis.model import (
    Company,
    FieldValue,
    Portrait,
    Relation,
    RunStats,
    SanctionsCheck,
    SanctionsListStatus,
    SanctionsMatch,
    Source,
    Subject,
)
from ipdl.analysis.pep import assess_pep
from ipdl.analysis.risk import RiskInputs, assess_risk
from ipdl.config.settings import Settings
from ipdl.fetch.extract import extract_text, relevant_passages
from ipdl.fetch.fetcher import Fetcher, FetchError
from ipdl.llm.client import LLMError
from ipdl.llm.extract import FactExtractor, SourceFacts
from ipdl.logs import get_logger
from ipdl.search.collect import (
    Candidate,
    Collection,
    NameForms,
    QueryPlan,
    QueryTemplate,
    collect,
    full_name_matches,
    mentions,
    name_forms,
    normalize_url,
)
from ipdl.search.searxng import SearxngClient

log = get_logger(__name__)


class Stage(StrEnum):
    SEARCH = "search"
    FETCH = "fetch"
    SANCTIONS = "sanctions"
    EXTRACT = "extract"
    ASSESS = "assess"


# Доля шкалы прогресса (0–100) на этап: дольше всего работает языковая модель
_SPAN: dict[Stage, tuple[int, int]] = {
    Stage.SEARCH: (0, 20),
    Stage.FETCH: (20, 35),
    Stage.SANCTIONS: (35, 40),
    Stage.EXTRACT: (40, 95),
    Stage.ASSESS: (95, 100),
}
_RELATED_SCREEN_LIMIT = 15

type Progress = Callable[[Stage, int], Awaitable[None]]


class SanctionsScreener(Protocol):
    async def screen(
        self, names: Sequence[str], *, birth_date: date | None, entity_types: Sequence[str]
    ) -> list[SanctionsMatch]: ...

    async def lists(self) -> list[SanctionsListStatus]: ...


@dataclass(slots=True)
class Deps:
    settings: Settings
    plan: QueryPlan
    model: RiskModel
    jurisdictions: Jurisdictions
    searxng: SearxngClient | None
    fetcher: Fetcher | None
    extractor: FactExtractor | None
    sanctions: SanctionsScreener


@dataclass(slots=True)
class _Text:
    title: str
    text: str
    photo_url: str | None = None


@dataclass(slots=True)
class _Run:
    subject: Subject
    deps: Deps
    report: Progress
    forms: NameForms
    now: datetime
    warnings: list[str] = field(default_factory=list)
    rejected: set[str] = field(default_factory=set)

    async def step(self, stage: Stage, done: int, total: int) -> None:
        low, high = _SPAN[stage]
        await self.report(stage, low + (high - low) * min(done, total) // max(total, 1))


async def _no_progress(_stage: Stage, _percent: int) -> None:
    return None


async def build_portrait(  # noqa: PLR0915
    subject: Subject, deps: Deps, progress: Progress | None = None, *, base: Portrait | None = None
) -> Portrait:
    started = time.perf_counter()
    run = _Run(
        subject=subject,
        deps=deps,
        report=progress or _no_progress,
        forms=name_forms(subject),
        now=datetime.now(UTC),
    )
    settings = deps.settings

    search_limit = settings.search.max_sources + (len(base.sources) if base else 0)
    collection, search_ok = await _search(run, search_limit)
    candidates = collection.candidates
    if base is not None:
        seen = {normalize_url(s.url) for s in base.sources}
        candidates = [c for c in candidates if normalize_url(c.url) not in seen][
            : settings.search.max_sources
        ]
        if not candidates:
            run.warnings.append("Новых источников не найдено; прежние сведения сохранены.")
    offset = (
        max((int(s.id[1:]) for s in base.sources if s.id[1:].isdigit()), default=0) if base else 0
    )
    new_sources = [_source(offset + i, c, run.now) for i, c in enumerate(candidates)]
    texts = await _fetch(run, new_sources)
    new_sources = [
        source
        for source in new_sources
        if source.id not in run.rejected
        and (source.id in texts or full_name_matches(f"{source.title} {source.snippet}", subject))
    ]
    if candidates and not new_sources:
        run.warnings.append("Источники исключены: полное ФИО не совпало.")
    lists, matches = await _screen_subject(run)
    facts, llm_used = await _extract(run, new_sources, texts)

    await run.step(Stage.ASSESS, 0, 1)
    if base is not None:
        facts.insert(0, _existing_facts(base))
    positions, relations, companies, adverse, legal, events = merge_facts(facts)
    identity = build_identity(subject, run.forms.latin, facts)
    for source in new_sources:
        corrected = _corrected_name(source, run.forms)
        if corrected:
            identity.full_name = corrected
            identity.name_source_url = source.url
            break
    photo = next(
        (
            (body.photo_url, source.url)
            for source in new_sources
            if (body := texts.get(source.id)) and body.photo_url
        ),
        None,
    )
    if photo:
        identity.photo_url, identity.photo_source_url = photo
    if base is not None:
        if not identity.name_source_url:
            identity.full_name = base.identity.full_name
            identity.name_source_url = base.identity.name_source_url
        identity.photo_url = identity.photo_url or base.identity.photo_url
        identity.photo_source_url = identity.photo_source_url or base.identity.photo_source_url
        identity.birth_date = base.identity.birth_date or identity.birth_date
        identity.birth_place = base.identity.birth_place or identity.birth_place
        identity.latin_name = base.identity.latin_name or identity.latin_name
        identity.citizenship = list(
            dict.fromkeys([*base.identity.citizenship, *identity.citizenship])
        )
        for field_name, old_values in base.identity.conflicts.items():
            identity.conflicts[field_name] = list(
                dict.fromkeys([*old_values, *identity.conflicts.get(field_name, [])])
            )
    home = settings.org.home_country
    pep = assess_pep(positions, relations, home_country=home, model=deps.model)
    related = await _screen_related(deps.sanctions, relations, companies)
    sanctions = SanctionsCheck(checked_at=run.now, lists=lists, matches=matches, related=related)
    sources = (
        [*(s.model_copy(deep=True) for s in base.sources), *new_sources] if base else new_sources
    )
    risk = assess_risk(
        RiskInputs(
            pep=pep,
            identity=identity,
            positions=positions,
            relations=relations,
            companies=companies,
            adverse=adverse,
            legal=legal,
            sanctions=sanctions,
            home_country=home,
            search_ok=search_ok or (base.stats.search_ok if base else False),
            lists_loaded=bool(lists),
        ),
        model=deps.model,
        jurisdictions=deps.jurisdictions,
        now=run.now,
    )
    portrait = Portrait(
        subject=subject,
        identity=identity,
        pep=pep,
        risk=risk,
        positions=positions,
        relations=relations,
        companies=companies,
        adverse=adverse,
        legal=legal,
        timeline=build_timeline(positions, events, adverse, legal),
        sanctions=sanctions,
        sources=sources,
        conclusion="",
        limitations=LIMITATIONS,
        warnings=list(dict.fromkeys([*(base.warnings if base else []), *run.warnings])),
        stats=RunStats(
            search_ok=search_ok or (base.stats.search_ok if base else False),
            llm_used=llm_used or (base.stats.llm_used if base else False),
            queries=collection.queries + (base.stats.queries if base else 0),
            results=collection.results + (base.stats.results if base else 0),
            sources=len(sources),
            fetched=sum(1 for s in sources if s.fetched),
            analyzed=sum(1 for s in sources if s.analyzed),
            duration_s=round(time.perf_counter() - started, 1),
            model=settings.llm.model if llm_used else (base.stats.model if base else None),
            search_engines=sorted(
                set(collection.responding) | set(base.stats.search_engines if base else [])
            ),
            failed_engines=sorted(
                set(collection.unresponsive) | set(base.stats.failed_engines if base else [])
            ),
        ),
        generated_at=run.now,
    )
    portrait.conclusion = write_conclusion(
        full_name=identity.full_name, headline=headline_of(portrait), pep=pep, risk=risk
    )
    await run.step(Stage.ASSESS, 1, 1)
    log.info(
        "portrait_built",
        sources=len(sources),
        facts=sum(f.total for f in facts),
        pep=pep.category.value,
        score=risk.score,
        seconds=portrait.stats.duration_s,
    )
    return portrait


def _existing_facts(portrait: Portrait) -> SourceFacts:
    """Сохранённые факты участвуют в дедупликации наравне с новыми."""
    return SourceFacts(
        source_id="existing",
        about_subject="yes",
        birth_date=portrait.identity.birth_date,
        birth_place=portrait.identity.birth_place,
        citizenship=[FieldValue(value=code) for code in portrait.identity.citizenship],
        positions=portrait.positions,
        relations=portrait.relations,
        companies=portrait.companies,
        adverse=portrait.adverse,
        legal=portrait.legal,
        events=portrait.timeline,
    )


def _corrected_name(source: Source, forms: NameForms) -> str | None:
    if len(forms.full.split()) != 2:
        return None
    if source.domain not in {"ru.wikipedia.org", "en.wikipedia.org", "ruwiki.ru"}:
        return None
    title = re.split(r"\s+[—–-]\s+", source.title, maxsplit=1)[0].strip()
    if "," in title:
        surname, given = (part.strip() for part in title.split(",", 1))
        title = f"{given.split()[0]} {surname}" if given else title
    else:
        title = " ".join(title.split()[:2])
    if len(title.split()) != 2 or mentions(title, forms) < 2:
        return None
    if bool(re.search(r"[а-яё]", title.lower())) != bool(re.search(r"[а-яё]", forms.full.lower())):
        return None
    if all(
        word.lower().replace("ё", "е") in source.title.lower().replace("ё", "е")
        for word in forms.full.split()
    ):
        return None
    return title


def _photo_from_html(body: bytes, page_url: str) -> str | None:
    try:
        page = html.fromstring(body)
        images = page.xpath('//meta[@property="og:image" or @name="twitter:image"]/@content')
    except (ValueError, etree.ParserError):
        return None
    for image in images:
        url = urljoin(page_url, image.strip())
        parts = urlsplit(url)
        if parts.scheme == "https" and parts.hostname and not parts.username and not parts.password:
            return str(url)
    return None


# ---------------------------------------------------------------- этапы


async def _search(run: _Run, max_sources: int) -> tuple[Collection, bool]:
    await run.step(Stage.SEARCH, 0, 1)
    empty = Collection(candidates=[], queries=0, results=0, unresponsive={}, failed_queries=0)
    client = run.deps.searxng
    if client is None:
        run.warnings.append("Поиск по открытым источникам отключён.")
        return empty, False
    settings = run.deps.settings.search
    collection = await collect(
        client,
        run.deps.plan,
        run.subject,
        max_concurrency=settings.max_concurrency,
        max_sources=max_sources,
        stagger_s=settings.stagger_s,
        on_progress=lambda done, total: run.step(Stage.SEARCH, done, total),
    )
    if not collection.candidates and len(run.forms.short.split()) > 1:
        surname = run.forms.short.split()[-1]
        fallback = await collect(
            client,
            QueryPlan(queries=[QueryTemplate(topic="identity", q=surname)]),
            run.subject,
            max_concurrency=1,
            max_sources=max_sources,
        )
        collection.candidates = fallback.candidates
        collection.queries += fallback.queries
        collection.results += fallback.results
        collection.failed_queries += fallback.failed_queries
        collection.responding = sorted(set(collection.responding) | set(fallback.responding))
        for engine, count in fallback.unresponsive.items():
            collection.unresponsive[engine] = collection.unresponsive.get(engine, 0) + count
        if fallback.candidates:
            run.warnings.append(
                "Основной поиск не дал источников; использован резервный запрос по фамилии."
            )
    search_ok = collection.failed_queries < collection.queries
    if not search_ok:
        run.warnings.append("Поиск по открытым источникам не выполнен: SearXNG недоступен.")
    elif collection.failed_queries:
        run.warnings.append(
            f"Часть поисковых запросов не выполнена ({collection.failed_queries} из "
            f"{collection.queries})."
        )
    flaky = sorted(e for e, n in collection.unresponsive.items() if n * 2 >= collection.queries)
    if flaky:
        run.warnings.append(f"Поисковики отвечали с ошибками: {', '.join(flaky)}.")
    if not collection.candidates and search_ok:
        run.warnings.append("Поиск завершён, но подходящие источники не найдены.")
    return collection, search_ok


async def _fetch(run: _Run, sources: Sequence[Source]) -> dict[str, _Text]:
    settings = run.deps.settings.fetch
    fetcher = run.deps.fetcher
    texts: dict[str, _Text] = {}
    if fetcher is None or not settings.enabled:
        await run.step(Stage.FETCH, 1, 1)
        return texts
    to_fetch = list(sources[: settings.max_pages])
    semaphore = asyncio.Semaphore(settings.max_concurrency)
    done = 0

    async def fetch_one(source: Source) -> None:
        nonlocal done
        async with semaphore:
            body = await _fetch_text(fetcher, source)
        done += 1
        await run.step(Stage.FETCH, done, len(to_fetch))
        if body is None:
            return
        if not full_name_matches(f"{body.title}\n{body.text}", run.subject):
            run.rejected.add(source.id)
            log.info("source_name_mismatch", source=source.id, url=source.url)
            return
        passages = relevant_passages(body.text, run.forms, settings.max_chars_per_source)
        if passages:
            source.fetched = True
            texts[source.id] = _Text(title=body.title, text=passages, photo_url=body.photo_url)

    await asyncio.gather(*(fetch_one(s) for s in to_fetch))
    await run.step(Stage.FETCH, 1, 1)
    return texts


async def _screen_subject(run: _Run) -> tuple[list[SanctionsListStatus], list[SanctionsMatch]]:
    deps = run.deps
    names = [run.subject.full_name, run.forms.short, run.forms.latin, run.subject.latin_name]
    lists = await deps.sanctions.lists()
    matches = await deps.sanctions.screen(
        [n for n in names if n], birth_date=run.subject.birth_date, entity_types=("person",)
    )
    if not lists:
        run.warnings.append("Санкционные списки не загружены: выполните «ipdl sanctions update».")
    else:
        hours = deps.settings.sanctions.stale_after_hours
        stale = [s.name for s in lists if _stale(s, hours, run.now)]
        if stale:
            run.warnings.append(f"Санкционные списки давно не обновлялись: {', '.join(stale)}.")
    if deps.jurisdictions.fatf_is_stale(run.now.date()):
        run.warnings.append(
            f"Перечни FATF в справочнике — на {deps.jurisdictions.fatf.as_of:%d.%m.%Y}: "
            "сверьте их с итогами последнего пленарного заседания FATF."
        )
    await run.step(Stage.SANCTIONS, 1, 1)
    return lists, matches


async def _extract(
    run: _Run, sources: Sequence[Source], texts: dict[str, _Text]
) -> tuple[list[SourceFacts], bool]:
    extractor = run.deps.extractor
    if extractor is None:
        run.warnings.append("ИИ-анализ источников отключён: факты не извлечены.")
        await run.step(Stage.EXTRACT, 1, 1)
        return [], False
    chosen = _choose_for_llm(sources, texts, run.deps.settings.llm.max_sources, run.subject)
    extra = f"Уточнение аналитика: {run.subject.context}" if run.subject.context else ""
    if run.subject.birth_date:
        extra += f"\nДата рождения по данным аналитика: {run.subject.birth_date.isoformat()}"
    done = 0
    failures = 0

    async def analyze(source: Source, body: _Text) -> SourceFacts | None:
        nonlocal done, failures
        try:
            result: SourceFacts | None = await extractor.extract(
                source_id=source.id,
                text=body.text,
                title=body.title,
                domain=source.domain,
                name=run.subject.full_name,
                latin=run.forms.latin,
                extra=extra.strip(),
            )
        except LLMError as exc:
            failures += 1
            log.warning("llm_source_failed", source=source.id, error=str(exc)[:300])
            result = None
        done += 1
        await run.step(Stage.EXTRACT, done, len(chosen))
        return result

    results = await asyncio.gather(*(analyze(s, body) for s, body in chosen))
    facts: list[SourceFacts] = []
    for (source, _), result in zip(chosen, results, strict=True):
        if result is None:
            continue
        source.analyzed = True
        source.facts = 0 if result.about_subject == "no" else result.total
        facts.append(result)
    llm_used = bool(facts)
    if chosen and not llm_used:
        run.warnings.append("Языковая модель недоступна: факты из источников не извлечены.")
    elif failures:
        run.warnings.append(
            f"Языковая модель не обработала {failures} из {len(chosen)} источников."
        )
    await run.step(Stage.EXTRACT, 1, 1)
    return facts, llm_used


# ---------------------------------------------------------------- вспомогательное


def _source(index: int, candidate: Candidate, now: datetime) -> Source:
    return Source(
        id=f"S{index + 1}",
        url=candidate.url,
        title=candidate.title or candidate.domain,
        domain=candidate.domain,
        kind=candidate.kind,
        snippet=candidate.snippet[:600],
        published=candidate.published,
        retrieved_at=now,
        engines=sorted(candidate.engines),
        topics=sorted(candidate.topics),
        relevance=candidate.relevance,
    )


async def _fetch_text(fetcher: Fetcher, source: Source) -> _Text | None:
    try:
        document = await fetcher.fetch(source.url)
        photo_url = (
            _photo_from_html(document.body, document.final_url)
            if document.content_type.startswith("text/html")
            else None
        )
        extracted = await asyncio.to_thread(extract_text, document)
    except (FetchError, OSError, ValueError) as exc:
        log.info("fetch_skipped", url=source.url, reason=str(exc)[:200])
        return None
    except Exception as exc:  # noqa: BLE001 — ошибка разбора одной страницы не валит портрет
        log.warning("fetch_failed", url=source.url, error=f"{type(exc).__name__}: {exc}"[:300])
        return None
    if extracted is None:
        return None
    if extracted.published and source.published is None:
        source.published = extracted.published
    return _Text(title=extracted.title or source.title, text=extracted.text, photo_url=photo_url)


_RISK_TOPICS = frozenset({"sanctions", "legal", "adverse"})
_MAX_PER_DOMAIN = 2


def _choose_for_llm(
    sources: Sequence[Source], texts: dict[str, _Text], limit: int, subject: Subject
) -> list[tuple[Source, _Text]]:
    """Источники для модели: по релевантности, но с разнообразием.

    Биографические страницы (энциклопедии, профили) ранжируются выше всего — без квоты модель
    увидела бы только их и пропустила расследования и санкции. Поэтому источники с «рисковыми»
    темами чередуются с остальными, а с одного домена берётся не больше двух страниц.
    Без загруженного текста используется сниппет поисковой выдачи.
    """
    candidates: list[tuple[Source, _Text]] = []
    for source in sources:
        body = texts.get(source.id)
        if (
            body is None
            and len(source.snippet) >= 120
            and full_name_matches(f"{source.title} {source.snippet}", subject)
        ):
            body = _Text(title=source.title, text=f"{source.title}\n{source.snippet}")
        if body is not None:
            candidates.append((source, body))
    risky = [c for c in candidates if _RISK_TOPICS & set(c[0].topics)]
    other = [c for c in candidates if not _RISK_TOPICS & set(c[0].topics)]
    chosen: list[tuple[Source, _Text]] = []
    per_domain: dict[str, int] = {}
    queues = [other, risky]
    turn = 0
    while len(chosen) < limit and (risky or other):
        queue = queues[turn % 2] or queues[(turn + 1) % 2]
        turn += 1
        source, body = queue.pop(0)
        if per_domain.get(source.domain, 0) >= _MAX_PER_DOMAIN:
            continue
        per_domain[source.domain] = per_domain.get(source.domain, 0) + 1
        chosen.append((source, body))
    return chosen


async def _screen_related(
    screener: SanctionsScreener, relations: Sequence[Relation], companies: Sequence[Company]
) -> list[SanctionsMatch]:
    matches: list[SanctionsMatch] = []
    targets = [(r.name, "person") for r in relations[:_RELATED_SCREEN_LIMIT]]
    targets += [(c.name, "entity") for c in companies[:_RELATED_SCREEN_LIMIT]]
    for name, entity_type in targets:
        found = await screener.screen([name], birth_date=None, entity_types=(entity_type,))
        matches.extend(m.model_copy(update={"query": name}) for m in found)
    return matches[:30]


def _stale(status: SanctionsListStatus, hours: int, now: datetime) -> bool:
    return status.fetched_at is None or (now - status.fetched_at).total_seconds() > hours * 3600
