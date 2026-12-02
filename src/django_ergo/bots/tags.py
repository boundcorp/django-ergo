"""Thread tag vocabulary and the one writer.

``tags.yaml`` beside ``providers.yaml`` is the deployment vocabulary.
``bot.yaml`` ``tags:`` extends it. ``ConversationSession.tags`` is the
filter index; ``ThreadTag`` rows are the history. Only ``set_tags`` writes
either.

Canonical storage is always ``family:value``. A family with ``display: bare``
still stores the prefix; chips and filters may show or accept the bare value.
That split is config, so a later answer about bare kind tags does not need a
migration.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from dataclasses import replace
from itertools import count
from pathlib import Path
from typing import TYPE_CHECKING

from django.db import transaction
from django.db.models.expressions import RawSQL
from django.utils import timezone

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from django_ergo.conversation.models import ConversationSession

TAGS_FILE = "tags.yaml"
SOURCES = ("user", "agent", "derived", "decider")
RANK = {"user": 3, "agent": 2, "derived": 1, "decider": 0}
DISPLAYS = ("prefixed", "bare")
FAMILY_KEYS = {
    "exclusive",
    "display",
    "decider",
    "set_by",
    "values",
    "values_from",
    "open",
}
FILE_KEYS = {"families", "projects"}
BOT_KEYS = {"include", "exclude", "families", "extend"}
PROJECT_KEYS = {"slug", "name", "aliases", "repos", "tier"}
SLUG = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
TAG_MAX = 80
_PREFIX = re.compile(r"^[a-z0-9][a-z0-9._-]*$")


class TagError(ValueError):
    """A tag, a vocabulary file, or a write the rules refuse."""


@dataclass(frozen=True)
class Project:
    slug: str
    name: str = ""
    aliases: tuple[str, ...] = ()
    repos: tuple[str, ...] = ()
    tier: str = ""


@dataclass(frozen=True)
class Family:
    name: str
    exclusive: bool = False
    display: str = "prefixed"
    decider: str = ""  # named later; not required to exist yet
    set_by: tuple[str, ...] = ()  # empty: every source
    open: bool = False
    values: tuple[tuple[str, str], ...] = ()
    values_from: str = ""


@dataclass(frozen=True)
class TagOverlay:
    """A bot.yaml ``tags:`` block. Empty include means every shared family."""

    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    families: tuple[Family, ...] = ()
    extend: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = ()

    def extension(self, name: str) -> tuple[tuple[str, str], ...] | None:
        for family, values in self.extend:
            if family == name:
                return values
        return None


@dataclass(frozen=True)
class TagVocabulary:
    families: tuple[Family, ...] = ()
    projects: tuple[Project, ...] = ()
    source: str = ""

    def family(self, name: str) -> Family | None:
        return next((item for item in self.families if item.name == name), None)

    def project(self, slug_or_alias: str) -> Project | None:
        key = slug_or_alias.strip().lower()
        for item in self.projects:
            if item.slug == key or key in item.aliases:
                return item
        return None


def default_vocabulary() -> TagVocabulary:
    """``DJANGO_ERGO["DEFAULT_TAGS"]``, already validated."""
    from django_ergo.settings import api_settings

    vocab = _parse_file(api_settings.DEFAULT_TAGS or {}, where="DEFAULT_TAGS")
    return replace(vocab, source="DEFAULT_TAGS")


def parse_tags_yaml(text: str) -> TagVocabulary:
    """A tags.yaml document. Does not merge library defaults."""
    try:
        import yaml
    except ImportError as exc:  # pragma: no cover - optional dependency
        msg = "tags.yaml needs PyYAML: pip install 'django-ergo[bots]'"
        raise TagError(msg) from exc
    data = yaml.safe_load(text) or {}
    if not isinstance(data, dict):
        msg = "tags.yaml must be a mapping"
        raise TagError(msg)
    return _parse_file(data, where="tags.yaml")


def load_tags(paths: list[Path]) -> TagVocabulary:
    """Defaults, then the first ``tags.yaml`` at the top of ``paths``.

    A missing file is just the defaults. A file that does not parse raises;
    the host decides whether that skips tags or fails the load.
    """
    found, raw = _first_file(paths)
    base = default_vocabulary()
    if not found:
        return base
    parsed = parse_tags_yaml(raw.decode())
    return merge_vocabulary(base, replace(parsed, source=found))


def parse_bot_tags(value) -> TagOverlay:
    """A bot.yaml ``tags:`` block. Absent means no overlay."""
    if value is None:
        return TagOverlay()
    if not isinstance(value, dict):
        msg = "tags must be a mapping"
        raise TagError(msg)
    unknown = set(value) - BOT_KEYS
    if unknown:
        msg = f"Unknown tags keys: {', '.join(sorted(map(str, unknown)))}"
        raise TagError(msg)
    include = _name_list(value.get("include"), "tags.include")
    exclude = _name_list(value.get("exclude"), "tags.exclude")
    families = _families(value.get("families") or {}, where="tags.families")
    extend = _extend(value.get("extend") or {})
    return TagOverlay(include, exclude, families, extend)


def merge_vocabulary(base: TagVocabulary, incoming: TagVocabulary) -> TagVocabulary:
    """``incoming`` families replace the same name; its projects replace the list."""
    by_name = {item.name: item for item in base.families}
    for item in incoming.families:
        by_name[item.name] = item
    ordered: list[Family] = []
    seen: set[str] = set()
    for item in (*base.families, *incoming.families):
        if item.name in seen:
            continue
        seen.add(item.name)
        ordered.append(by_name[item.name])
    projects = incoming.projects if incoming.projects else base.projects
    return TagVocabulary(tuple(ordered), projects, incoming.source or base.source)


def apply_overlay(base: TagVocabulary, overlay: TagOverlay) -> TagVocabulary:
    """The vocabulary one bot sees. Stored tags on excluded families stay."""
    kept = _selected(base, overlay)
    extended = [_with_extension(item, overlay) for item in kept]
    have = {item.name for item in extended}
    for item in overlay.families:
        if item.name in have:
            msg = f"tags.families.{item.name} already exists; use extend"
            raise TagError(msg)
        extended.append(item)
    unused = {name for name, _ in overlay.extend} - {item.name for item in kept}
    if unused:
        msg = f"tags.extend names unknown families: {', '.join(sorted(unused))}"
        raise TagError(msg)
    return TagVocabulary(tuple(extended), base.projects, base.source)


def _selected(base: TagVocabulary, overlay: TagOverlay) -> list[Family]:
    names = {item.name for item in base.families}
    extra = {item.name for item in overlay.families}
    if overlay.include:
        missing = set(overlay.include) - names - extra
        if missing:
            msg = f"tags.include names unknown families: {', '.join(sorted(missing))}"
            raise TagError(msg)
        kept = [item for item in base.families if item.name in overlay.include]
    else:
        kept = list(base.families)
    if not overlay.exclude:
        return kept
    missing = set(overlay.exclude) - {item.name for item in kept}
    if missing:
        msg = f"tags.exclude names families this bot does not have: {', '.join(sorted(missing))}"
        raise TagError(msg)
    return [item for item in kept if item.name not in overlay.exclude]


def _with_extension(item: Family, overlay: TagOverlay) -> Family:
    addition = overlay.extension(item.name)
    if addition is None:
        return item
    if item.values_from:
        msg = f"tags.extend cannot add values to {item.name} (it uses values_from)"
        raise TagError(msg)
    clash = {slug for slug, _ in addition} & {slug for slug, _ in item.values}
    if clash:
        msg = f"tags.extend.{item.name} repeats {', '.join(sorted(clash))}"
        raise TagError(msg)
    return replace(item, values=item.values + addition)


def vocabulary_for(bot) -> TagVocabulary:
    """Deployment vocabulary on the bot's registry, plus its ``tags:`` overlay."""
    registry = getattr(bot, "registry", None)
    base = getattr(registry, "vocabulary", None) if registry is not None else None
    if not isinstance(base, TagVocabulary):
        base = default_vocabulary()
    overlay = getattr(getattr(bot, "definition", None), "tags", None)
    if not isinstance(overlay, TagOverlay):
        return base
    return apply_overlay(base, overlay)


