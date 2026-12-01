"""The build: site → one output tree per platform, plus a manifest with hashes."""

from __future__ import annotations

import hashlib
import json
import mimetypes
import posixpath
import re
import shutil
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from markupsafe import Markup
from slugify import slugify

from constellation.core import feeds, plugins, umami
from constellation.core.build import features
from constellation.core.build.images import ImageSet, make_variants
from constellation.core.markdown.document import Document, Ref, Severity, Warning
from constellation.core.markdown.parse import parse_markdown
from constellation.core.models import Page, Post, Site, Term, TermMeta
from constellation.core.render.gemtext import GemtextRenderer, prefix_headings
from constellation.core.render.gopher import GopherRenderer, GopherTarget, info_line, item_for_url
from constellation.core.render.html import HtmlRenderer
from constellation.core.render.plaintext import summary_text
from constellation.core.routes import (
    RefResolver,
    absolute_url,
    index_output_file,
    index_path,
    media_path,
    output_file,
    platform_path,
    url_for,
)
from constellation.core.themes import (
    Theme,
    load_theme,
    make_environment,
    theme_chain,
    workspace_theme_dirs,
)

MEDIA_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".gmi": "text/gemini",
    ".txt": "text/plain; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".xml": "application/xml",
    ".json": "application/json",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
    ".woff": "font/woff",
    ".pdf": "application/pdf",
    ".mp3": "audio/mpeg",
    ".ogg": "audio/ogg",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".atom": "application/atom+xml",
}


@dataclass(slots=True)
class BuiltFile:
    path: str
    data: bytes
    media_type: str
    source: Path | None = None  # set for copied media (large files are not held in memory twice)

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.bytes()).hexdigest()

    def bytes(self) -> bytes:
        if self.source is not None:
            return self.source.read_bytes()
        return self.data


@dataclass(slots=True)
class PlatformBuild:
    platform: str
    files: dict[str, BuiltFile] = field(default_factory=dict)
    warnings: list[Warning] = field(default_factory=list)
    item_warnings: dict[str, list[Warning]] = field(default_factory=dict)

    def add(
        self,
        path: str,
        data: bytes | str,
        media_type: str | None = None,
        *,
        source: Path | None = None,
    ) -> None:
        raw = data.encode("utf-8") if isinstance(data, str) else data
        mt = media_type or media_type_for(path)
        if self.platform == "gemini" and mt == "text/gemini":
            mt = "text/gemini"
        if path in self.files:
            self.warnings.append(
                Warning(
                    "PATH-COLLISION",
                    "error",
                    self.platform,
                    0,
                    f"two things want to be written to {path!r}; "
                    "rename the page or post that uses a reserved path",
                )
            )
        self.files[path] = BuiltFile(path, raw, mt, source)

    def manifest(self) -> dict[str, dict[str, Any]]:
        return {
            p: {"sha256": f.sha256, "size": len(f.bytes()), "type": f.media_type}
            for p, f in sorted(self.files.items())
        }


@dataclass(slots=True)
class Build:
    site_id: str
    now: datetime
    platforms: dict[str, PlatformBuild] = field(default_factory=dict)

    @property
    def warnings(self) -> list[Warning]:
        return [w for p in self.platforms.values() for w in p.warnings]

    def manifest(self) -> dict[str, Any]:
        return {
            "version": 1,
            "site": self.site_id,
            "built_at": self.now.astimezone(UTC).isoformat().replace("+00:00", "Z"),
            "platforms": {name: pb.manifest() for name, pb in sorted(self.platforms.items())},
        }

    def release_id(self) -> str:
        """Hash of the content only, so an identical rebuild is the same release."""
        payload = json.dumps(
            self.manifest()["platforms"], sort_keys=True, separators=(",", ":")
        ).encode()
        return hashlib.sha256(payload).hexdigest()[:16]


def media_type_for(path: str) -> str:
    if Path(path).name == "gophermap":
        return "text/plain; charset=utf-8"
    ext = Path(path).suffix.lower()
    if ext in MEDIA_TYPES:
        return MEDIA_TYPES[ext]
    guess, _ = mimetypes.guess_type(path)
    return guess or "application/octet-stream"


@dataclass(slots=True)
class Rendered:
    """One content item rendered for one platform."""

    body: str
    summary: str
    warnings: list[Warning]
    doc: Document


