"""Unit tests for DOM-based HTML cleaning, semantic hashing, repeating containers, and chunking."""

from __future__ import annotations

import re

import pytest
from bs4 import BeautifulSoup

from fscout.html_cleaner import (
    CleanedPage,
    chunk_dom_blocks,
    clean_html,
    compute_semantic_hash,
    detect_repeating_containers,
)


def test_br_and_block_boundaries_never_concatenate() -> None:
    raw = (
        "<html><body><main>"
        "<div class='card'>John Smith<br>Professor<br/>jsmith@mit.edu</div>"
        "<p>Jane Doe</p><div>Associate Professor</div>"
        "</main></body></html>"
    )
    cleaned = clean_html(raw, base_url="https://cs.mit.edu/faculty")
    lines = cleaned.text.splitlines()
    assert lines == [
        "John Smith",
        "Professor",
        "jsmith@mit.edu",
        "Jane Doe",
        "Associate Professor",
    ]
    assert "John SmithProfessor" not in cleaned.text
    assert "<br" in cleaned.html


def test_html_entity_decoding_numeric_and_named() -> None:
    raw = (
        "<div data-email='alice&#64;mit.edu'>"
        "Alice &amp; Bob &#x2014; <a href='mailto:bob&#64;mit.edu?subject=Hi'>Email&#160;Bob</a>"
        "</div>"
    )
    cleaned = clean_html(raw, base_url="https://mit.edu/people")
    assert "Alice & Bob" in cleaned.text
    assert "alice@mit.edu" in cleaned.text
    assert "bob@mit.edu" in cleaned.mailto_emails
    assert "bob@mit.edu" in cleaned.text
    assert "data-email=\"alice@mit.edu\"" in cleaned.html
    assert "href=\"mailto:bob@mit.edu\"" in cleaned.html


def test_relative_url_resolution_and_skips() -> None:
    raw = """
    <html><body><main>
      <a href="/people/alice">Alice</a>
      <a href="bob.html">Bob</a>
      <a href="#top">Top</a>
      <a href="javascript:void(0)">JS</a>
      <a href="">Empty</a>
      <a href="mailto:carol@mit.edu?subject=Hello">Contact</a>
      <img src="/img/alice.jpg" alt="Prof. Alice">
      <img src="data:image/gif;base64,R0lGOD==" data-src="imgs/bob.png" alt="Prof. Bob">
    </main></body></html>
    """
    cleaned = clean_html(raw, base_url="https://cs.mit.edu/faculty/index.html")
    assert cleaned.links == [
        "https://cs.mit.edu/people/alice",
        "https://cs.mit.edu/faculty/bob.html",
    ]
    assert cleaned.mailto_emails == ["carol@mit.edu"]
    assert "https://cs.mit.edu/img/alice.jpg" in cleaned.html
    assert "https://cs.mit.edu/faculty/imgs/bob.png" in cleaned.html
    assert "Prof. Alice" in cleaned.text
    assert "Prof. Bob" in cleaned.text
    assert "carol@mit.edu" in cleaned.text


def test_chrome_stripping_and_fallback_guard() -> None:
    normal = """
    <html><body>
      <nav><a href="/home">Home</a><a href="/about">About</a></nav>
      <header>Site Banner Logo</header>
      <main><p>Prof. Ada Lovelace</p></main>
      <aside>Related News</aside>
      <footer>Copyright 2026</footer>
    </body></html>
    """
    cleaned_normal = clean_html(normal, base_url="https://uni.edu")
    assert "Prof. Ada Lovelace" in cleaned_normal.text
    assert "Site Banner Logo" not in cleaned_normal.text
    assert "Copyright 2026" not in cleaned_normal.text
    assert "Related News" not in cleaned_normal.text
    assert "https://uni.edu/home" not in cleaned_normal.links

    wrapped_in_header = """
    <html><body>
      <nav><a href="/nav">Nav</a></nav>
      <header><div class="faculty">Prof. Alan Turing<br>alan@cam.ac.uk</div></header>
    </body></html>
    """
    cleaned_header = clean_html(wrapped_in_header, base_url="https://cam.ac.uk")
    assert "Prof. Alan Turing" in cleaned_header.text
    assert "alan@cam.ac.uk" in cleaned_header.text
    assert "https://cam.ac.uk/nav" not in cleaned_header.links

    wrapped_in_aside = "<html><body><aside><p>Prof. Grace Hopper - grace@yale.edu</p></aside></body></html>"
    cleaned_aside = clean_html(wrapped_in_aside)
    assert "Prof. Grace Hopper" in cleaned_aside.text

    article_header = """
    <html><body><main>
      <article><header><h3>Prof. Emmy Noether</h3></header><p>Mathematics</p></article>
    </main></body></html>
    """
    cleaned_article = clean_html(article_header)
    assert "Prof. Emmy Noether" in cleaned_article.text