def family_values(vocabulary: TagVocabulary, family: Family) -> dict[str, str]:
    if family.values_from == "projects":
        return {item.slug: item.name or item.slug for item in vocabulary.projects}
    return dict(family.values)


def canonical(spec: str, vocabulary: TagVocabulary) -> str:
    """``fix`` or ``kind:fix`` or ``project:meditate`` as ``family:value``."""
    text = str(spec or "").strip().lower()
    if not text or text.startswith("-") or text.endswith(":*") or "," in text:
        msg = f"Not a tag: {spec!r}"
        raise TagError(msg)
    if ":" in text:
        return _prefixed(text, vocabulary)
    return _bare(text, vocabulary)


def _prefixed(text: str, vocabulary: TagVocabulary) -> str:
    family_name, value = text.split(":", 1)
    family = vocabulary.family(family_name)
    if family is None:
        msg = f"Unknown tag family {family_name!r}"
        raise TagError(msg)
    value = _aliased(vocabulary, family, value)
    _check_slug(family_name, "family")
    _check_slug(value, "value")
    return _fit(family.name, value)


def _bare(text: str, vocabulary: TagVocabulary) -> str:
    matches: list[tuple[Family, str]] = []
    open_bare: list[Family] = []
    for family in vocabulary.families:
        if family.display != "bare":
            continue
        value = _aliased(vocabulary, family, text)
        if value in family_values(vocabulary, family):
            matches.append((family, value))
        elif family.open:
            open_bare.append(family)
    if len(matches) == 1:
        family, value = matches[0]
        return _fit(family.name, value)
    if len(matches) > 1:
        names = ", ".join(item.name for item, _ in matches)
        msg = f"{text!r} is in more than one bare family ({names})"
        raise TagError(msg)
    if len(open_bare) == 1 and SLUG.match(text):
        return _fit(open_bare[0].name, text)
    msg = f"Unknown tag {text!r}"
    raise TagError(msg)


