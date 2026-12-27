#!/usr/bin/env python3
"""Build the proactive-agent GitHub Pages site from chapter Markdown."""

from __future__ import annotations

import argparse
import html
import os
import re
import shutil
import stat
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

import markdown


REPO_URL = "https://github.com/vbaulin/nora"

SITE_MARKER_NAME = ".nora-tutorial-site"
SITE_MARKER_TEXT = "nora tutorial site v1\n"

PROTECTED_OUTPUT_NAMES = {
    ".git",
    "assets",
    "config",
    "deploy",
    "docs",
    "examples",
    "images",
    "patches",
    "pico",
    "README.md",
    "scripts",
    "skills",
    "tasks",
    "tests",
}

ALLOWED_TAGS = {
    "a", "abbr", "b", "blockquote", "br", "caption", "code", "dd", "del",
    "div", "dl", "dt", "em", "figcaption", "figure", "h1", "h2", "h3", "h4",
    "h5", "h6", "hr", "i", "img", "ins", "li", "mark", "ol", "p", "picture",
    "pre", "q", "s", "small", "source", "span", "strong", "sub", "sup",
    "table", "tbody", "td", "tfoot", "th", "thead", "tr", "u", "ul",
}
VOID_TAGS = {"br", "hr", "img", "source"}
DROP_CONTENT_TAGS = {
    "applet", "iframe", "math", "noscript", "object", "script", "style",
    "svg", "template",
}
ALLOWED_ATTRIBUTES = {
    "a": {"href", "title"},
    "abbr": {"title"},
    "code": {"class"},
    "img": {"alt", "height", "sizes", "src", "srcset", "title", "width"},
    "ol": {"start"},
    "q": {"cite"},
    "source": {"media", "sizes", "srcset", "type"},
    "td": {"align", "colspan", "rowspan"},
    "th": {"align", "colspan", "rowspan"},
    "h1": {"id"},
    "h2": {"id"},
    "h3": {"id"},
    "h4": {"id"},
    "h5": {"id"},
    "h6": {"id"},
}


def _safe_url(value: str, allow_mailto: bool = True) -> bool:
    if not isinstance(value, str):
        return False
    url = value.strip()
    if not url:
        return True
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in url):
        return False
    lowered = url.lower()
    if lowered.startswith(("javascript:", "data:", "vbscript:", "file:")):
        return False
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    scheme = parsed.scheme.lower()
    if scheme in {"http", "https"}:
        return bool(parsed.netloc)
    if scheme == "mailto":
        return allow_mailto
    if scheme:
        return False
    if url.startswith("//"):
        try:
            return bool(urlsplit("https:" + url).netloc)
        except ValueError:
            return False
    return True


def _safe_srcset(value: str) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    for candidate in value.split(","):
        candidate = candidate.strip()
        if not candidate:
            return False
        url = candidate.split()[0]
        if not _safe_url(url, allow_mailto=False):
            return False
    return True