def test_noscript_and_script_style_svg_and_attribute_pruning() -> None:
    raw = """
    <html><body><main>
      <script>window.secret = 'ignore';</script>
      <style>.card { color: red; }</style>
      <svg><path d="M0 0"/></svg>
      <noscript>Please enable JavaScript to view this site.</noscript>
      <noscript><div>Prof. Tim Berners-Lee <a href="mailto:timbl@mit.edu">Email</a></div></noscript>
      <div id="c1" class="flex p-4 bg-white md:grid-cols-3" style="color:red" onclick="go()" data-gtm="x">
        <span itemprop="name" title="Faculty Member">Tim</span>
        <a href="/tim" aria-label="Profile of Tim"></a>
      </div>
    </main></body></html>
    """
    cleaned = clean_html(raw, base_url="https://cs.mit.edu")
    assert "window.secret" not in cleaned.text
    assert "color: red" not in cleaned.text
    assert "enable JavaScript" not in cleaned.text
    assert "Prof. Tim Berners-Lee" in cleaned.text
    assert "timbl@mit.edu" in cleaned.mailto_emails
    assert "Profile of Tim" in cleaned.text
    assert 'itemprop="name"' in cleaned.html
    assert 'title="Faculty Member"' in cleaned.html
    assert 'aria-label="Profile of Tim"' in cleaned.html
    assert "onclick=" not in cleaned.html
    assert "style=" not in cleaned.html
    assert "data-gtm=" not in cleaned.html
    assert "md:grid-cols-3" not in cleaned.html
    assert 'id="c1"' not in cleaned.html


def test_semantic_hash_sensitivity_and_normalization() -> None:
    html_a = "<html><body><main><p>Alice   Smith</p><a href='mailto:alice@mit.edu'>Email</a></main></body></html>"
    html_a_ws = "<html><body><main><p>Alice\n  Smith</p><a href='mailto:alice@mit.edu'>Email</a></main></body></html>"
    html_mailto_changed = (
        "<html><body><main><p>Alice Smith</p><a href='mailto:alice2@mit.edu'>Email</a></main></body></html>"
    )
    html_link_changed = (
        "<html><body><main><p>Alice Smith</p><a href='mailto:alice@mit.edu'>Email</a>"
        "<a href='/p/2'>Next</a></main></body></html>"
    )

    c_a = clean_html(html_a, base_url="https://mit.edu")
    c_a_ws = clean_html(html_a_ws, base_url="https://mit.edu")
    c_mailto = clean_html(html_mailto_changed, base_url="https://mit.edu")
    c_link = clean_html(html_link_changed, base_url="https://mit.edu")

    assert c_a.content_hash == c_a_ws.content_hash
    assert c_a.content_hash == compute_semantic_hash(
        CleanedPage(html="", text=c_a.text, content_hash="", links=c_a.links, mailto_emails=c_a.mailto_emails)
    )
    assert c_a.content_hash != c_mailto.content_hash
    assert c_a.content_hash != c_link.content_hash