def display_form(tag: str, vocabulary: TagVocabulary) -> str:
    """Bare value when the family asks for it, otherwise the stored form."""
    family_name, sep, value = tag.partition(":")
    if not sep:
        return tag
    family = vocabulary.family(family_name)
    if family is not None and family.display == "bare":
        return value
    return tag


def set_tags(  # noqa: PLR0913 - one writer; the arguments are the write
    session: ConversationSession,
    *,
    add: list[str] | tuple[str, ...] = (),
    remove: list[str] | tuple[str, ...] = (),
    source: str,
    actor: str = "",
    reason: str = "",
    vocabulary: TagVocabulary,
    call=None,
    confidence: float | None = None,
) -> list[str]:
    """Add and remove live tags. Returns the canonical tags now on the session.

    Precedence is user > agent > derived > decider. A lower source cannot
    remove or replace a higher one. An exclusive family keeps one live value.
    Adding a tag a lower source already set upgrades that row (the accept
    path). ``updated_at`` is left alone.
    """
    if source not in SOURCES:
        msg = f"Unknown tag source {source!r}"
        raise TagError(msg)
    if source != "decider":
        confidence = None
    from django_ergo.bots.todos import notify_session
    from django_ergo.conversation.models import ConversationSession
    from django_ergo.conversation.models import ThreadTag

    with transaction.atomic():
        locked = ConversationSession.objects.select_for_update().get(pk=session.pk)
        for spec in remove:
            _remove(locked, spec, source, actor, vocabulary, ThreadTag)
        for spec in add:
            _add(
                locked,
                spec,
                source,
                actor,
                reason,
                vocabulary,
                call,
                confidence,
                ThreadTag,
            )
        live = ThreadTag.objects.filter(session=locked, removed_at__isnull=True)
        tags = sorted(
            _stored(family, value)
            for family, value in live.values_list("family", "value")
        )
        ConversationSession.objects.filter(pk=locked.pk).update(tags=tags)
    session.tags = tags
    notify_session(session)
    return tags