class _SafeHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.stack: list[str] = []
        self.skip_depth = 0

    def _render_attributes(self, tag: str, attrs: list[tuple[str, str | None]]) -> str:
        allowed = ALLOWED_ATTRIBUTES.get(tag, set())
        rendered = []
        seen = set()
        for raw_name, value in attrs:
            name = str(raw_name).lower()
            if name not in allowed or name in seen or value is None:
                continue
            if name in {"href", "src"}:
                if not _safe_url(value, allow_mailto=(name == "href" and tag == "a")):
                    continue
            elif name == "srcset":
                if not _safe_srcset(value):
                    continue
            seen.add(name)
            rendered.append(f' {name}="{html.escape(value, quote=True)}"')
        return "".join(rendered)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if self.skip_depth:
            if tag in DROP_CONTENT_TAGS:
                self.skip_depth += 1
            return
        if tag in DROP_CONTENT_TAGS:
            self.skip_depth = 1
            return
        if tag not in ALLOWED_TAGS:
            return
        rendered = self._render_attributes(tag, attrs)
        self.parts.append(f"<{tag}{rendered}>")
        if tag not in VOID_TAGS:
            self.stack.append(tag)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if self.skip_depth or tag in DROP_CONTENT_TAGS or tag not in ALLOWED_TAGS:
            return
        rendered = self._render_attributes(tag, attrs)
        if tag in VOID_TAGS:
            self.parts.append(f"<{tag}{rendered}>")
        else:
            self.parts.append(f"<{tag}{rendered}></{tag}>")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if self.skip_depth:
            if tag in DROP_CONTENT_TAGS:
                self.skip_depth -= 1
            return
        if tag not in ALLOWED_TAGS or tag in VOID_TAGS:
            return
        if tag not in self.stack:
            return
        while self.stack:
            opened = self.stack.pop()
            self.parts.append(f"</{opened}>")
            if opened == tag:
                break

    def handle_data(self, data: str) -> None:
        if self.skip_depth:
            return
        self.parts.append(html.escape(data, quote=False))

    def handle_comment(self, data: str) -> None:
        return

    def handle_decl(self, decl: str) -> None:
        return

    def handle_pi(self, data: str) -> None:
        return

    def unknown_decl(self, data: str) -> None:
        return

    def result(self) -> str:
        while self.stack:
            self.parts.append(f"</{self.stack.pop()}>")
        return "".join(self.parts)


def sanitize_html(markup: str) -> str:
    parser = _SafeHTMLParser()
    parser.feed(markup)
    parser.close()
    return parser.result()


@dataclass(frozen=True)
class Page:
    source: Path
    title: str
    summary: str
    eyebrow: str
    order: int
    body: str

    @property
    def output_name(self) -> str:
        return "index.html" if self.order == 0 else f"{self.source.stem}.html"


def parse_frontmatter(path: Path) -> Page:
    text = path.read_text(encoding="utf-8")
    if not text.startswith("---\n"):
        raise ValueError(f"missing front matter: {path}")
    _, frontmatter, body = text.split("---\n", 2)
    metadata: dict[str, str] = {}
    for line in frontmatter.splitlines():
        if not line.strip() or ":" not in line:
            continue
        key, value = line.split(":", 1)
        metadata[key.strip()] = value.strip().strip('"')
    required = {"title", "summary", "order"}
    missing = sorted(required - metadata.keys())
    if missing:
        raise ValueError(f"missing {', '.join(missing)} in {path}")
    return Page(
        source=path,
        title=metadata["title"],
        summary=metadata["summary"],
        eyebrow=metadata.get("eyebrow", "Tutorial"),
        order=int(metadata["order"]),
        body=body.strip(),
    )


def strip_first_heading(body: str) -> str:
    return re.sub(r"\A#\s+[^\n]+\n+", "", body, count=1)


def rewrite_links(body: str) -> str:
    body = body.replace("../../assets/readme/", "assets/readme/")
    body = body.replace("../../deploy/", f"{REPO_URL}/blob/main/deploy/")
    body = body.replace(
        "../tutorial-proactive-field-companion.md",
        f"{REPO_URL}/blob/main/docs/tutorial-proactive-field-companion.md",
    )
    body = body.replace(
        "../applications/vineyard-disease-risk-models.md",
        f"{REPO_URL}/blob/main/docs/applications/vineyard-disease-risk-models.md",
    )
    body = body.replace("(../../examples/", f"({REPO_URL}/blob/main/examples/")
    body = re.sub(r"\((\d{2}-[a-z0-9-]+)\.md([#)])", r"(\1.html\2", body)
    # Chapters may link back to the tutorial home page.
    return re.sub(r"\(index\.md([#)])", r"(index.html\1", body)


def render_markdown(body: str) -> str:
    rendered = markdown.markdown(
        rewrite_links(strip_first_heading(body)),
        extensions=["extra", "sane_lists", "toc"],
        extension_configs={"toc": {"permalink": False}},
        output_format="html5",
    )
    return sanitize_html(rendered)


def reading_minutes(body: str) -> int:
    words = len(re.findall(r"\b[\w'-]+\b", body))
    return max(1, round(words / 210))


