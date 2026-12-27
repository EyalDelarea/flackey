"""The website's pages say what they may load (a Content-Security-Policy meta tag). A browser drops anything
the policy does not name without a word on the page, so what the pages contain must keep fitting it."""
from __future__ import annotations

import base64
import hashlib
import re
from html.parser import HTMLParser
from pathlib import Path

import pytest

SITE = Path(__file__).resolve().parent.parent / "site"
PAGES = sorted(SITE.glob("*.html"))


class Page(HTMLParser):
    """The parts of a page a policy is about."""

    def __init__(self, path: Path):
        super().__init__()
        self.policy: dict[str, list[str]] = {}
        self.inline: list[str] = []      # style="" and on...="" attributes
        self.scripts: list[str] = []     # each script's src, "" for one written into the page
        self.styles: list[str] = []      # each <style>'s text
        self.loads_before_policy = False
        self.feed(path.read_text(encoding="utf-8"))

    def handle_starttag(self, tag, attrs):
        got = dict(attrs)
        if got.get("http-equiv") == "Content-Security-Policy":
            self.policy = {name: values for name, *values in (p.split() for p in got["content"].split(";"))}
        self.inline += [f"<{tag} {name}>" for name in got if name == "style" or name.startswith("on")]
        self.loads_before_policy |= tag in ("link", "script", "style") and not self.policy
        if tag == "script":
            self.scripts.append(got.get("src") or "")
        if tag == "style":
            self.styles.append("")

    def handle_data(self, data):
        if self.lasttag == "style" and self.cdata_elem == "style":
            self.styles[-1] += data


@pytest.mark.parametrize("path", PAGES, ids=lambda p: p.name)
def test_nothing_on_the_page_is_refused_by_its_own_policy(path):
    page = Page(path)
    assert page.policy["default-src"] == ["'none'"]
    assert not page.loads_before_policy
    assert not page.inline, "put it in site.css or site.js"
    assert all(src and "//" not in src for src in page.scripts)
    assert page.policy.get("script-src", []) == (["'self'"] if page.scripts else [])
    hashes = [f"'sha256-{base64.b64encode(hashlib.sha256(css.encode()).digest()).decode()}'" for css in page.styles]
    assert page.policy["style-src"] == ["'self'", *hashes]


def test_the_scripts_only_call_the_address_the_page_allows():
    calls = set()
    for script in SITE.glob("*.js"):
        calls |= set(re.findall(r"fetch\(\s*[\"'`](https://[^/]+)/", script.read_text(encoding="utf-8")))
    assert Page(SITE / "index.html").policy["connect-src"] == sorted(calls)