def filter_sessions(
    qs: QuerySet,
    tags: list[str] | None = None,
    *,
    not_tags: list[str] | None = None,
    vocabulary: TagVocabulary | None = None,
) -> QuerySet:
    """Filter sessions by tag specs.

    Each item of ``tags`` is ANDed. A comma inside one item is OR.
    ``project:*`` means any tag in that family; ``-project:*`` means none.
    ``not_tags`` excludes exact tags (or ``family:*``).
    """
    for spec in tags or []:
        qs = _apply_spec(qs, spec, vocabulary, negate=False)
    for spec in not_tags or []:
        qs = _apply_spec(qs, spec, vocabulary, negate=True)
    return qs


def _first_file(paths) -> tuple[str, bytes]:
    for path in paths:
        file = Path(path) / TAGS_FILE
        if file.is_file():
            return str(file), file.read_bytes()
    return "", b""


def _parse_file(data: dict, *, where: str) -> TagVocabulary:
    if not isinstance(data, dict):
        msg = f"{where} must be a mapping"
        raise TagError(msg)
    unknown = set(data) - FILE_KEYS
    if unknown:
        msg = f"Unknown {where} keys: {', '.join(sorted(map(str, unknown)))}"
        raise TagError(msg)
    families = _families(data.get("families") or {}, where=f"{where}.families")
    projects = _projects(data.get("projects") or [])
    return TagVocabulary(families, projects)


def _families(raw, *, where: str) -> tuple[Family, ...]:
    if not isinstance(raw, dict):
        msg = f"{where} must be a mapping"
        raise TagError(msg)
    return tuple(
        _family(str(name), body, where=f"{where}.{name}") for name, body in raw.items()
    )


def _family(name: str, body, *, where: str) -> Family:
    _check_slug(name, where)
    if not isinstance(body, dict):
        msg = f"{where} must be a mapping"
        raise TagError(msg)
    unknown = set(body) - FAMILY_KEYS
    if unknown:
        msg = f"Unknown {where} keys: {', '.join(sorted(map(str, unknown)))}"
        raise TagError(msg)
    values = body.get("values")
    values_from = str(body.get("values_from") or "")
    if values is not None and values_from:
        msg = f"{where} cannot set both values and values_from"
        raise TagError(msg)
    if values is None and not values_from:
        msg = f"{where} needs values or values_from"
        raise TagError(msg)
    if values_from and values_from != "projects":
        msg = f"{where}.values_from must be 'projects'"
        raise TagError(msg)
    display = str(body.get("display") or "prefixed")
    if display not in DISPLAYS:
        msg = f"{where}.display must be prefixed or bare"
        raise TagError(msg)
    decider = str(body.get("decider") or "")
    if decider and not SLUG.match(decider):
        msg = f"{where}.decider must be a slug"
        raise TagError(msg)
    return Family(
        name=name,
        exclusive=_flag(body.get("exclusive"), f"{where}.exclusive"),
        display=display,
        decider=decider,
        set_by=_sources(body.get("set_by"), f"{where}.set_by"),
        open=_flag(body.get("open"), f"{where}.open"),
        values=_values(values, f"{where}.values") if values is not None else (),
        values_from=values_from,
    )


def _values(raw, where: str) -> tuple[tuple[str, str], ...]:
    if isinstance(raw, list):
        pairs = [(str(item), "") for item in raw]
    elif isinstance(raw, dict):
        pairs = [(str(key), str(text or "")) for key, text in raw.items()]
    else:
        msg = f"{where} must be a list or a mapping"
        raise TagError(msg)
    seen: set[str] = set()
    out: list[tuple[str, str]] = []
    for raw_slug, text in pairs:
        slug = raw_slug.strip().lower()
        _check_slug(slug, where)
        if slug in seen:
            msg = f"{where} repeats {slug!r}"
            raise TagError(msg)
        seen.add(slug)
        out.append((slug, text))
    return tuple(out)


