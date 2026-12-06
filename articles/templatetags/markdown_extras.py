from collections import Counter
from html import escape, unescape

import markdown
from django import template
from django.utils.safestring import mark_safe
from markdown.extensions.toc import TocExtension, slugify_unicode


register = template.Library()

def toc_sections(tokens):
    for token in tokens:
        title = " ".join(unescape(token["name"]).split())
        if title:
            yield {"id": token["id"], "title": title}
        yield from toc_sections(token["children"])


@register.simple_tag
def article_markdown(text, *, trusted_html=True):
    renderer = markdown.Markdown(
        extensions=[
            "markdown.extensions.extra",
            "markdown.extensions.nl2br",
            "markdown.extensions.sane_lists",
            TocExtension(toc_depth="2-3", slugify=slugify_unicode, marker=""),
        ],
        output_format="html5",
    )
    html = renderer.convert(text if trusted_html else escape(text, quote=False))
    sections = list(toc_sections(renderer.toc_tokens))
    title_counts = Counter(section["title"].casefold() for section in sections)
    sections = [section for section in sections if title_counts[section["title"].casefold()] == 1]
    return {"html": mark_safe(html), "sections": sections if len(sections) >= 3 else []}