def build_site(
    site: Site,
    *,
    platforms: list[str] | None = None,
    now: datetime | None = None,
    include_drafts: bool = False,
    theme_search: list[Path] | None = None,
) -> Build:
    now = now or datetime.now(UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    cfg = site.config
    wanted = platforms or cfg.enabled_platforms()
    if theme_search is None:
        theme_search = workspace_theme_dirs(site.root)
    theme = load_theme(cfg.site.theme, search=theme_search)
    chain = theme_chain(theme, search=theme_search)
    overrides = site.root / "theme"
    build = Build(site_id=site.id, now=now)

    listed = site.published_posts(now)
    visible = site.visible_posts(now)
    if include_drafts:
        drafts = [p for p in site.posts if p.meta.status == "draft" or p.date > now]
        visible = sorted(visible + drafts, key=lambda p: (p.date, p.slug), reverse=True)
    pages = [p for p in site.pages if p.meta.status != "draft" or include_drafts]
    resolver = RefResolver(
        cfg, post_slugs={p.slug for p in site.posts}, page_slugs={p.slug for p in site.pages}
    )
    loaded = plugins.load(site)
    plugin_warnings = list(loaded.warnings)
    docs = _parse_all(
        visible,
        pages,
        resolver,
        lambda item: plugins.expand(item.body, loaded, site, item, warnings=plugin_warnings),
    )
    link_problems = _check_links(site, docs, visible, pages, now)

    image_sets = _image_sets(visible, pages, site) if "web" in wanted else {}

    for platform in wanted:
        if platform not in ("web", "gemini", "gopher"):
            continue
        pb = PlatformBuild(platform)
        pb.warnings.extend(link_problems)
        pb.warnings.extend(plugin_warnings)
        env = make_environment(chain, platform, overrides=overrides if overrides.is_dir() else None)
        ctx = _Context(
            site, platform, env, chain, build, listed, docs, image_sets if platform == "web" else {}
        )
        plugins.install_templates(env, loaded)
        for post in visible:
            ctx.render_post(post, pb)
        for page in pages:
            ctx.render_page(page, pb)
        ctx.render_home(pb)
        ctx.render_terms(pb)
        ctx.render_archives(pb)
        ctx.render_feeds(pb)
        ctx.copy_media(visible, pages, pb)
        if platform == "web":
            ctx.copy_static(pb)
            ctx.render_404(pb)
            ctx.render_search(pb)
            _add_feature_assets(pb, cfg)
            for iset in image_sets.values():
                for v in iset.variants:
                    pb.add(v.path.lstrip("/"), v.data, v.media_type)
            _add_umami(pb, cfg)
        build.platforms[platform] = pb
    plugins.after_build(build, loaded, site)
    return build


FEATURE_ASSETS = Path(__file__).resolve().parent.parent / "assets"


def _add_feature_assets(pb: PlatformBuild, cfg: Any) -> None:
    """Galleries, the image viewer, copy-link buttons, Mastodon comments and search, in any theme.

    The stylesheet uses low-specificity selectors so a theme's own rules win; it is linked
    before the theme's stylesheet when the page has one.
    """
    for name in ("features.css", "features.js"):
        pb.add(
            features.ASSET_PREFIX + name, b"", media_type_for(name), source=FEATURE_ASSETS / name
        )
    css = f'<link rel="stylesheet" href="/{features.ASSET_PREFIX}features.css">'.encode()
    zoom = "" if cfg.features.lightbox else ' data-lightbox="off"'
    js = f'<script defer src="/{features.ASSET_PREFIX}features.js"{zoom}></script>'.encode()
    for f in pb.files.values():
        if f.source is not None or not f.media_type.startswith("text/html"):
            continue
        lower = f.data.lower()
        head = lower.find(b"<head>")
        end = lower.find(b"</head>")
        if head == -1 or end == -1:
            continue  # forwarding pages and fragments
        sheet = lower.find(b'<link rel="stylesheet"', head, end)
        at = sheet if sheet != -1 else end
        f.data = f.data[:at] + css + b"\n" + f.data[at:]
        end = f.data.lower().find(b"</head>")
        f.data = f.data[:end] + js + b"\n" + f.data[end:]


def _add_umami(pb: PlatformBuild, cfg: Any) -> None:
    """Put the Umami script on every built web page, whatever the theme."""
    code = umami.from_config(cfg)
    if code is None:
        return
    web = cfg.platforms.get("web")
    domains = list(web.hostnames) if web is not None else []
    tag = umami.script_tag(code, domains).encode("utf-8")
    duplicated = False
    for f in pb.files.values():
        if f.source is not None or not f.media_type.startswith("text/html"):
            continue
        if code.website_id.encode("utf-8") in f.data:
            duplicated = True  # a hand-pasted copy in Custom HTML; don't load it twice
            continue
        head_end = f.data.lower().find(b"</head>")
        if head_end != -1:
            f.data = f.data[:head_end] + tag + b"\n" + f.data[head_end:]
    if duplicated:
        pb.warnings.append(
            Warning(
                "UMAMI-DUPLICATE",
                "warn",
                "web",
                0,
                "Custom HTML already has an Umami script for this website. Remove it there; "
                "the Umami setting adds the script to every page by itself.",
            )
        )
    if not domains:
        pb.warnings.append(
            Warning(
                "UMAMI-NO-DOMAINS",
                "info",
                "web",
                0,
                "The web platform has no hostnames, so Umami will also count visits to previews "
                "and local copies. Add the site's hostname under Settings → Web.",
            )
        )


def _image_sets(posts: list[Post], pages: list[Page], site: Site) -> dict[str, ImageSet]:
    sets: dict[str, ImageSet] = {}
    for item in [*posts, *pages]:
        for m in item.media:
            url = media_path(item.slug, item.media_name(m), item.kind)
            iset = make_variants(m, url)
            if iset is not None:
                sets[url] = iset
    site_media = site.root / "media"
    if site_media.is_dir():
        for f in sorted(site_media.rglob("*")):
            if f.is_file() and not f.name.startswith("."):
                url = "/media/" + f.relative_to(site_media).as_posix()
                iset = make_variants(f, url)
                if iset is not None:
                    sets[url] = iset
    return sets


def _parse_all(
    posts: list[Post],
    pages: list[Page],
    resolver: RefResolver,
    source: Callable[[Any], str] | None = None,
) -> dict[str, Document]:
    docs: dict[str, Document] = {}

    def resolve(href: str, is_image: bool) -> Ref:
        return resolver.resolve(href, is_image=is_image)

    for item in [*posts, *pages]:
        text = source(item) if source is not None else item.body
        docs[f"{item.kind}:{item.slug}"] = parse_markdown(text, resolve=resolve)
    return docs


def _check_links(
    site: Site,
    docs: dict[str, Document],
    visible: list[Post],
    pages: list[Page],
    now: datetime,
) -> list[Warning]:
    """Links to drafts, future posts, missing pages or missing media are errors.

    Problems inside drafts and scheduled posts are reported as warnings instead, so an
    unfinished draft never blocks publishing the rest of the site.
    """
    published = {p.slug for p in site.visible_posts(now)}
    post_slugs = {p.slug for p in visible}
    page_slugs = {p.slug for p in pages}
    site_media = site.root / "media"
    problems: list[Warning] = []
    for key, doc in docs.items():
        kind, _, slug = key.partition(":")
        item: Post | Page | None = (
            site.post_by_slug(slug) if kind == "post" else site.page_by_slug(slug)
        )
        if item is None:
            continue
        unfinished = item.meta.status == "draft" or (kind == "post" and slug not in published)
        severity: Severity = "warn" if unfinished else "error"
        note = " (in a draft)" if unfinished else ""
        media_names = {item.media_name(m) for m in item.media}

        def report(
            code: str, message: str, key: str = key, severity: Severity = severity, note: str = note
        ) -> None:
            problems.append(Warning(code, severity, "all", 0, f"{key}: {message}{note}"))

        def check_media(target: str, kind: str = kind, media_names: set[str] = media_names) -> None:
            if target.startswith("/"):
                if not (site_media / target.lstrip("/")).is_file():
                    report("LINK-BROKEN-MEDIA", f"site media {target!r} not found")
            elif posixpath.normpath(target) not in media_names:
                report("LINK-BROKEN-MEDIA", f"media {target!r} not found next to the {kind}")

        for ref in doc.refs:
            if ref.kind == "post" and ref.target not in post_slugs:
                if site.post_by_slug(ref.target):
                    report(
                        "LINK-UNPUBLISHED", f"link to post {ref.target!r} which is not published"
                    )
                else:
                    report(
                        "LINK-BROKEN-INTERNAL", f"link to post {ref.target!r} which does not exist"
                    )
            elif ref.kind == "page" and ref.target not in page_slugs:
                report("LINK-BROKEN-INTERNAL", f"link to page {ref.target!r} which does not exist")
            elif ref.kind == "media":
                check_media(ref.target)
        image = item.meta.image
        if image and not urlsplit(image).scheme:
            check_media(image if not image.startswith("media:") else image[len("media:") :])
    return problems


_CSS_UNSAFE = re.compile(r"[;{}<>\\]|url\s*\(|expression\s*\(|@import", re.IGNORECASE)


def css_value(value: object) -> Markup:
    """A theme setting made safe to place inside one CSS declaration."""
    return Markup(_CSS_UNSAFE.sub("", str(value)).replace("\n", " ").strip())


# Templates that render lists of posts and need context a page cannot provide.
LIST_TEMPLATES = frozenset({"home", "list", "terms", "archive", "404", "base", "post"})


class _Context:
    def __init__(
        self,
        site: Site,
        platform: str,
        env: Any,
        chain: list[Theme],
        build: Build,
        listed: list[Post],
        docs: dict[str, Document],
        image_sets: dict[str, ImageSet],
    ) -> None:
        self.site = site
        self.image_sets = image_sets
        self.bodies: dict[str, str] = {}
        self.headings: dict[str, list[tuple[int, str, str]]] = {}
        self._gopher_text = ""
        self.summaries: dict[str, str] = {}
        self.cfg = site.config
        self.platform = platform
        self.env = env
        self.chain = chain
        self.build = build
        self.listed = listed
        self.docs = docs
        self.theme_settings: dict[str, Any] = {}
        self.shown_terms: set[tuple[str, str]] = set()
        for t in reversed(chain):
            self.theme_settings.update(t.defaults())
        user_settings = site.config.theme.get("settings")
        if isinstance(user_settings, dict):
            self.theme_settings.update({str(k): v for k, v in user_settings.items()})
        self._install_globals()

    # ---- template environment -------------------------------------------------------------
    def gopher_target(self) -> GopherTarget:
        from urllib.parse import urlsplit

        pcfg = self.cfg.platform("gopher")
        host = (
            pcfg.hostnames[0] if pcfg.hostnames else urlsplit(pcfg.base_url).hostname
        ) or "localhost"
        return GopherTarget(host, pcfg.port or 70)

    def _install_globals(self) -> None:
        cfg, platform = self.cfg, self.platform

        def url(kind: str, slug: str = "", **extra: str) -> str:
            return platform_path(cfg, platform, kind, slug, **extra)

        def menu_url(item: Any) -> str:
            if getattr(item, "url", None):
                return str(item.url)
            ref = getattr(item, "ref", None) or "home"
            if ref == "home":
                return "/"
            kind, _, slug = ref.partition(":")
            return platform_path(cfg, platform, kind, slug)

        def asset(name: str) -> str:
            # The first theme in the chain that ships the file, so a child theme that only
            # overrides templates still links its parent's stylesheet.
            for t in self.chain:
                if (t.static_dir() / name).is_file():
                    return f"/assets/{t.name}/{name}"
            return f"/assets/{self.chain[0].name}/{name}"

        self.env.globals.update(
            {
                "site": self.site,
                "platform": platform,
                "url_for": url,
                "menu_url": menu_url,
                "absolute_url": lambda path: absolute_url(cfg, platform, path),
                "asset": asset,
                "theme": self.theme_settings,
                "favicon": next(
                    (
                        f"/{name}"
                        for name in ("favicon.svg", "favicon.png", "favicon.ico")
                        if (self.site.root / "media" / name).is_file()
                    ),
                    "",
                ),
                "now": self.build.now,
                "features": cfg.features,
                "search_url": "/search/"
                if platform == "web"
                and cfg.features.search
                and not any(p.slug == "search" for p in self.site.pages)
                else "",
                "hr": cfg.render.gemini.hr,
                "gopher_item": self._gopher_item,
                "gopher_info": lambda text: info_line(
                    str(text), self.gopher_target().host, self.gopher_target().port
                ),
            }
        )
        date_filter = _date_filter(cfg, platform)
        self.env.filters["date"] = date_filter
        calendars = site_calendars(cfg)
        extra = list(calendars[1:])
        if self.theme_settings.get("show_discordian_date") and "discordian" not in calendars:
            extra.append("discordian")
        # Dates in the other calendars the site shows, for a second line under a title.
        self.env.filters["alt_dates"] = lambda d, style="long": [
            date_filter(d, style, calendar=c) for c in extra
        ]
        self.env.globals["calendars"] = calendars
        self.env.globals["primary_calendar"] = calendars[0]
        # The date under a title on Gemini and Gopher: the compact ISO date for the usual
        # calendar with digits, otherwise the full date so other calendars and numerals show.
        text_numerals = cfg.calendar.numerals == "roman" or (
            cfg.calendar.numerals == "cistercian" and cfg.calendar.numerals_text_fallback == "words"
        )
        self.env.globals["text_date_style"] = (
            "short" if calendars[0] == "gregorian" and not text_numerals else "long"
        )
        self.env.filters["isoformat"] = lambda d: d.isoformat()
        self.env.filters["slug"] = lambda s: slugify(str(s))
        from markupsafe import Markup

        from constellation.core.numerals import render_numeral

        def numeral(n: object, system: str | None = None) -> object:
            text = render_numeral(
                int(str(n)),
                system or cfg.calendar.numerals,
                platform,
                text_fallback=cfg.calendar.numerals_text_fallback,
            )
            return Markup(text) if platform == "web" else text

        self.env.filters["numeral"] = numeral
        self.env.filters["css_value"] = css_value
        self.env.filters["prefix_headings"] = prefix_headings
        self.env.filters["ddate"] = lambda d, fmt="%{%A, %B %d%}, %Y YOLD": _ddate(d, fmt, cfg)

    def _render_body(self, item: Post | Page) -> Rendered:
        doc = self.docs[f"{item.kind}:{item.slug}"]

        def u(ref: Ref) -> str:
            return url_for(ref, self.platform, self.cfg, item_slug=item.slug, item_kind=item.kind)

        if self.platform == "gemini":
            res = GemtextRenderer(self.cfg.render.gemini, u).render(doc)
        elif self.platform == "gopher":
            renderer = GopherRenderer(self.cfg.render.gopher, u, self.gopher_target())
            res = renderer.render(doc)
            self._gopher_text = renderer.render_text(doc).text
        else:
            srcsets = {
                path: iset.srcset() for path, iset in self.image_sets.items() if iset.srcset()
            }
            html_renderer = HtmlRenderer(u, image_srcset=srcsets)
            res = html_renderer.render(doc)
            self.headings[f"{item.kind}:{item.slug}"] = html_renderer.headings
        summary = item.meta.summary or summary_text(doc, words=self.cfg.render.summary_words)
        if item.kind == "post":
            # Feeds carry readable text; on Gopher the body is a gophermap, so use the text file.
            self.bodies[item.slug] = self._gopher_text if self.platform == "gopher" else res.text
            self.summaries[item.slug] = summary
        return Rendered(res.text, summary, res.warnings, doc)

    def _common(self, item: Post | Page, rendered: Rendered) -> dict[str, Any]:
        author_id = item.meta.author or self.cfg.site.author
        author = self.cfg.author_by_id(author_id) if author_id else None
        web = self.cfg.platform("web")
        web_url = (
            (web.base_url + platform_path(self.cfg, "web", item.kind, item.slug))
            if web.enabled and web.base_url
            else ""
        )
        gem = self.cfg.platform("gemini")
        gem_path = platform_path(self.cfg, "gemini", item.kind, item.slug) if gem.enabled else ""
        page_url = absolute_url(
            self.cfg, self.platform, platform_path(self.cfg, self.platform, item.kind, item.slug)
        )
        on_web = self.platform == "web"
        return {
            "item": item,
            "body": rendered.body,
            "summary": rendered.summary,
            "author": author,
            "web_url": web_url,
            "gemini_path": gem_path,
            "page_url": page_url,
            "toc": features.toc_entries(
                self.headings.get(f"{item.kind}:{item.slug}", []), self.cfg, item.meta.toc
            )
            if on_web
            else [],
            "share_links": features.share_links(
                self.cfg.features.share, web_url or page_url, item.meta.title
            )
            if on_web and item.kind == "post"
            else [],
        }

    def render_post(self, post: Post, pb: PlatformBuild) -> None:
        rendered = self._render_body(post)
        key = f"post:{post.slug}"
        pb.item_warnings[key] = rendered.warnings
        pb.warnings.extend(rendered.warnings)
        ctx = self._common(post, rendered)
        idx = next((i for i, p in enumerate(self.listed) if p.slug == post.slug), None)
        ctx["prev_post"] = (
            self.listed[idx + 1] if idx is not None and idx + 1 < len(self.listed) else None
        )
        ctx["next_post"] = self.listed[idx - 1] if idx is not None and idx > 0 else None
        ctx["related"] = features.related_posts(post, self.listed, self.cfg.features.related_posts)
        ctx["comments"] = features.comments_context(
            self.cfg, post, ctx["page_url"], platform_path(self.cfg, "web", "post", post.slug)
        )
        if post.meta.mastodon and features.mastodon_toot(post.meta.mastodon) is None:
            pb.warnings.append(
                Warning(
                    "COMMENTS-MASTODON-URL",
                    "warn",
                    self.platform,
                    0,
                    f"post:{post.slug}: mastodon should be the toot's address, such as "
                    "https://mastodon.social/@you/112233445566",
                )
            )
        ctx["featured_image"] = (
            url_for(
                RefResolver(self.cfg).resolve(post.meta.image, is_image=True),
                self.platform,
                self.cfg,
                item_slug=post.slug,
            )
            if post.meta.image
            else ""
        )
        ctx["featured_srcset"] = (
            self.image_sets[ctx["featured_image"]].srcset()
            if ctx["featured_image"] in self.image_sets
            else ""
        )
        series = None
        if post.meta.series:
            term = self.site.series.get(slugify(post.meta.series))
            if term:
                part = post.meta.series_part or (
                    term.posts.index(post) + 1 if post in term.posts else None
                )
                series = {"slug": term.slug, "title": term.title, "part": part}
        ctx["series"] = series
        if self.platform == "gopher":
            ctx["text_selector"] = (
                platform_path(self.cfg, "gopher", "post", post.slug).rstrip("/") + ".txt"
            )
            text = self.env.get_template("post.map").render(**ctx)
            pb.add(output_file(self.cfg, "gopher", "post", post.slug), _tidy(text, "gopher"))
            txt = self.env.get_template("post.txt").render(**{**ctx, "body": self._gopher_text})
            pb.add(ctx["text_selector"].lstrip("/"), _tidy(txt, "gopher"))
            return
        text = self.env.get_template(
            "post.gmi" if self.platform == "gemini" else "post.html"
        ).render(**ctx)
        pb.add(output_file(self.cfg, self.platform, "post", post.slug), _tidy(text, self.platform))

    def render_page(self, page: Page, pb: PlatformBuild) -> None:
        rendered = self._render_body(page)
        key = f"page:{page.slug}"
        pb.item_warnings[key] = rendered.warnings
        pb.warnings.extend(rendered.warnings)
        ctx = self._common(page, rendered)
        name = page.meta.template or "page"
        ext = {"gemini": "gmi", "gopher": "map"}.get(self.platform, "html")
        if name in LIST_TEMPLATES:
            pb.warnings.append(
                Warning(
                    "TEMPLATE-NOT-FOR-PAGES",
                    "warn",
                    self.platform,
                    0,
                    f"{key}: template {name!r} lists posts and cannot render a page; using 'page'",
                )
            )
            name = "page"
        try:
            template = self.env.get_template(f"{name}.{ext}")
        except Exception:
            if page.meta.template:
                pb.warnings.append(
                    Warning(
                        "TEMPLATE-MISSING",
                        "warn",
                        self.platform,
                        0,
                        f"{key}: theme has no {name}.{ext}; using the page template",
                    )
                )
            template = self.env.get_template(f"page.{ext}")
        text = template.render(**ctx)
        pb.add(output_file(self.cfg, self.platform, "page", page.slug), _tidy(text, self.platform))

    def _summaries(self) -> dict[str, str]:
        return {
            p.slug: (
                p.meta.summary
                or summary_text(self.docs[f"post:{p.slug}"], words=self.cfg.render.summary_words)
            )
            for p in self.listed
        }

    def _tpl(self, name: str) -> Any:
        ext = {"gemini": "gmi", "gopher": "map"}.get(self.platform, "html")
        return self.env.get_template(f"{name}.{ext}")

    def _gopher_item(self, item_type: str, text: object, selector: str) -> str:
        target = self.gopher_target()
        if not selector.startswith("URL:"):
            selector = selector.rstrip("/") or "/"
        if item_type == "auto":
            return item_for_url(selector, str(text), target)
        return f"{item_type}{str(text).replace(chr(9), '    ')}\t{selector}\t{target.host}\t{target.port}"

    def render_terms(self, pb: PlatformBuild) -> None:
        summaries = self._summaries()
        listed_slugs = {p.slug for p in self.listed}
        groups: list[tuple[str, dict[str, Term], str]] = [
            ("tag", self.site.tags, "Tags"),
            ("category", self.site.categories, "Categories"),
            ("series", self.site.series, "Series"),
            ("author", self._author_terms(), "Authors"),
        ]
        for kind, terms, heading in groups:
            shown: list[Term] = []
            for term in terms.values():
                posts = [p for p in term.posts if p.slug in listed_slugs]
                if kind != "series":
                    posts = sorted(posts, key=lambda p: (p.date, p.slug), reverse=True)
                if not posts and not term.body:
                    continue
                # Count only what is listed, so drafts never show up in term counts.
                shown.append(term.model_copy(update={"posts": posts}))
                self.shown_terms.add((kind, term.slug))
                term_body = ""
                if term.body and self.platform in ("web", "gemini"):
                    doc = parse_markdown(term.body)
                    term_body = (
                        GemtextRenderer(
                            self.cfg.render.gemini, lambda r: url_for(r, "gemini", self.cfg)
                        )
                        .render(doc)
                        .text
                        if self.platform == "gemini"
                        else HtmlRenderer(lambda r: url_for(r, "web", self.cfg)).render(doc).text
                    )
                author = self.cfg.author_by_id(term.slug) if kind == "author" else None
                text = self._tpl("list").render(
                    term=term,
                    posts=posts,
                    summaries=summaries,
                    term_body=term_body,
                    author=author,
                    avatar=self._avatar_url(author),
                    gemini_path=platform_path(self.cfg, "gemini", kind, term.slug),
                )
                pb.add(
                    output_file(self.cfg, self.platform, kind, term.slug),
                    _tidy(text, self.platform),
                )
            if shown or kind not in ("series", "author"):
                text = self._tpl("terms").render(
                    kind=kind,
                    terms=shown,
                    heading=heading,
                    gemini_path=index_path(self.cfg, "gemini", kind),
                )
                pb.add(index_output_file(self.cfg, self.platform, kind), _tidy(text, self.platform))

    def _author_terms(self) -> dict[str, Term]:
        """One page per author in site.toml, listing the posts they wrote."""
        default = self.cfg.site.author
        out: dict[str, Term] = {}
        for a in self.cfg.authors:
            posts = [p for p in self.site.posts if (p.meta.author or default) == a.id]
            out[a.id] = Term(
                kind="author",
                slug=a.id,
                meta=TermMeta(title=a.name, description=a.bio),
                name=a.name,
                posts=posts,
            )
        return out

    def _avatar_url(self, author: Any) -> str:
        avatar = str(getattr(author, "avatar", "") or "")
        if not avatar or urlsplit(avatar).scheme:
            return avatar
        return media_path(None, avatar)

    def render_archives(self, pb: PlatformBuild) -> None:
        by_year: dict[int, list[Post]] = {}
        for p in self.listed:
            by_year.setdefault(p.date.year, []).append(p)
        years = sorted(((y, len(ps)) for y, ps in by_year.items()), reverse=True)
        text = self._tpl("archive").render(
            year=None,
            years=years,
            posts=self.listed,
            gemini_path=index_path(self.cfg, "gemini", "archive"),
        )
        pb.add(index_output_file(self.cfg, self.platform, "archive"), _tidy(text, self.platform))
        for y, posts in by_year.items():
            text = self._tpl("archive").render(
                year=y,
                years=years,
                posts=posts,
                gemini_path=platform_path(self.cfg, "gemini", "archive", "", year=str(y)),
            )
            pb.add(
                output_file(self.cfg, self.platform, "archive", "", year=str(y)),
                _tidy(text, self.platform),
            )

    def render_feeds(self, pb: PlatformBuild) -> None:
        pcfg = self.cfg.platform(self.platform)
        if pcfg.feeds and not pcfg.base_url:
            pb.warnings.append(
                Warning(
                    "FEED-NO-BASE-URL",
                    "warn",
                    self.platform,
                    0,
                    f"feeds need an absolute address; set platforms.{self.platform}.base_url "
                    "so feed readers can follow the links",
                )
            )
        if "atom" in pcfg.feeds:
            pb.add(
                "feed.xml",
                feeds.atom_feed(
                    self.site,
                    self.listed,
                    platform=self.platform,
                    now=self.build.now,
                    bodies=self.bodies,
                    summaries=self.summaries,
                ),
                "application/atom+xml",
            )
        if self.platform == "web":
            if "json" in pcfg.feeds:
                pb.add(
                    "feed.json",
                    feeds.json_feed(
                        self.site,
                        self.listed,
                        now=self.build.now,
                        bodies=self.bodies,
                        summaries=self.summaries,
                    ),
                    "application/feed+json",
                )
            entries: list[tuple[str, datetime | None]] = [
                ("/", self.listed[0].updated or self.listed[0].date if self.listed else None)
            ]
            for p in self.listed:
                if not p.meta.seo.noindex:
                    entries.append(
                        (platform_path(self.cfg, "web", "post", p.slug), p.updated or p.date)
                    )
            for pg in self.site.pages:
                if pg.meta.status == "published" and not pg.meta.seo.noindex:
                    entries.append((platform_path(self.cfg, "web", "page", pg.slug), pg.updated))
            for kind, terms in (
                ("tag", self.site.tags),
                ("category", self.site.categories),
                ("series", self.site.series),
                ("author", self._author_terms()),
            ):
                for t in terms.values():
                    if (kind, t.slug) in self.shown_terms:
                        entries.append((platform_path(self.cfg, "web", kind, t.slug), None))
            pb.add("sitemap.xml", feeds.sitemap(self.site, entries), "application/xml")
            pb.add("robots.txt", feeds.robots_web(self.site), "text/plain; charset=utf-8")
            for name in ("favicon.ico", "favicon.png", "favicon.svg"):
                src = self.site.root / "media" / name
                if src.is_file():
                    pb.add(name, b"", media_type_for(name), source=src)
        elif self.platform == "gemini":
            pb.add("robots.txt", feeds.robots_gemini(), "text/plain")
            pb.add("favicon.txt", feeds.favicon_txt(self.site), "text/plain")

    def render_home(self, pb: PlatformBuild) -> None:
        summaries = self._summaries()
        home_posts = features.pin_featured(self.listed, self.cfg)
        if self.platform == "gemini":
            text = self.env.get_template("home.gmi").render(
                posts=home_posts, summaries=summaries, gemini_path="/"
            )
            pb.add("index.gmi", _tidy(text, "gemini"))
            return
        if self.platform == "gopher":
            text = self.env.get_template("home.map").render(
                posts=home_posts, summaries=summaries, gemini_path="/"
            )
            pb.add("gophermap", _tidy(text, "gopher"))
            return
        per_page = max(1, self.cfg.platform("web").pagination)
        pages = max(1, -(-len(home_posts) // per_page))
        for n in range(1, pages + 1):
            chunk = home_posts[(n - 1) * per_page : n * per_page]
            pagination = {
                "current": n,
                "pages": pages,
                "prev": "/" if n == 2 else (f"/page/{n - 1}/" if n > 2 else None),
                "next": f"/page/{n + 1}/" if n < pages else None,
            }
            text = self.env.get_template("home.html").render(
                posts=chunk, summaries=summaries, pagination=pagination, gemini_path="/"
            )
            pb.add("index.html" if n == 1 else f"page/{n}/index.html", _tidy(text, "web"))

    def render_search(self, pb: PlatformBuild) -> None:
        """A search page and its index, when [features] search is on."""
        if not self.cfg.features.search:
            return
        if features.SEARCH_PATH in pb.files or any(p.slug == "search" for p in self.site.pages):
            pb.warnings.append(
                Warning(
                    "SEARCH-PATH-TAKEN",
                    "warn",
                    "web",
                    0,
                    "A page already uses /search/, so the search page was not made. Rename the "
                    "page or turn search off under [features].",
                )
            )
            return
        entries: list[tuple[Post | Page, str, Document, str]] = []
        summaries = self._summaries()
        for p in self.listed:
            path = platform_path(self.cfg, "web", "post", p.slug)
            entries.append((p, path, self.docs[f"post:{p.slug}"], summaries.get(p.slug, "")))
        for pg in self.site.pages:
            key = f"page:{pg.slug}"
            if pg.meta.status == "published" and not pg.meta.seo.noindex and key in self.docs:
                path = platform_path(self.cfg, "web", "page", pg.slug)
                entries.append((pg, path, self.docs[key], pg.meta.summary))
        pb.add("search.json", features.search_index(entries), "application/json")
        text = self.env.get_template("search.html").render(gemini_path="/")
        pb.add(features.SEARCH_PATH, _tidy(text, "web"))

    def render_404(self, pb: PlatformBuild) -> None:
        text = self.env.get_template("404.html").render(gemini_path="/")
        pb.add("404.html", _tidy(text, "web"))

    def copy_media(self, posts: list[Post], pages: list[Page], pb: PlatformBuild) -> None:
        for item in [*posts, *pages]:
            for m in item.media:
                target = media_path(item.slug, item.media_name(m), item.kind).lstrip("/")
                pb.add(target, b"", media_type_for(m.name), source=m)
        site_media = self.site.root / "media"
        if site_media.is_dir():
            for f in sorted(site_media.rglob("*")):
                if f.is_file() and not f.name.startswith("."):
                    rel = f.relative_to(site_media).as_posix()
                    pb.add(f"media/{rel}", b"", media_type_for(f.name), source=f)

    def copy_static(self, pb: PlatformBuild) -> None:
        for t in reversed(self.chain):
            static = t.static_dir()
            if not static.is_dir():
                continue
            for f in sorted(static.rglob("*")):
                if f.is_file():
                    rel = f.relative_to(static).as_posix()
                    pb.add(f"assets/{t.name}/{rel}", b"", media_type_for(f.name), source=f)


def site_calendars(cfg: Any) -> list[str]:
    """The calendars in ``calendar.display`` that exist, in order; the first is the main one."""
    from constellation.core.calendars import CALENDARS

    out: list[str] = []
    for name in cfg.calendar.display:
        key = str(name).strip().lower()
        if key in CALENDARS and key not in out:
            out.append(key)
    return out or ["gregorian"]


def with_numerals(text: str, cfg: Any, platform: str) -> Any:
    """Write the numbers in ``text`` in the site's numeral system.

    On the web, Cistercian numbers are inline drawings, so the result is HTML (``Markup``) with
    the rest of the text escaped. Text platforms get Roman numerals, or for Cistercian the
    site's plain-text fallback (digits or words).
    """
    system = cfg.calendar.numerals
    if system == "arabic" or not re.search(r"\d", text):
        return text
    from markupsafe import Markup, escape

    from constellation.core.numerals import render_numeral

    def one(digits: str) -> str:
        return render_numeral(
            int(digits), system, platform, text_fallback=cfg.calendar.numerals_text_fallback
        )

    parts = re.split(r"(\d+)", text)
    if platform == "web":
        return Markup("").join(
            Markup(one(part)) if part.isdigit() else escape(part) for part in parts
        )
    return "".join(one(part) if part.isdigit() else part for part in parts)


def _date_filter(cfg: Any, platform: str = "web") -> Any:
    from constellation.core.content import site_tz

    tz = site_tz(cfg.site.timezone)
    primary = site_calendars(cfg)[0]

    def date(d: datetime, style: str = "long", calendar: str | None = None) -> Any:
        """A date for people to read, in the site's main calendar unless one is named.

        ``long`` dates also use the site's numerals. ``iso`` is the machine format (gemsub feed
        lines, sorting) and is always Gregorian digits; ``short`` keeps digits too, for compact
        lists.
        """
        d = d.astimezone(tz)
        if style == "iso":
            return d.strftime("%Y-%m-%d")
        cal = calendar or primary
        if cal != "gregorian":
            from constellation.core.calendars import format_date

            text = format_date(d, "short" if style == "short" else "long", cal)
        elif style == "short":
            return d.strftime("%Y-%m-%d")
        elif style == "long":
            text = f"{d.strftime('%B')} {d.day}, {d.year}"
        else:
            return d.strftime(style)
        return with_numerals(text, cfg, platform) if style == "long" else text

    return date


def _ddate(d: datetime, fmt: str, cfg: Any) -> str:
    from constellation.core.calendars import ddate
    from constellation.core.content import site_tz

    return ddate(d.astimezone(site_tz(cfg.site.timezone)), fmt)


def _tidy(text: str, platform: str) -> str:
    if platform == "gopher":
        lines = [ln.rstrip("\r") for ln in text.split("\n")]
        while lines and lines[-1].strip() == "":
            lines.pop()
        return "\r\n".join(lines) + "\r\n"
    if platform == "gemini":
        lines = [ln.rstrip() for ln in text.split("\n")]
        out: list[str] = []
        for ln in lines:
            if ln == "" and out and out[-1] == "":
                continue
            out.append(ln)
        while out and out[-1] == "":
            out.pop()
        return "\n".join(out) + "\n"
    return text if text.endswith("\n") else text + "\n"


def write_build(build: Build, out_dir: Path, *, clean: bool = True) -> None:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    for name, pb in build.platforms.items():
        target = out_dir / name
        if clean and target.exists():
            shutil.rmtree(target)
        for path, f in pb.files.items():
            dest = target / path
            dest.parent.mkdir(parents=True, exist_ok=True)
            if f.source is not None:
                shutil.copyfile(f.source, dest)
            else:
                dest.write_bytes(f.data)
    (out_dir / "manifest.json").write_text(
        json.dumps(build.manifest(), indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def diff_manifests(
    old: dict[str, dict[str, Any]], new: dict[str, dict[str, Any]]
) -> dict[str, list[str]]:
    added = sorted(p for p in new if p not in old)
    removed = sorted(p for p in old if p not in new)
    changed = sorted(p for p in new if p in old and old[p]["sha256"] != new[p]["sha256"])
    return {"added": added, "removed": removed, "changed": changed}
