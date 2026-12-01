"""The site's calendar setting decides which calendar readable dates use."""

from __future__ import annotations

from pathlib import Path

from tests.test_review_fixes_core import SITE_TOML, build, make_site, post

POSTS = {"content/posts/2026-01-10-a.md": post("A")}  # Chaos 10, 3192 YOLD (Setting Orange)


def _site(tmp_path: Path, extra: str = "") -> Path:
    return make_site(tmp_path / "s", POSTS, toml=SITE_TOML + extra)


def test_default_is_the_usual_calendar(tmp_path: Path) -> None:
    b = build(_site(tmp_path))
    page = b.platforms["web"].files["posts/a/index.html"].data.decode()
    assert ">January 10, 2026</time>" in page and "YOLD" not in page
    gmi = b.platforms["gemini"].files["posts/a.gmi"].data.decode()
    assert "2026-01-10" in gmi and "YOLD" not in gmi


def test_discordian_first_is_the_main_calendar_everywhere(tmp_path: Path) -> None:
    b = build(_site(tmp_path, '\n[calendar]\ndisplay = ["discordian", "gregorian"]\n'))
    web = b.platforms["web"].files
    page = web["posts/a/index.html"].data.decode()
    assert ">Setting Orange, Chaos 10, 3192 YOLD</time>" in page
    assert '<span class="post-date-alt">January 10, 2026</span>' in page
    assert "Chaos 10, 3192 YOLD" in web["index.html"].data.decode()
    gmi = b.platforms["gemini"].files["posts/a.gmi"].data.decode()
    assert "Setting Orange, Chaos 10, 3192 YOLD" in gmi and "January 10, 2026" in gmi
    gopher = b.platforms["gopher"].files["posts/a/gophermap"].data.decode()
    assert "Setting Orange, Chaos 10, 3192 YOLD" in gopher


def test_machine_dates_stay_iso(tmp_path: Path) -> None:
    b = build(_site(tmp_path, '\n[calendar]\ndisplay = ["discordian"]\n'))
    web = b.platforms["web"].files
    assert 'datetime="2026-01-10' in web["posts/a/index.html"].data.decode()
    assert "2026-01-10T" in web["feed.xml"].data.decode()
    home = b.platforms["gemini"].files["index.gmi"].data.decode()
    assert "=> /posts/a.gmi 2026-01-10 A" in home  # gemsub lines need ISO dates


def test_theme_option_adds_discordian_without_repeating_it(tmp_path: Path) -> None:
    theme = "\n[theme.settings]\nshow_discordian_date = true\n"
    page = build(_site(tmp_path, theme)).platforms["web"].files["posts/a/index.html"].data.decode()
    assert ">January 10, 2026</time>" in page and "Chaos 10, 3192 YOLD" in page
    only = '\n[calendar]\ndisplay = ["discordian"]\n' + theme
    page = (
        build(make_site(tmp_path / "t", POSTS, toml=SITE_TOML + only))
        .platforms["web"]
        .files["posts/a/index.html"]
        .data.decode()
    )
    assert page.count("Chaos 10, 3192 YOLD") == 1


def test_unknown_calendar_names_fall_back(tmp_path: Path) -> None:
    b = build(_site(tmp_path, '\n[calendar]\ndisplay = ["mayan", " Discordian "]\n'))
    page = b.platforms["web"].files["posts/a/index.html"].data.decode()
    assert ">Setting Orange, Chaos 10, 3192 YOLD</time>" in page


# ---- numerals in dates ------------------------------------------------------------------------
def test_cistercian_numerals_draw_the_numbers_in_web_dates(tmp_path: Path) -> None:
    b = build(_site(tmp_path, '\n[calendar]\nnumerals = "cistercian"\n'))
    page = b.platforms["web"].files["posts/a/index.html"].data.decode()
    time_text = page.split('<time datetime="2026-01-10', 1)[1].split("</time>", 1)[0]
    assert '<svg class="cistercian" role="img" aria-label="10"' in time_text
    assert '<svg class="cistercian" role="img" aria-label="2026"' in time_text
    assert time_text.split(">", 1)[1].startswith("January ")
    # Gemini cannot draw them; the default text fallback keeps digits.
    gmi = b.platforms["gemini"].files["posts/a.gmi"].data.decode()
    assert "2026-01-10" in gmi and "<svg" not in gmi


def test_roman_numerals_reach_text_platforms(tmp_path: Path) -> None:
    b = build(_site(tmp_path, '\n[calendar]\nnumerals = "roman"\n'))
    assert (
        ">January X, MMXXVI</time>" in b.platforms["web"].files["posts/a/index.html"].data.decode()
    )
    gmi = b.platforms["gemini"].files["posts/a.gmi"].data.decode()
    assert "January X, MMXXVI" in gmi
    assert "=> /posts/a.gmi 2026-01-10 A" in b.platforms["gemini"].files["index.gmi"].data.decode()
    gopher = b.platforms["gopher"].files["posts/a/gophermap"].data.decode()
    assert "January X, MMXXVI" in gopher


def test_normal_numbers_change_nothing(tmp_path: Path) -> None:
    b = build(_site(tmp_path, '\n[calendar]\nnumerals = "arabic"\n'))
    page = b.platforms["web"].files["posts/a/index.html"].data.decode()
    assert ">January 10, 2026</time>" in page and "<svg" not in page