def _projects(raw) -> tuple[Project, ...]:
    if not isinstance(raw, list):
        msg = "projects must be a list"
        raise TagError(msg)
    claimed: dict[str, str] = {}
    out: list[Project] = []
    for index, item in enumerate(raw):
        where = f"projects[{index}]"
        if not isinstance(item, dict):
            msg = f"{where} must be a mapping"
            raise TagError(msg)
        unknown = set(item) - PROJECT_KEYS
        if unknown:
            msg = f"Unknown {where} keys: {', '.join(sorted(map(str, unknown)))}"
            raise TagError(msg)
        slug = str(item.get("slug") or "").strip().lower()
        _check_slug(slug, f"{where}.slug")
        aliases = tuple(
            _claim(str(alias).strip().lower(), f"alias of {slug}", claimed)
            for alias in _str_list(item.get("aliases"), f"{where}.aliases")
        )
        _claim(slug, slug, claimed)
        repos = _str_list(item.get("repos"), f"{where}.repos")
        out.append(
            Project(
                slug=slug,
                name=str(item.get("name") or ""),
                aliases=aliases,
                repos=tuple(repos),
                tier=str(item.get("tier") or ""),
            )
        )
    return tuple(out)


def _claim(key: str, owner: str, claimed: dict[str, str]) -> str:
    _check_slug(key, owner)
    if key in claimed:
        msg = f"{key!r} is already used by {claimed[key]}"
        raise TagError(msg)
    claimed[key] = owner
    return key


def _extend(raw) -> tuple[tuple[str, tuple[tuple[str, str], ...]], ...]:
    if not isinstance(raw, dict):
        msg = "tags.extend must be a mapping"
        raise TagError(msg)
    out = []
    for name, body in raw.items():
        where = f"tags.extend.{name}"
        _check_slug(str(name), where)
        if not isinstance(body, dict) or set(body) - {"values"}:
            msg = f"{where} only accepts values"
            raise TagError(msg)
        out.append((str(name), _values(body.get("values"), f"{where}.values")))
    return tuple(out)


def _name_list(raw, where: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    names = _str_list(raw, where)
    seen: set[str] = set()
    for name in names:
        _check_slug(name, where)
        if name in seen:
            msg = f"{where} repeats {name!r}"
            raise TagError(msg)
        seen.add(name)
    return tuple(names)


def _str_list(raw, where: str) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list) or any(isinstance(item, list | dict) for item in raw):
        msg = f"{where} must be a list of strings"
        raise TagError(msg)
    return [str(item).strip() for item in raw if str(item).strip()]