def nav_items(pages: list[Page], current: Page, mobile: bool = False) -> str:
    links = []
    for page in pages:
        active = page.order == current.order
        label = "Overview" if page.order == 0 else f"{page.order}. {page.title}"
        attrs = ' aria-current="page"' if active else ""
        class_name = "active" if active else ""
        links.append(
            f'<a class="{class_name}" href="{page.output_name}"{attrs}>'
            f"{html.escape(label)}</a>"
        )
    wrapper = "mobile-chapter-links" if mobile else "chapter-links"
    return f'<nav class="{wrapper}" aria-label="Guide">' + "".join(links) + "</nav>"


def chapter_footer(pages: list[Page], current: Page) -> str:
    index = pages.index(current)
    previous = pages[index - 1] if index > 0 else None
    following = pages[index + 1] if index + 1 < len(pages) else None
    parts = ['<nav class="chapter-footer" aria-label="Previous and next chapter">']
    if previous:
        parts.append(
            f'<a class="chapter-direction previous" href="{previous.output_name}">'
            f'<span>Previous</span><strong>{html.escape(previous.title)}</strong></a>'
        )
    else:
        parts.append('<span class="chapter-direction spacer"></span>')
    if following:
        parts.append(
            f'<a class="chapter-direction next" href="{following.output_name}">'
            f'<span>Next</span><strong>{html.escape(following.title)}</strong></a>'
        )
    else:
        parts.append(
            f'<a class="chapter-direction next" href="{REPO_URL}">'
            '<span>Continue</span><strong>Explore the repository</strong></a>'
        )
    parts.append("</nav>")
    return "".join(parts)


def render_page(pages: list[Page], page: Page) -> str:
    content = render_markdown(page.body)
    progress = round((page.order + 1) / len(pages) * 100)
    home_class = " home" if page.order == 0 else ""
    if page.order == 0:
        heading = f"""
        <header class="home-hero">
          <div class="hero-content">
            <h1>{html.escape(page.title)}</h1>
            <p>{html.escape(page.summary)}</p>
            <div class="hero-links">
              <a class="primary-link" href="#try-it">Try it</a>
              <a class="secondary-link" href="{REPO_URL}/blob/main/INSTALL_BOARD.md">Install on a board</a>
            </div>
          </div>
          <figure class="hero-board">
            <img src="assets/licheerv-nano.jpg" alt="LicheeRV Nano with a camera and an antenna, beside a pen and a coin">
            <figcaption>The board: LicheeRV Nano, 256 MB of memory</figcaption>
          </figure>
        </header>
        """
    else:
        heading = f"""
        <header class="chapter-heading">
          <p class="eyebrow">{html.escape(page.eyebrow)}</p>
          <h1>{html.escape(page.title)}</h1>
          <p>{html.escape(page.summary)}</p>
          <div class="chapter-meta">Chapter {page.order} of {len(pages) - 1} / {reading_minutes(page.body)} min read</div>
        </header>
        """

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="description" content="{html.escape(page.summary)}">
  <meta name="theme-color" content="#0b1410">
  <title>{html.escape("nora: " + page.title if page.order == 0 else page.title + " / nora")}</title>
  <link rel="stylesheet" href="assets/site.css">
</head>
<body class="{home_class.strip()}">
  <a class="skip-link" href="#content">Skip to content</a>
  <div class="reading-progress" aria-hidden="true"><span style="width:{progress}%"></span></div>
  <header class="topbar">
    <a class="brand" href="index.html"><span class="brand-mark">N</span><span>nora</span></a>
    <nav class="top-links" aria-label="Project links">
      <a href="{REPO_URL}/blob/main/README.md">README</a>
      <a href="{REPO_URL}">GitHub</a>
    </nav>
  </header>
  {heading}
  <details class="mobile-nav">
    <summary>Guide</summary>
    {nav_items(pages, page, mobile=True)}
  </details>
  <div class="docs-shell">
    <aside class="sidebar">
      <p class="sidebar-label">Guide</p>
      {nav_items(pages, page)}
    </aside>
    <main id="content" class="content">
      {content}
      {chapter_footer(pages, page)}
    </main>
  </div>
  <footer class="site-footer">
    <p>nora is developed at <a href="{REPO_URL}">github.com/vbaulin/nora</a>. Chapter structure adapted from PocketFlow Tutorial Codebase Knowledge.</p>
  </footer>
  <script type="module" src="assets/site.js"></script>
