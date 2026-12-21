"""Render inbox Markdown and identify exactly the file links offered to the operator."""

import re
from pathlib import Path
from urllib.parse import unquote

from markdown_it import MarkdownIt


def local_file_path(url: str) -> Path | None:
    if not re.match(r"^file:///(?!/)", url, re.I) or re.search(r"[?#]|%(?![0-9a-fA-F]{2})", url):
        return None
    try:
        path = unquote(url[7:], errors="strict")
    except UnicodeError:
        return None
    if path.startswith("//") or re.search(r"[\x00-\x1f\x7f]", path):
        return None
    return Path(path)


class _QuestionMarkdown(MarkdownIt):
    def validateLink(self, url: str) -> bool:
        return bool(re.match(r"^https?://", url, re.I)) or local_file_path(url) is not None


_parser = _QuestionMarkdown("commonmark", {"html": False, "breaks": True})


def render_question(item, *, file_urls: set[str] | None = None) -> dict[str, str]:
    result = {}
    fields = [("summary", item["summary"], _parser.parseInline), ("why", item["why"], _parser.parse)]
    if item["kind"] == "operator.alert" and (advice := item.get("details", {}).get("advice")):
        fields.append(("advice", advice, _parser.parse))
    for field, text, parse in fields:
        env = {}
        tokens = parse(text, env)
        for block in tokens:
            tag = "a"
            for token in block.children or ():
                if token.type == "image":
                    token.type = "text"  # Keep the alt text, never load the source.
                elif token.type == "link_open":
                    url = token.attrs["href"]
                    if url.lower().startswith("file:"):
                        if item["kind"] == "user.ask":
                            tag = "button"
                            token.attrs = {"type": "button", "data-action": "reveal-inbox-file", "data-id": item["id"],
                                           "data-url": url, "title": "Reveal in Finder"}
                            if file_urls is not None:
                                file_urls.add(url)
                        else:
                            tag, token.attrs = "span", {}
                    else:
                        tag = "a"
                        token.attrs.update(target="_blank", rel="noopener noreferrer")
                    token.tag = tag
                elif token.type == "link_close":
                    token.tag = tag
        result[field] = _parser.renderer.render(tokens, _parser.options, env)
    return result