def test_detect_repeating_containers_cards_and_tables() -> None:
    cards_html = """
    <html><body>
      <nav>
        <ul class="nav-list">
          <li><a href="/1">N1</a></li><li><a href="/2">N2</a></li><li><a href="/3">N3</a></li>
          <li><a href="/4">N4</a></li><li><a href="/5">N5</a></li><li><a href="/6">N6</a></li>
        </ul>
      </nav>
      <main>
        <div id="faculty-grid" class="grid md:grid-cols-3 gap-4">
          <div class="faculty-card p-4"><h3>Prof. Alice 1</h3><a href="mailto:a1@mit.edu">a1@mit.edu</a></div>
          <div class="faculty-card p-4"><h3>Prof. Alice 2</h3><a href="mailto:a2@mit.edu">a2@mit.edu</a></div>
          <div class="faculty-card p-4"><h3>Prof. Alice 3</h3><a href="mailto:a3@mit.edu">a3@mit.edu</a></div>
          <div class="faculty-card p-4"><h3>Prof. Alice 4</h3><a href="mailto:a4@mit.edu">a4@mit.edu</a></div>
          <div class="faculty-card p-4"><h3>Prof. Alice 5</h3><a href="mailto:a5@mit.edu">a5@mit.edu</a></div>
          <div class="faculty-card p-4"><h3>Prof. Alice 6</h3><a href="mailto:a6@mit.edu">a6@mit.edu</a></div>
        </div>
      </main>
    </body></html>
    """
    containers = detect_repeating_containers(cards_html, min_items=5)
    assert containers
    top = containers[0]
    assert top.item_count == 6
    assert len(top.sample_items_html) == 3
    soup = BeautifulSoup(cards_html, "lxml")
    assert len(soup.select(top.container_selector)) == 1
    assert len(soup.select(top.item_selector)) == 6
    assert "nav" not in top.container_selector

    # Table without <tbody> and alternating odd/even classes + header row
    table_html = """
    <html><body><main>
      <table id="dir">
        <tr><th>Name</th><th>Email</th></tr>
        <tr class="odd"><td>Prof. One</td><td>p1@mit.edu</td></tr>
        <tr class="even"><td>Prof. Two</td><td>p2@mit.edu</td></tr>
        <tr class="odd"><td>Prof. Three</td><td>p3@mit.edu</td></tr>
        <tr class="even"><td>Prof. Four</td><td>p4@mit.edu</td></tr>
        <tr class="odd"><td>Prof. Five</td><td>p5@mit.edu</td></tr>
      </table>
    </main></body></html>
    """
    table_containers = detect_repeating_containers(table_html, min_items=5)
    assert table_containers
    t_top = table_containers[0]
    assert t_top.item_count == 5
    t_soup = BeautifulSoup(table_html, "lxml")
    assert len(t_soup.select(t_top.item_selector)) == 5


def test_chunk_dom_blocks_bounds_and_integrity() -> None:
    assert chunk_dom_blocks("   ") == []
    with pytest.raises(ValueError):
        chunk_dom_blocks("<div>a</div>", max_chars=0)

    items = "".join(
        f"<div class='person'><h3>Professor {i}</h3><p>Research in AI {i}</p></div>" for i in range(30)
    )
    html = f"<section>{items}</section>"
    chunks = chunk_dom_blocks(html, max_chars=300)
    assert len(chunks) > 1
    for chunk in chunks:
        assert len(chunk) <= 300
        # No broken/unclosed angle brackets inside tag syntax
        assert not re.search(r"<[^>]*$", chunk)
        assert not re.search(r"^[^<]*>", chunk)

    combined_text = " ".join(BeautifulSoup(c, "lxml").get_text(" ", strip=True) for c in chunks)
    for i in range(30):
        assert f"Professor {i}" in combined_text

    # Giant single text block fallback
    giant_text = " ".join(f"faculty{i}" for i in range(200))
    giant_html = f"<p>{giant_text}</p>"
    giant_chunks = chunk_dom_blocks(giant_html, max_chars=180)
    assert len(giant_chunks) > 1
    for chunk in giant_chunks:
        assert len(chunk) <= 180