def _sources(raw, where: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    names = _name_list(raw, where)
    bad = [name for name in names if name not in SOURCES]
    if bad:
        msg = f"{where} has unknown sources: {', '.join(bad)}"
        raise TagError(msg)
    return names


def _flag(value, where: str) -> bool:
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    msg = f"{where} must be true or false"
    raise TagError(msg)


def _check_slug(value: str, where: str) -> None:
    if not SLUG.match(value):
        msg = f"{where} must be a lowercase slug, not {value!r}"
        raise TagError(msg)


def _fit(family: str, value: str) -> str:
    stored = _stored(family, value)
    if len(stored) > TAG_MAX:
        msg = f"Tag {stored!r} is longer than {TAG_MAX} characters"
        raise TagError(msg)
    return stored


def _stored(family: str, value: str) -> str:
    return f"{family}:{value}" if family else value


def _aliased(vocabulary: TagVocabulary, family: Family, value: str) -> str:
    if family.values_from != "projects":
        return value
    project = vocabulary.project(value)
    return project.slug if project is not None else value


def _split(tag: str) -> tuple[str, str]:
    family, sep, value = tag.partition(":")
    if not sep:
        return "", family
    return family, value


def _allowed(
    vocabulary: TagVocabulary, family: Family, value: str, source: str
) -> None:
    if family.set_by and source not in family.set_by:
        msg = f"{family.name} cannot be set by {source}"
        raise TagError(msg)
    known = family_values(vocabulary, family)
    if value in known:
        return
    if source == "user" and family.open:
        return
    msg = f"Unknown {family.name} value {value!r}"
    raise TagError(msg)


def _live(model, session):
    return {
        (row.family, row.value): row
        for row in model.objects.filter(session=session, removed_at__isnull=True)
    }


def _remove(session, spec, source, actor, vocabulary, model) -> None:  # noqa: PLR0913
    tag = canonical(spec, vocabulary)
    family, value = _split(tag)
    row = _live(model, session).get((family, value))
    if row is None:
        return
    if RANK[row.source] > RANK[source]:
        msg = f"{tag} was set by {row.source}; {source} cannot remove it"
        raise TagError(msg)
    row.removed_at = timezone.now()
    row.removed_by = actor[:120]
    row.save(update_fields=["removed_at", "removed_by"])


def _add(  # noqa: PLR0913 - the write's fields, not a general API
    session,
    spec,
    source,
    actor,
    reason,
    vocabulary,
    call,
    confidence,
    model,
) -> None:
    tag = canonical(spec, vocabulary)
    family_name, value = _split(tag)
    family = vocabulary.family(family_name)
    if family is None:
        msg = f"Unknown tag family {family_name!r}"
        raise TagError(msg)
    _allowed(vocabulary, family, value, source)
    live = _live(model, session)
    existing = live.get((family_name, value))
    if existing is not None:
        _upgrade(existing, source, actor, reason, call, confidence)
        return
    if family.exclusive:
        _replace_exclusive(live, family_name, source, actor)
    model.objects.create(
        session=session,
        family=family_name,
        value=value,
        source=source,
        confidence=confidence,
        actor=actor[:120],
        reason=reason[:300],
        call=call,
    )


def _upgrade(existing, source, actor, reason, call, confidence) -> None:  # noqa: PLR0913
    if RANK[source] <= RANK[existing.source]:
        return
    existing.source = source
    existing.actor = actor[:120]
    existing.reason = reason[:300]
    existing.call = call
    existing.confidence = confidence
    existing.save(update_fields=["source", "actor", "reason", "call", "confidence"])


def _replace_exclusive(live, family_name, source, actor) -> None:
    for (other_family, _), row in live.items():
        if other_family != family_name:
            continue
        if RANK[row.source] > RANK[source]:
            msg = (
                f"{_stored(row.family, row.value)} was set by {row.source}; "
                f"{source} cannot replace it"
            )
            raise TagError(msg)
        row.removed_at = timezone.now()
        row.removed_by = actor[:120]
        row.save(update_fields=["removed_at", "removed_by"])


def _apply_spec(qs, spec: str, vocabulary: TagVocabulary | None, *, negate: bool):
    text = str(spec or "").strip().lower()
    if text.startswith("-"):
        return _negative(qs, text, spec, negate=negate)
    if text.endswith(":*"):
        return _prefix(qs, text[:-2], present=not negate)
    canonicals = _canonicals(text, spec, vocabulary)
    if negate:
        return qs.exclude(tags__overlap=canonicals)
    return qs.filter(tags__overlap=canonicals)


def _negative(qs, text: str, spec: str, *, negate: bool):
    if negate:
        msg = f"not_tags cannot be negative: {spec!r}"
        raise TagError(msg)
    family = text[1:]
    if not family.endswith(":*"):
        msg = f"Only -family:* is a negative tag filter, not {spec!r}"
        raise TagError(msg)
    return _prefix(qs, family[:-2], present=False)


def _canonicals(text: str, spec: str, vocabulary: TagVocabulary | None) -> list[str]:
    parts = [part.strip() for part in text.split(",") if part.strip()]
    if not parts:
        msg = f"Empty tag filter {spec!r}"
        raise TagError(msg)
    if vocabulary is None:
        return [_require_canonical(part) for part in parts]
    return [canonical(part, vocabulary) for part in parts]


def _require_canonical(spec: str) -> str:
    text = spec.strip().lower()
    family, sep, value = text.partition(":")
    if not sep or not _PREFIX.match(family) or not _PREFIX.match(value):
        msg = f"Tag filter {spec!r} needs a vocabulary or a family:value tag"
        raise TagError(msg)
    return _fit(family, value)


_prefix_ids = count(1)


def _prefix(qs, family: str, *, present: bool):
    _check_slug(family, "tag family")
    alias = f"tag_prefix_{next(_prefix_ids)}"
    qs = qs.annotate(
        **{
            alias: RawSQL(
                "EXISTS (SELECT 1 FROM unnest(tags) AS t WHERE t LIKE %s)",
                [f"{family}:%"],
            )
        }
    )
    return qs.filter(**{alias: present})
