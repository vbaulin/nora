from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path
from urllib.parse import unquote, urlparse

import pytest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "build_tutorial_site.py"


def load_builder():
    spec = importlib.util.spec_from_file_location("build_tutorial_site", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_tutorial_site_builds_with_resolvable_local_links(tmp_path: Path) -> None:
    builder = load_builder()
    output = tmp_path / "site"
    pages = builder.build(ROOT, output)

    assert len(pages) == 9
    assert (output / "index.html").is_file()
    assert (output / "assets" / "readme" / "evidence-loop-mobile.svg").is_file()

    attribute_pattern = re.compile(r'(?:href|src|srcset)="([^"]+)"')
    for page in pages:
        html = page.read_text(encoding="utf-8")
        assert "docs/proactive-agent" not in html
        for raw_target in attribute_pattern.findall(html):
            target = raw_target.split()[0]
            parsed = urlparse(target)
            if parsed.scheme or parsed.netloc or target.startswith(("#", "mailto:")):
                continue
            local = (page.parent / unquote(parsed.path)).resolve()
            assert local.exists(), f"broken local target {target} in {page.name}"


def test_chapter_navigation_has_one_active_entry(tmp_path: Path) -> None:
    builder = load_builder()
    output = tmp_path / "site"
    builder.build(ROOT, output)

    chapter = (output / "05-proactive-dialogue.html").read_text(encoding="utf-8")
    desktop_nav = chapter.split('class="chapter-links"', 1)[1].split("</nav>", 1)[0]
    assert desktop_nav.count('class="active"') == 1
    assert 'href="04-evidence-release.html"' in chapter
    assert 'href="06-research-and-adaptation.html"' in chapter


def test_markdown_renderer_strips_raw_html_and_unsafe_links() -> None:
    builder = load_builder()
    rendered = builder.render_markdown(
        "# Heading\n\n"
        "<script>alert(1)</script>\n\n"
        "<iframe src=\"https://evil.example\"></iframe>\n\n"
        "<img src=\"x\" onerror=\"alert(1)\">\n\n"
        "<a href=\"javascript:alert(1)\">raw</a>\n\n"
        "[link](javascript:alert(2))\n\n"
        "[data](data:text/html;base64,PHNjcmlwdD5hbGVydCgxKTwvc2NyaXB0Pg==)\n\n"
        "[safe](https://example.com) [mail](mailto:a@example.com)\n\n"
        "<picture>\n"
        "  <source media=\"(max-width: 600px)\" srcset=\"../../assets/readme/safe-mobile.svg\">\n"
        "  <img src=\"../../assets/readme/safe.svg\" alt=\"safe diagram\">\n"
        "</picture>\n"
    )
    lowered = rendered.lower()
    assert "<script" not in lowered
    assert "<iframe" not in lowered
    assert "javascript:" not in lowered
    assert "onerror" not in lowered
    assert "alert(1)" not in lowered
    assert "data:text/html" not in lowered
    assert 'href="https://example.com"' in rendered
    assert 'href="mailto:a@example.com"' in rendered
    assert 'srcset="assets/readme/safe-mobile.svg"' in rendered
    assert 'media="(max-width: 600px)"' in rendered
    assert 'src="assets/readme/safe.svg"' in rendered
    assert 'alt="safe diagram"' in rendered


def make_tutorial_repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    source = root / "docs" / "proactive-agent"
    (source / "assets").mkdir(parents=True)
    (root / "assets" / "readme").mkdir(parents=True)
    (root / "images").mkdir()
    (source / "index.md").write_text(
        "---\n"
        "title: Home\n"
        "summary: Home summary\n"
        "order: 0\n"
        "---\n\n"
        "# Home\n\n"
        "Welcome to the tutorial.\n",
        encoding="utf-8",
    )
    (source / "assets" / "site.css").write_text("body {}\n", encoding="utf-8")
    (source / "assets" / "site.js").write_text("", encoding="utf-8")
    (root / "images" / "LicheeRV Nano.jpg").write_bytes(b"jpeg")
    (root / "assets" / "readme" / "diagram.svg").write_text("<svg/>", encoding="utf-8")
    (root / "sentinel.txt").write_text("precious", encoding="utf-8")
    return root


def test_build_refuses_to_delete_repository_or_source(tmp_path: Path) -> None:
    builder = load_builder()
    root = make_tutorial_repo(tmp_path)
    for target in (root, tmp_path, root / "docs", root / "docs" / "proactive-agent"):
        with pytest.raises(ValueError):
            builder.build(root, target)
        assert (root / "sentinel.txt").read_text(encoding="utf-8") == "precious"
        assert (root / "docs" / "proactive-agent" / "index.md").is_file()


def test_build_refuses_to_delete_arbitrary_non_site_directory(tmp_path: Path) -> None:
    builder = load_builder()
    root = make_tutorial_repo(tmp_path)
    output = tmp_path / "important"
    output.mkdir()
    (output / "notes.txt").write_text("keep me", encoding="utf-8")
    with pytest.raises(ValueError):
        builder.build(root, output)
    assert (output / "notes.txt").read_text(encoding="utf-8") == "keep me"


def test_build_replaces_previous_generated_site(tmp_path: Path) -> None:
    builder = load_builder()
    root = make_tutorial_repo(tmp_path)
    output = tmp_path / "site"
    pages = builder.build(root, output)
    assert len(pages) == 1
    assert (output / builder.SITE_MARKER_NAME).is_file()
    (output / "stale.html").write_text("stale", encoding="utf-8")
    pages = builder.build(root, output)
    assert len(pages) == 1
    assert (output / "index.html").is_file()
    assert not (output / "stale.html").exists()


def test_build_refuses_foreign_nojekyll_directory(tmp_path: Path) -> None:
    builder = load_builder()
    root = make_tutorial_repo(tmp_path)
    output = tmp_path / "foreign"
    output.mkdir()
    (output / ".nojekyll").write_text("", encoding="utf-8")
    (output / "index.html").write_text("other site", encoding="utf-8")
    with pytest.raises(ValueError):
        builder.build(root, output)
    assert (output / "index.html").read_text(encoding="utf-8") == "other site"
    assert not (output / builder.SITE_MARKER_NAME).exists()

    wrong_marker = tmp_path / "wrong-marker"
    wrong_marker.mkdir()
    (wrong_marker / builder.SITE_MARKER_NAME).write_text("not ours\n", encoding="utf-8")
    (wrong_marker / "keep.txt").write_text("keep", encoding="utf-8")
    with pytest.raises(ValueError):
        builder.build(root, wrong_marker)
    assert (wrong_marker / "keep.txt").read_text(encoding="utf-8") == "keep"


def test_malformed_urls_are_dropped_without_crashing() -> None:
    builder = load_builder()
    assert builder._safe_url("http://[::1") is False
    assert builder._safe_url("//[") is False
    rendered = builder.sanitize_html('<a href="http://[::1">bad</a><img src="//[">')
    assert "href=" not in rendered
    assert "src=" not in rendered
    assert "bad" in rendered


def test_build_refuses_symlink_output(tmp_path: Path) -> None:
    builder = load_builder()
    root = make_tutorial_repo(tmp_path)
    real = tmp_path / "real"
    real.mkdir()
    (real / "notes.txt").write_text("keep me", encoding="utf-8")
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    with pytest.raises(ValueError):
        builder.build(root, link)
    assert (real / "notes.txt").read_text(encoding="utf-8") == "keep me"
