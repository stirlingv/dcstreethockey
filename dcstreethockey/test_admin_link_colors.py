"""
Links styled as buttons or cards on admin pages must keep their own text color.

Django admin's base.css colors every link with ``a:link, a:visited { color:
var(--link-fg) }``. That selector is more specific than a lone class, so a rule
like ``.ds-btn { color: #fff }`` loses to it on an ``<a class="ds-btn">``. In
the light theme the admin's link blue (#417893) is almost the same as the
buttons' blue (#417690), and in December 2026 the "View signups" and
"Share & invite" buttons on the admin home page showed as blank blue boxes on
an admin's Mac. The dark theme's pale link blue hid the problem on other
screens. Name ``a.my-class:link, a.my-class:visited`` in the rule that sets the
color, as the templates below already do.
"""

import os
import re
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase

# The weight of Django's own ``a:link`` rule: one pseudo-class, one element.
ADMIN_LINK_SPECIFICITY = (0, 1, 1)

_COLOR = re.compile(r"(?<![-\w])color\s*:")
_STATE = re.compile(r":(hover|focus|focus-visible|focus-within|active)\b")


def admin_templates():
    root = Path(os.path.normpath(settings.BASE_DIR))
    for path in sorted(root.glob("**/templates/admin/**/*.html")):
        if "site-packages" in path.parts or "venv" in path.parts:
            continue
        yield path


def css_rules(html):
    """(selector, declarations) for each rule in the page's <style> blocks."""
    css = "\n".join(re.findall(r"<style[^>]*>(.*?)</style>", html, flags=re.S))
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    css = re.sub(r"\{%.*?%\}|\{\{.*?\}\}", "", css, flags=re.S)
    rules = []
    # Innermost "selectors { declarations }" pairs; @media wrappers drop out.
    for match in re.finditer(r"([^{};]+)\{([^{}]*)\}", css):
        selectors = re.sub(r"^.*@[^{]*$", "", match.group(1).strip())
        for selector in selectors.split(","):
            selector = selector.strip()
            if selector and not selector.startswith("@"):
                rules.append((selector, match.group(2)))
    return rules


def specificity(selector):
    selector = re.sub(r"::[\w-]+", "", selector)
    ids = len(re.findall(r"#[\w-]+", selector))
    classes = len(re.findall(r"\.[\w-]+", selector))
    classes += len(re.findall(r"\[[^\]]*\]", selector))
    classes += len(re.findall(r"(?<!:):[\w-]+", selector))
    elements = len(re.findall(r"(?:^|[\s>+~])[a-zA-Z][\w-]*", selector))
    return (ids, classes, elements)


def link_color_rules(rules, link_classes):
    """Resting-state color rules whose subject is a link with these classes."""
    for selector, declarations in rules:
        if not _COLOR.search(declarations):
            continue
        subject = re.split(r"[\s>+~]+", selector)[-1]
        if _STATE.search(subject):
            continue
        element = re.match(r"[a-zA-Z][\w-]*", subject)
        if element and element.group(0) != "a":
            continue
        subject_classes = set(re.findall(r"\.([\w-]+)", subject))
        if subject_classes and subject_classes <= link_classes:
            yield selector


def outranked_link_colors(html):
    """Links whose own text color loses to the admin's a:link rule."""
    rules = css_rules(html)
    problems = []
    for match in re.finditer(r"<a\b([^>]*)>", html, flags=re.S):
        attributes = match.group(1)
        if re.search(r'style="[^"]*(?<![-\w])color\s*:', attributes):
            continue
        class_attr = re.search(r'class="([^"]*)"', attributes)
        if not class_attr:
            continue
        link_classes = set(
            re.sub(r"\{%.*?%\}|\{\{.*?\}\}", " ", class_attr.group(1)).split()
        )
        selectors = list(link_color_rules(rules, link_classes))
        if selectors and max(map(specificity, selectors)) < ADMIN_LINK_SPECIFICITY:
            line = html[: match.start()].count("\n") + 1
            problems.append((line, " ".join(sorted(link_classes))))
    return problems


class OutrankedLinkColorCheckTests(SimpleTestCase):
    """The checker itself catches the bug and accepts the fix."""

    def test_lone_class_color_on_a_link_is_flagged(self):
        html = '<style>.btn { color: #fff; }</style><a class="btn" href="/">Go</a>'
        self.assertEqual(outranked_link_colors(html), [(1, "btn")])

    def test_rule_naming_link_and_visited_passes(self):
        html = (
            "<style>.btn, a.btn:link, a.btn:visited { color: #fff; }</style>"
            '<a class="btn" href="/">Go</a>'
        )
        self.assertEqual(outranked_link_colors(html), [])

    def test_hover_rule_alone_does_not_count_as_a_fix(self):
        html = (
            "<style>.btn { color: #fff; } a.btn:hover { color: #fff; }</style>"
            '<a class="btn" href="/">Go</a>'
        )
        self.assertEqual(outranked_link_colors(html), [(1, "btn")])

    def test_buttons_and_inline_colors_are_not_flagged(self):
        html = (
            "<style>.btn { color: #fff; }</style>"
            '<button class="btn">Go</button>'
            '<a class="btn" style="color:#fff" href="/">Go</a>'
        )
        self.assertEqual(outranked_link_colors(html), [])

    def test_specificity(self):
        self.assertEqual(specificity(".ds-btn"), (0, 1, 0))
        self.assertEqual(specificity("a.ds-btn:link"), (0, 2, 1))
        self.assertEqual(specificity("a:link"), ADMIN_LINK_SPECIFICITY)
        self.assertEqual(specificity(".ds-actions button.ds-btn"), (0, 2, 1))


class AdminLinkColorTests(SimpleTestCase):
    def test_templates_are_found(self):
        names = {path.name for path in admin_templates()}
        self.assertIn("draft_signups_widget.html", names)
        self.assertIn("schedule_manager.html", names)

    def test_no_admin_link_loses_its_text_color(self):
        failures = []
        root = Path(os.path.normpath(settings.BASE_DIR))
        for path in admin_templates():
            for line, classes in outranked_link_colors(path.read_text()):
                failures.append(f"{path.relative_to(root)}:{line} ({classes})")
        self.assertEqual(
            failures,
            [],
            "These links set their text color with a lone class, which the "
            "admin's a:link rule outranks. Add a.<class>:link and "
            "a.<class>:visited to the rule's selectors.",
        )

    def test_draft_signup_buttons_name_the_link_states(self):
        """Regression: View signups and Share & invite showed as blank buttons."""
        html = (
            Path(os.path.normpath(settings.BASE_DIR))
            / "templates/admin/draft_signups_widget.html"
        ).read_text()
        for needed in (
            "a.ds-btn:link",
            "a.ds-btn:visited",
            '<a class="ds-btn" href="{{ signups_url }}">View signups</a>',
        ):
            self.assertTrue(needed in html, f"{needed!r} is missing")
        self.assertEqual(outranked_link_colors(html), [])
