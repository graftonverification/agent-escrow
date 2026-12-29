"""web/index.html, the reviewer page that is served when the dashboard has not been built."""

import re
from pathlib import Path

WEB = Path(__file__).parent / "web"
PAGE = (WEB / "index.html").read_text()


def test_it_loads_nothing_from_another_site():
    """Regression: it ran a script from a public server next to the stored reviewer key, so
    whoever controls that server could approve calls."""
    loaded = re.findall(r"<(?:script|link|img|iframe)\b[^>]*\b(?:src|href)=\"([^\"]+)\"", PAGE)
    assert loaded == ["plain.css"]
    assert not re.findall(r"@import|url\((?!data:)", PAGE + (WEB / "plain.css").read_text())


def test_the_stylesheet_has_every_class_the_page_uses():
    """If this fails, run `npm run plain-css` in web/."""
    css = (WEB / "plain.css").read_text().replace("\\", "")
    of_the_page = {"fade-in", "pulse-dot", "group"}
    classes = {
        c for value in re.findall(r"class=\"([^\"]*)\"", PAGE) for c in re.sub(r"\$\{[^}]*\}", "", value).split()
    }
    classes |= {c for value in re.findall(r": +'((?:border|text)-[^']+)'", PAGE) for c in value.split()}
    assert len(classes) > 100
    assert not sorted(c for c in classes - of_the_page if f".{c}" not in css)


def test_a_reviewer_can_sign_out():
    assert "localStorage.removeItem(KEY_STORAGE)" in PAGE and 'onclick="signOut()"' in PAGE
