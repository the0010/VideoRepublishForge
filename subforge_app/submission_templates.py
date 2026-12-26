"""Title/description/tag templates for video submissions, without any widget.

Shared by ``gui.components.video_submission_templates`` (Qt) and the WinUI host's
submission domain. Variables: ``${name}``, ``${handle}``, ``${title}``, ``${TRtitle}``,
``${url}`` and ``${desc}``.
"""

from __future__ import annotations

import string
from collections.abc import Iterable, Mapping
from typing import NamedTuple

from subforge_app.tag_groups import TagGroup, format_tag_text, parse_tag_text

TEMPLATE_VARIABLES = ("name", "handle", "title", "TRtitle", "url", "desc")


class TemplateRenderResult(NamedTuple):
    title: str
    title_error: str
    description: str
    description_error: str
    title_preview: str
    description_preview: str


def unknown_placeholders(template: str, values: Mapping[str, str]) -> list[str]:
    """Report parsed variable names with no exact substitution key."""
    unknown: list[str] = []
    for match in string.Template.pattern.finditer(template):
        name = match.group("named") or match.group("braced")
        if name and name not in values and name not in unknown:
            unknown.append(name)
    return unknown


def render_template(template: str, values: Mapping[str, str]) -> tuple[str, str]:
    try:
        rendered = string.Template(template).safe_substitute(**values)
    except ValueError:
        return template, "模板语法有误"
    unknown = unknown_placeholders(template, values)
    if unknown:
        return rendered, "未知变量: " + ", ".join(f"${{{name}}}" for name in unknown)
    return rendered, ""


def normalize_render_values(values: Mapping[str, object] | None) -> dict[str, str]:
    incoming = values if isinstance(values, Mapping) else {}

    def first_value(*keys: str) -> str:
        for key in keys:
            value = incoming.get(key)
            if value is not None and str(value) != "":
                return str(value)
        return ""

    name = first_value("name", "uploader").strip()
    return {
        "name": name,
        # Metadata handles (when present) take priority; the uploader name remains
        # the legacy fallback for records without a handle.
        "handle": first_value("handle").strip() or name,
        "title": first_value("title"),
        "TRtitle": first_value("TRtitle", "translated_title"),
        "url": first_value("url"),
        "desc": first_value("desc", "description"),
    }


def render_result(title_template: str, description_template: str,
                  values: Mapping[str, str]) -> TemplateRenderResult:
    """Render both templates; an empty title falls back to the translated, then source title."""
    title_preview, title_error = render_template(title_template, values)
    description_preview, description_error = render_template(description_template, values)
    title = title_preview.strip()
    if not title:
        title = values.get("TRtitle", "").strip() or values.get("title", "").strip()
    description = description_preview if description_preview.strip() else values.get("desc", "")
    return TemplateRenderResult(title, title_error, description, description_error,
                                title_preview, description_preview)


def render_tag_groups(groups: Iterable[TagGroup], values: Mapping[str, str]) -> tuple[TagGroup, ...]:
    rendered: list[TagGroup] = []
    for group in groups:
        text = format_tag_text(render_template(tag, values)[0] for tag in group.tags)
        rendered.append(TagGroup(name=group.name, tags=parse_tag_text(text), is_default=group.is_default))
    return tuple(rendered)
