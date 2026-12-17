"""DOM-based HTML cleaning, semantic hashing, repeating container detection, and chunking."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any
from urllib.parse import unquote, urljoin

from bs4 import BeautifulSoup, Comment, Declaration, Doctype, ProcessingInstruction, Tag
from bs4.element import NavigableString
from pydantic import BaseModel, ConfigDict, Field

_CONTROL_CHAR_TRANS = str.maketrans(
    {chr(c): None for c in (*range(0x00, 0x09), 0x0B, 0x0C, *range(0x0E, 0x20), 0x7F)}
)

_ALWAYS_DROP_TAGS = (
    "script",
    "style",
    "svg",
    "iframe",
    "template",
    "canvas",
    "video",
    "audio",
    "object",
    "embed",
)

_CHROME_TAGS = ("nav", "header", "footer", "aside")

_BLOCK_TAGS = frozenset(
    {
        "address",
        "article",
        "aside",
        "blockquote",
        "dd",
        "div",
        "dl",
        "dt",
        "fieldset",
        "figcaption",
        "figure",
        "footer",
        "form",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hgroup",
        "hr",
        "li",
        "main",
        "nav",
        "ol",
        "p",
        "pre",
        "section",
        "table",
        "tbody",
        "tfoot",
        "thead",
        "tr",
        "ul",
    }
)

_CELL_TAGS = frozenset({"td", "th"})

_KEPT_ATTRS = frozenset(
    {
        "href",
        "src",
        "alt",
        "aria-label",
        "title",
        "itemprop",
        "itemscope",
        "itemtype",
        "data-email",
        "data-mail",
        "colspan",
        "rowspan",
        "scope",
    }
)

_SKIP_URL_PREFIXES = ("javascript:", "vbscript:", "data:", "tel:")

_JS_BOILERPLATE_PHRASES = (
    "enable javascript",
    "turn on javascript",
    "javascript is disabled",
    "javascript is required",
    "requires javascript",
    "support javascript",
    "without javascript",
    "you need to enable javascript",
    "browser does not support javascript",
    "please enable cookies",
)

_SAFE_CSS_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")
_VOLATILE_CLASS_RE = re.compile(
    r"^(?:odd|even|first|last|active|selected|current|open|closed|hidden|visible|clearfix|clear)$"
    r"|.*(?:[-_]\d+)$",
    re.IGNORECASE,
)
_IGNORED_CONTAINER_CHILDREN = frozenset({"script", "style", "svg", "br", "hr", "thead", "tfoot", "colgroup"})


class RepeatingContainer(BaseModel):
    """A DOM container holding repeated sibling faculty/entry items."""

    model_config = ConfigDict(extra="forbid")

    container_selector: str
    item_selector: str
    item_count: int
    sample_items_html: list[str] = Field(default_factory=list)


class CleanedPage(BaseModel):
    """Cleaned DOM HTML, normalized visible text, links, emails, and structure."""

    model_config = ConfigDict(extra="forbid")

    html: str
    text: str
    content_hash: str
    links: list[str] = Field(default_factory=list)
    mailto_emails: list[str] = Field(default_factory=list)
    repeating_containers: list[RepeatingContainer] = Field(default_factory=list)


def _sanitize_input(raw_html: str) -> str:
    if not raw_html:
        return ""
    return raw_html.translate(_CONTROL_CHAR_TRANS)


def _safe_urljoin(base_url: str, ref: str) -> str:
    cleaned_ref = ref.strip()
    if not cleaned_ref:
        return ""
    if not base_url.strip():
        return cleaned_ref
    try:
        return urljoin(base_url.strip(), cleaned_ref)
    except ValueError:
        return cleaned_ref


def _extract_mailto_addresses(href: str) -> list[str]:
    if not href.lower().startswith("mailto:"):
        return []
    raw_part = href[7:].split("?", 1)[0]
    decoded = unquote(raw_part).strip()
    if not decoded:
        return []
    parts = [p.strip() for p in re.split(r"[;,]", decoded) if p.strip()]
    return parts


def _is_inside_article(tag: Tag) -> bool:
    for parent in tag.parents:
        if parent.name == "article":
            return True
        if parent.name in ("nav", "aside"):
            return False
    return False


def _is_inside_chrome(tag: Tag) -> bool:
    for parent in tag.parents:
        if parent.name in _CHROME_TAGS:
            if parent.name in ("header", "footer") and _is_inside_article(parent):
                continue
            return True
    return False


def _collect_visible_pieces(node: Any, pieces: list[str]) -> None:
    if isinstance(node, (Comment, Doctype, ProcessingInstruction, Declaration)):
        return
    if isinstance(node, NavigableString):
        text = str(node).replace("\xa0", " ")
        if text:
            pieces.append(text)
        return
    if not isinstance(node, Tag):
        return

    tag_name = node.name.lower()
    if tag_name in _ALWAYS_DROP_TAGS:
        return

    if tag_name in ("br", "hr"):
        pieces.append("\n")
        return

    if tag_name == "img":
        alt = node.get("alt")
        if isinstance(alt, str) and alt.strip():
            pieces.append(f" {alt.strip()} ")
        return

    is_block = tag_name in _BLOCK_TAGS
    is_cell = tag_name in _CELL_TAGS

    if is_block:
        pieces.append("\n")
    elif is_cell:
        pieces.append(" ")

    before_idx = len(pieces)
    for child in node.children:
        _collect_visible_pieces(child, pieces)

    inner_text = "".join(pieces[before_idx:])
    inner_lower = inner_text.lower()

    if tag_name == "a":
        href = node.get("href")
        if isinstance(href, str) and href.strip().lower().startswith("mailto:"):
            for email in _extract_mailto_addresses(href.strip()):
                if email.lower() not in inner_lower:
                    pieces.append(f" {email} ")
                    inner_lower = f"{inner_lower} {email.lower()}"

    for attr_name in ("data-email", "data-mail"):
        attr_val = node.get(attr_name)
        if isinstance(attr_val, str) and attr_val.strip():
            em = attr_val.strip()
            if em.lower() not in inner_lower:
                pieces.append(f" {em} ")
                inner_lower = f"{inner_lower} {em.lower()}"

    if not inner_text.strip():
        for label_attr in ("aria-label", "title"):
            label_val = node.get(label_attr)
            if isinstance(label_val, str) and label_val.strip():
                pieces.append(f" {label_val.strip()} ")
                break

    if is_block:
        pieces.append("\n")
    elif is_cell:
        pieces.append(" ")


def extract_visible_text(root: Tag) -> str:
    """Extract readable visible text from a DOM node preserving <br> and block boundaries."""
    pieces: list[str] = []
    _collect_visible_pieces(root, pieces)
    raw = "".join(pieces)
    lines: list[str] = []
    for line in raw.splitlines():
        collapsed = " ".join(line.split())
        if collapsed:
            lines.append(collapsed)
    return "\n".join(lines)


def _is_js_boilerplate(ns: Tag) -> bool:
    text = extract_visible_text(ns)
    norm = " ".join(text.lower().split())
    if not norm:
        has_alt = any(
            isinstance(alt := img.get("alt"), str) and bool(alt.strip()) for img in ns.find_all("img")
        )
        has_href = any(
            isinstance(href := a.get("href"), str) and bool(href.strip()) and not href.strip().startswith("#")
            for a in ns.find_all("a")
        )
        return not (has_alt or has_href)
    if "@" in norm or ns.select("a[href^='mailto:' i]"):
        return False
    return len(norm) < 250 and any(phrase in norm for phrase in _JS_BOILERPLATE_PHRASES)


def _remove_comments_and_noise(soup: BeautifulSoup) -> None:
    for node in list(soup.descendants):
        if isinstance(node, (Comment, Doctype, ProcessingInstruction, Declaration)):
            node.extract()

    for tag in soup.find_all(_ALWAYS_DROP_TAGS):
        tag.decompose()

    for ns in soup.find_all("noscript"):
        if _is_js_boilerplate(ns):
            ns.decompose()
        else:
            ns.unwrap()


_HEAD_METADATA_TAGS = ("title", "meta", "link", "base")


def _normalize_head_to_body(soup: BeautifulSoup) -> Tag | None:
    head = soup.head
    if head is not None:
        for meta_tag in head.find_all(_HEAD_METADATA_TAGS):
            meta_tag.decompose()
        promoted = [
            child
            for child in list(head.children)
            if isinstance(child, Tag) or (isinstance(child, NavigableString) and bool(str(child).strip()))
        ]
        if promoted:
            body = soup.body
            if body is None:
                body = soup.new_tag("body")
                parent = soup.html if soup.html is not None else soup
                parent.append(body)
            for idx, node in enumerate(promoted):
                node.extract()
                body.insert(idx, node)
        head.decompose()

    return soup.body if isinstance(soup.body, Tag) else None


def _is_inside_dropped_tag(node: Any) -> bool:
    return any(getattr(parent, "name", None) in _ALWAYS_DROP_TAGS for parent in getattr(node, "parents", ()))


def _has_meaningful_non_chrome_content(body: Tag) -> bool:
    for child in body.descendants:
        if isinstance(child, (Comment, Doctype, ProcessingInstruction, Declaration)):
            continue
        if _is_inside_dropped_tag(child):
            continue
        if isinstance(child, NavigableString):
            if str(child).strip() and not _is_inside_chrome(child):  # type: ignore[arg-type]
                return True
        elif isinstance(child, Tag):
            if child.name in _ALWAYS_DROP_TAGS or child.name in _CHROME_TAGS:
                continue
            if _is_inside_chrome(child):
                continue
            if child.name == "img":
                alt = child.get("alt")
                if isinstance(alt, str) and alt.strip():
                    return True
            if child.name == "a":
                href = child.get("href")
                if isinstance(href, str) and href.strip() and not href.strip().startswith("#"):
                    return True
    return False


def _strip_chrome_with_guard(body: Tag) -> None:
    has_non_chrome = _has_meaningful_non_chrome_content(body)
    chrome_candidates = [
        tag
        for tag in body.find_all(_CHROME_TAGS)
        if not (tag.name in ("header", "footer") and _is_inside_article(tag))
    ]
    if not chrome_candidates:
        return

    if has_non_chrome:
        for tag in chrome_candidates:
            if tag.parent is not None:
                tag.decompose()
        return

    # Guard: page wraps all body content inside <header>/<aside> (or only chrome exists).
    # Keep <header>/<aside> if they hold content; only strip <nav>/<footer> when header/aside has text.
    header_aside_text = " ".join(
        extract_visible_text(t) for t in chrome_candidates if t.name in ("header", "aside") and t.parent is not None
    ).strip()
    if header_aside_text:
        for tag in chrome_candidates:
            if tag.name in ("nav", "footer") and tag.parent is not None:
                tag.decompose()


def _process_links_and_media(
    body: Tag,
    base_url: str,
) -> tuple[list[str], list[str]]:
    links: list[str] = []
    seen_links: set[str] = set()
    mailto_emails: list[str] = []
    seen_emails_lower: set[str] = set()

    for anchor in body.find_all("a"):
        raw_href = anchor.get("href")
        if not isinstance(raw_href, str):
            continue
        href = raw_href.strip()
        if not href or href.startswith("#"):
            continue
        lower_href = href.lower()
        if lower_href.startswith(_SKIP_URL_PREFIXES):
            continue
        if lower_href.startswith("mailto:"):
            addresses = _extract_mailto_addresses(href)
            if addresses:
                anchor["href"] = f"mailto:{addresses[0]}"
            for addr in addresses:
                addr_lower = addr.lower()
                if addr_lower not in seen_emails_lower:
                    seen_emails_lower.add(addr_lower)
                    mailto_emails.append(addr)
            continue

        resolved = _safe_urljoin(base_url, href) if base_url else href
        if resolved:
            anchor["href"] = resolved
            if resolved not in seen_links:
                seen_links.add(resolved)
                links.append(resolved)

    for img in body.find_all("img"):
        raw_src = img.get("src")
        src = raw_src.strip() if isinstance(raw_src, str) else ""
        data_src = img.get("data-src")
        if (not src or src.lower().startswith("data:")) and isinstance(data_src, str):
            candidate = data_src.strip()
            if candidate and not candidate.startswith("#") and not candidate.lower().startswith(_SKIP_URL_PREFIXES):
                src = candidate

        if src and not src.startswith("#") and not src.lower().startswith(_SKIP_URL_PREFIXES):
            resolved_src = _safe_urljoin(base_url, src) if base_url else src
            if resolved_src:
                img["src"] = resolved_src

    return links, mailto_emails


def _safe_classes(tag: Tag) -> list[str]:
    raw_classes = tag.get("class")
    if not isinstance(raw_classes, list):
        return []
    return [str(c) for c in raw_classes if isinstance(c, str) and _SAFE_CSS_IDENT_RE.fullmatch(c)]


def _stable_classes(tag: Tag) -> tuple[str, ...]:
    return tuple(sorted(c for c in _safe_classes(tag) if not _VOLATILE_CLASS_RE.match(c)))


def _select_safe(root: Tag, selector: str) -> list[Tag]:
    try:
        return [el for el in root.select(selector) if isinstance(el, Tag)]
    except Exception:
        return []


def _build_unique_container_selector(soup_root: Tag, target: Tag) -> str | None:
    if target is soup_root or target.name in ("html", "body", "[document]"):
        return "body" if target.name == "body" else None

    parts: list[str] = []
    cur: Tag | None = target
    while cur is not None and cur.name not in ("html", "[document]"):
        if cur.name == "body":
            parts.append("body")
            break

        raw_id = cur.get("id")
        if isinstance(raw_id, str) and _SAFE_CSS_IDENT_RE.fullmatch(raw_id):
            id_sel = f"#{raw_id}"
            matched = _select_safe(soup_root, id_sel)
            if len(matched) == 1 and matched[0] is cur:
                parts.append(id_sel)
                full_sel = " > ".join(reversed(parts))
                full_matched = _select_safe(soup_root, full_sel)
                if len(full_matched) == 1 and full_matched[0] is target:
                    return full_sel

        classes = _stable_classes(cur)
        if classes:
            for cls_combo in (classes[:2], classes[:1]):
                cls_sel = f"{cur.name}.{'.'.join(cls_combo)}"
                matched = _select_safe(soup_root, cls_sel)
                if len(matched) == 1 and matched[0] is cur:
                    parts.append(cls_sel)
                    full_sel = " > ".join(reversed(parts))
                    full_matched = _select_safe(soup_root, full_sel)
                    if len(full_matched) == 1 and full_matched[0] is target:
                        return full_sel

        parent = cur.parent if isinstance(cur.parent, Tag) else None
        if parent is not None:
            same_tag_siblings = [c for c in parent.children if isinstance(c, Tag) and c.name == cur.name]
            if len(same_tag_siblings) > 1:
                idx = next((i + 1 for i, s in enumerate(same_tag_siblings) if s is cur), 1)
                seg = f"{cur.name}:nth-of-type({idx})"
            else:
                seg = cur.name
        else:
            seg = cur.name

        parts.append(seg)
        cur = parent

    if not parts:
        return None
    candidate = " > ".join(reversed(parts))
    matched = _select_safe(soup_root, candidate)
    if len(matched) == 1 and matched[0] is target:
        return candidate
    return None


def _is_meaningful_item(item: Tag) -> bool:
    text = extract_visible_text(item)
    if len(text.strip()) >= 6:
        return True
    if item.select("a[href^='mailto:' i]") or item.get("data-email") or item.get("data-mail"):
        return True
    for a in item.find_all("a"):
        href = a.get("href")
        if isinstance(href, str) and href.strip() and not href.strip().startswith("#"):
            return True
    return False


def _detect_containers_in_soup(
    soup: BeautifulSoup,
    *,
    min_items: int = 5,
    ignore_chrome: bool = True,
) -> list[RepeatingContainer]:
    root = soup.body if soup.body is not None else soup
    if not isinstance(root, Tag):
        return []

    candidates: list[tuple[tuple[int, int, int, int], RepeatingContainer]] = []
    seen_item_selectors: set[str] = set()

    for parent in [root, *root.find_all(True)]:
        if parent.name in _IGNORED_CONTAINER_CHILDREN or parent.name in _ALWAYS_DROP_TAGS:
            continue
        if (
            ignore_chrome
            and (parent.name in _CHROME_TAGS or _is_inside_chrome(parent))
            and not (parent.name in ("header", "footer") and _is_inside_article(parent))
        ):
            continue

        direct_children = [
            child
            for child in parent.children
            if isinstance(child, Tag)
            and child.name not in _IGNORED_CONTAINER_CHILDREN
            and child.name not in _ALWAYS_DROP_TAGS
            and not (ignore_chrome and child.name in _CHROME_TAGS and not _is_inside_article(child))
        ]
        if len(direct_children) < min_items:
            continue

        # Build candidate groupings:
        # 1) (tag, stable_classes) when classes exist
        # 2) tag-only fallback (catches odd/even rows or unclassed <li>/<tr>)
        grouped_by_class: dict[tuple[str, tuple[str, ...]], list[Tag]] = {}
        grouped_by_tag: dict[str, list[Tag]] = {}

        for child in direct_children:
            if not _is_meaningful_item(child):
                continue
            # Skip table header-only rows (<tr> with only <th> and no <td>)
            if child.name == "tr" and child.find("th") is not None and child.find("td") is None:
                continue
            cls_sig = _stable_classes(child)
            if cls_sig:
                grouped_by_class.setdefault((child.name, cls_sig), []).append(child)
            grouped_by_tag.setdefault(child.name, []).append(child)

        group_specs: list[tuple[str, list[Tag]]] = []
        covered_tags: set[str] = set()

        for (tag_name, cls_sig), items in grouped_by_class.items():
            if len(items) >= min_items:
                covered_tags.add(tag_name)
                group_specs.append((f"{tag_name}.{'.'.join(cls_sig[:2])}", items))

        for tag_name, items in grouped_by_tag.items():
            if len(items) >= min_items and (
                tag_name not in covered_tags
                or len(items) > max(len(g) for (t_name, _), g in grouped_by_class.items() if t_name == tag_name)
            ):
                if tag_name == "tr" and any(
                    c.name == "tr" and c.find("th") is not None and c.find("td") is None for c in direct_children
                ):
                    group_specs.append(("tr:has(td)", items))
                else:
                    group_specs.append((tag_name, items))

        if not group_specs:
            continue

        container_selector = _build_unique_container_selector(root, parent)
        if not container_selector:
            continue

        for child_sel, items in group_specs:
            item_selector = f"{container_selector} > {child_sel}"
            if item_selector in seen_item_selectors:
                continue

            matched_items = _select_safe(root, item_selector)
            if len(matched_items) < min_items:
                continue
            # Guard against matching vastly different unrelated siblings
            if len(matched_items) > len(items) + max(2, len(items) // 5):
                continue

            item_texts = [extract_visible_text(el) for el in matched_items]
            non_empty_texts = [t for t in item_texts if len(t) >= 6]
            total_text_len = sum(len(t) for t in item_texts)
            link_count = sum(1 for el in matched_items if el.find("a") is not None)
            if len(non_empty_texts) < max(min_items, int(len(matched_items) * 0.7)):
                continue
            if total_text_len < len(matched_items) * 8 and link_count < min_items:
                continue

            email_or_mailto_hits = sum(
                1
                for el, txt in zip(matched_items, item_texts, strict=True)
                if "@" in txt
                or el.select("a[href^='mailto:' i]")
                or el.get("data-email")
                or el.get("data-mail")
            )

            seen_item_selectors.add(item_selector)
            avg_text_capped = min(total_text_len // max(1, len(matched_items)), 300)
            depth = len(list(parent.parents))
            score = (
                1 if email_or_mailto_hits > 0 else 0,
                len(matched_items),
                avg_text_capped + (link_count * 10),
                depth,
            )
            samples = [str(el) for el in matched_items[:3]]
            candidates.append(
                (
                    score,
                    RepeatingContainer(
                        container_selector=container_selector,
                        item_selector=item_selector,
                        item_count=len(matched_items),
                        sample_items_html=samples,
                    ),
                )
            )

    candidates.sort(key=lambda pair: pair[0], reverse=True)
    return [container for _, container in candidates]


def _prune_bloated_attributes(body: Tag) -> None:
    for tag in body.find_all(True):
        if not tag.attrs:
            continue
        new_attrs: dict[str, Any] = {}
        for key, val in tag.attrs.items():
            key_lower = str(key).lower()
            if key_lower not in _KEPT_ATTRS:
                continue
            if key_lower == "itemscope":
                new_attrs[key_lower] = val
                continue
            if isinstance(val, str):
                stripped = val.strip()
                if stripped:
                    new_attrs[key_lower] = stripped
            elif isinstance(val, list):
                joined = " ".join(str(v).strip() for v in val if str(v).strip())
                if joined:
                    new_attrs[key_lower] = joined
        tag.attrs = new_attrs


def compute_semantic_hash(cleaned: CleanedPage) -> str:
    """Compute SHA-256 over normalized visible text, sorted mailto emails, and sorted links."""
    norm_text = " ".join(cleaned.text.split())
    sorted_mailto = sorted({e.strip() for e in cleaned.mailto_emails if e.strip()})
    sorted_links = sorted({u.strip() for u in cleaned.links if u.strip()})
    payload = json.dumps(
        {
            "text": norm_text,
            "mailto": sorted_mailto,
            "links": sorted_links,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def clean_html(raw_html: str, base_url: str = "") -> CleanedPage:
    """Clean raw HTML with BeautifulSoup/lxml while preserving contact and structural signals."""
    sanitized = _sanitize_input(raw_html)
    if not sanitized.strip():
        page = CleanedPage(html="", text="", content_hash="")
        page.content_hash = compute_semantic_hash(page)
        return page

    soup = BeautifulSoup(sanitized, "lxml")
    _remove_comments_and_noise(soup)
    body = _normalize_head_to_body(soup)
    if body is None:
        body = soup if isinstance(soup, Tag) and not soup.find("html") else None

    if not isinstance(body, Tag):
        page = CleanedPage(html="", text="", content_hash="")
        page.content_hash = compute_semantic_hash(page)
        return page

    _strip_chrome_with_guard(body)
    links, mailto_emails = _process_links_and_media(body, base_url)
    repeating_containers = _detect_containers_in_soup(soup, min_items=5, ignore_chrome=False)
    _prune_bloated_attributes(body)

    cleaned_html = "".join(str(child) for child in body.children).strip()
    visible_text = extract_visible_text(body)

    page = CleanedPage(
        html=cleaned_html,
        text=visible_text,
        content_hash="",
        links=links,
        mailto_emails=mailto_emails,
        repeating_containers=repeating_containers,
    )
    page.content_hash = compute_semantic_hash(page)
    return page


def detect_repeating_containers(raw_or_cleaned_html: str, min_items: int = 5) -> list[RepeatingContainer]:
    """Detect repeating sibling element groups suitable for deterministic CSS extraction."""
    sanitized = _sanitize_input(raw_or_cleaned_html)
    if not sanitized.strip():
        return []
    effective_min = max(1, min_items)
    soup = BeautifulSoup(sanitized, "lxml")
    body = soup.body if soup.body is not None else soup
    has_non_chrome = isinstance(body, Tag) and _has_meaningful_non_chrome_content(body)
    return _detect_containers_in_soup(soup, min_items=effective_min, ignore_chrome=has_non_chrome)


def _split_plain_text(text: str, max_chars: int) -> list[str]:
    stripped = text.strip()
    if not stripped:
        return []
    if len(stripped) <= max_chars:
        return [stripped]

    chunks: list[str] = []
    current = ""
    for token in re.split(r"(\s+)", stripped):
        if not token:
            continue
        if len(token) > max_chars:
            if current.strip():
                chunks.append(current.strip())
                current = ""
            for i in range(0, len(token), max_chars):
                part = token[i : i + max_chars].strip()
                if part:
                    chunks.append(part)
            continue

        candidate = f"{current}{token}" if current else token.lstrip()
        if len(candidate) <= max_chars:
            current = candidate
        else:
            if current.strip():
                chunks.append(current.strip())
            current = token.lstrip()

    if current.strip():
        chunks.append(current.strip())
    return chunks


def _pack_pieces(pieces: list[str], max_chars: int, open_tag: str = "", close_tag: str = "") -> list[str]:
    wrap_overhead = len(open_tag) + len(close_tag)
    can_wrap = bool(open_tag and close_tag and wrap_overhead < max_chars)
    budget = max_chars - wrap_overhead if can_wrap else max_chars

    packed: list[str] = []
    buf: list[str] = []
    buf_len = 0

    for piece in pieces:
        p = piece.strip()
        if not p:
            continue
        if len(p) > budget:
            if buf:
                joined = "\n".join(buf)
                packed.append(f"{open_tag}{joined}{close_tag}" if can_wrap else joined)
                buf = []
                buf_len = 0
            # Piece exceeds wrapped budget (or even max_chars if atomic tag): emit cleanly
            if can_wrap and len(p) <= max_chars:
                packed.append(p)
            else:
                packed.append(p)
            continue

        sep_len = 1 if buf else 0
        if buf_len + sep_len + len(p) <= budget:
            buf.append(p)
            buf_len += sep_len + len(p)
        else:
            joined = "\n".join(buf)
            packed.append(f"{open_tag}{joined}{close_tag}" if can_wrap else joined)
            buf = [p]
            buf_len = len(p)

    if buf:
        joined = "\n".join(buf)
        packed.append(f"{open_tag}{joined}{close_tag}" if can_wrap else joined)
    return packed


def _shallow_open_close(tag: Tag) -> tuple[str, str]:
    clone = BeautifulSoup("", "lxml").new_tag(tag.name)
    for k, v in tag.attrs.items():
        clone[k] = v
    rendered = str(clone)
    close_str = f"</{tag.name}>"
    if rendered.endswith(close_str):
        return rendered[: -len(close_str)], close_str
    return "", ""


def _split_dom_node(node: Any, max_chars: int) -> list[str]:
    if isinstance(node, (Comment, Doctype, ProcessingInstruction, Declaration)):
        return []
    if isinstance(node, NavigableString):
        return _split_plain_text(str(node), max_chars)
    if not isinstance(node, Tag):
        return []

    rendered = str(node).strip()
    if not rendered:
        return []
    if len(rendered) <= max_chars:
        return [rendered]

    children = [
        c
        for c in node.children
        if not isinstance(c, (Comment, Doctype, ProcessingInstruction, Declaration))
        and (isinstance(c, Tag) or str(c).strip())
    ]
    if not children:
        # Giant single leaf element with no splittable children: never cut mid-tag.
        return [rendered]

    if node.name in ("body", "html", "[document]"):
        pieces: list[str] = []
        for child in children:
            pieces.extend(_split_dom_node(child, max_chars))
        return _pack_pieces(pieces, max_chars) if pieces else []

    open_tag, close_tag = _shallow_open_close(node)
    wrap_len = len(open_tag) + len(close_tag)
    has_tag_children = any(isinstance(c, Tag) for c in children)
    if not has_tag_children and (not open_tag or wrap_len >= max_chars // 2):
        # Single leaf element whose own tag overhead cannot fit wrapped chunks: keep intact (never mid-tag).
        return [rendered]

    can_wrap = bool(open_tag and close_tag and wrap_len < max_chars // 2)
    child_max = max(1, max_chars - wrap_len) if (can_wrap and not has_tag_children) else max_chars

    child_pieces: list[str] = []
    for child in children:
        child_pieces.extend(_split_dom_node(child, child_max))

    if not child_pieces:
        return []

    if can_wrap:
        return _pack_pieces(child_pieces, max_chars, open_tag=open_tag, close_tag=close_tag)
    return _pack_pieces(child_pieces, max_chars)


def chunk_dom_blocks(cleaned_html: str, max_chars: int = 12000) -> list[str]:
    """Split HTML along DOM element boundaries (never mid-tag) keeping chunks <= max_chars."""
    if max_chars < 1:
        raise ValueError("max_chars must be >= 1")
    stripped = _sanitize_input(cleaned_html).strip()
    if not stripped:
        return []
    if len(stripped) <= max_chars:
        return [stripped]

    soup = BeautifulSoup(stripped, "lxml")
    root = soup.body if soup.body is not None else soup
    if not isinstance(root, Tag):
        return _split_plain_text(stripped, max_chars)

    pieces: list[str] = []
    for child in root.children:
        pieces.extend(_split_dom_node(child, max_chars))
    return _pack_pieces(pieces, max_chars)