</body>
</html>
"""


def copy_assets(root: Path, output: Path) -> None:
    assets = output / "assets"
    readme_assets = assets / "readme"
    readme_assets.mkdir(parents=True, exist_ok=True)
    shutil.copy2(root / "docs" / "proactive-agent" / "assets" / "site.css", assets / "site.css")
    shutil.copy2(root / "docs" / "proactive-agent" / "assets" / "site.js", assets / "site.js")
    shutil.copy2(root / "images" / "LicheeRV Nano.jpg", assets / "licheerv-nano.jpg")
    # Every diagram in assets/readme travels with the site, so adding one to a
    # chapter needs no build change.
    for diagram in sorted((root / "assets" / "readme").glob("*.svg")):
        shutil.copy2(diagram, readme_assets / diagram.name)


def validate_output(root: Path, output: Path) -> Path:
    root = root.resolve()
    raw_output = output if output.is_absolute() else root / output
    if raw_output.is_symlink():
        raise ValueError(f"refusing to use a symlink as output: {raw_output}")
    resolved = raw_output.resolve()
    if resolved == root or resolved in root.parents:
        raise ValueError(f"refusing to replace the repository or its parent: {raw_output}")
    source_dir = root / "docs" / "proactive-agent"
    if resolved == source_dir or resolved in source_dir.parents:
        raise ValueError(f"refusing to replace the tutorial source: {raw_output}")
    if root in resolved.parents:
        first_part = resolved.relative_to(root).parts[0]
        if first_part in PROTECTED_OUTPUT_NAMES:
            raise ValueError(f"refusing to replace repository path: {raw_output}")
    if os.path.lexists(raw_output):
        if not raw_output.is_dir():
            raise ValueError(f"output is not a directory: {raw_output}")
        entries = list(raw_output.iterdir())
        if entries:
            marker = raw_output / SITE_MARKER_NAME
            try:
                marker_info = os.lstat(marker)
            except OSError:
                marker_info = None
            if (
                marker_info is None
                or stat.S_ISLNK(marker_info.st_mode)
                or not stat.S_ISREG(marker_info.st_mode)
            ):
                raise ValueError(
                    "refusing to delete a non-empty output directory that was not built by "
                    f"this tutorial builder: {raw_output}"
                )
            try:
                marker_text = marker.read_text(encoding="utf-8")
            except OSError as exc:
                raise ValueError(
                    "refusing to delete a non-empty output directory that was not built by "
                    f"this tutorial builder: {raw_output}"
                ) from exc
            if marker_text != SITE_MARKER_TEXT:
                raise ValueError(
                    "refusing to delete a non-empty output directory that was not built by "
                    f"this tutorial builder: {raw_output}"
                )
    return raw_output


def build(root: Path, output: Path) -> list[Path]:
    root = root.resolve()
    output = validate_output(root, output)
    source_dir = root / "docs" / "proactive-agent"
    pages = sorted(
        (parse_frontmatter(path) for path in source_dir.glob("*.md")),
        key=lambda item: item.order,
    )
    if not pages or pages[0].order != 0:
        raise ValueError("tutorial requires an order=0 index page")
    if [page.order for page in pages] != list(range(len(pages))):
        raise ValueError("tutorial page order must be contiguous from zero")

    if output.exists():
        shutil.rmtree(output)
    output.mkdir(parents=True)
    copy_assets(root, output)

    written: list[Path] = []
    for page in pages:
        destination = output / page.output_name
        destination.write_text(render_page(pages, page), encoding="utf-8")
        written.append(destination)
    (output / ".nojekyll").write_text("", encoding="utf-8")
    (output / SITE_MARKER_NAME).write_text(SITE_MARKER_TEXT, encoding="utf-8")
    return written


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", default="_site", help="output directory")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    output = Path(args.output)
    if not output.is_absolute():
        output = root / output
    written = build(root, output)
    print(f"built {len(written)} pages in {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
