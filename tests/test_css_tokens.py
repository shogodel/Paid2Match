"""Regression test: every var(--p2m-*) used in main.css must be defined.

Two real bugs this caught: --p2m-shadow (used at the sticky CTA bar on
bounty detail, never defined, so the whole box-shadow declaration was
dropped and the bar had no lift) and --p2m-surface-muted (used in six
places — notification hover/unread, verification badge, hiring strip,
own thread messages — never defined, so unread notifications got no
highlight and read/unread were indistinguishable).

The --p2m-shadow fix is NOT "use var(--p2m-shadow-2)": --p2m-shadow-1..4
are complete multi-layer shadow VALUES, so `0 -4px 16px
var(--p2m-shadow-2)` expands to six lengths and is an invalid
declaration — the browser drops it just like the undefined token.
--p2m-shadow is therefore defined as the bare shadow COLOUR and the
sticky CTA keeps its own offsets. test_multilayer_shadow_tokens_used_whole
guards that failure mode.
"""

import os
import re


def _css_text(app):
    css_path = os.path.join(app.static_folder, 'css', 'main.css')
    with open(css_path) as f:
        return f.read()


def test_every_p2m_token_used_is_defined(app):
    css = _css_text(app)
    defined = set(re.findall(r'(--p2m-[a-z0-9-]+)\s*:', css))
    used = set(re.findall(r'var\((--p2m-[a-z0-9-]+)', css))
    missing = sorted(used - defined)
    assert not missing, f"undefined --p2m-* tokens used in main.css: {missing}"


def test_multilayer_shadow_tokens_used_whole(app):
    """--p2m-shadow-1..4 are complete multi-layer shadow values.

    A declaration like `box-shadow: 0 -4px 16px var(--p2m-shadow-2)`
    expands to six lengths before the colour and is INVALID — the
    browser drops the whole declaration, so the element silently gets
    no shadow even though the token is defined. These tokens may only
    ever be the entire box-shadow value.
    """
    css = _css_text(app)
    for m in re.finditer(r'box-shadow\s*:\s*([^;]+);', css):
        value = re.sub(r'\s*!important\s*$', '', m.group(1)).strip()
        if re.search(r'var\(--p2m-shadow-[1-4]\)', value):
            assert re.fullmatch(r'var\(--p2m-shadow-[1-4]\)', value), (
                "box-shadow uses a multi-layer --p2m-shadow-N token "
                f"mid-declaration (invalid, dropped by the browser): {value}"
            )


def test_buttons_use_go_green_not_terracotta(app):
    """Buttons are green (2026-12-07): terracotta reads as an alert.

    --p2m-action is defined in both themes and is what .btn-primary and
    .btn-outline-primary consume. Terracotta was removed site-wide
    (2026-12-31, Remus): brand primary is Facebook blue #1877F2.
    """
    css = _css_text(app)
    assert css.count('--p2m-action: #198754;') == 2, (
        'expected --p2m-action: #198754 in both light and dark blocks')
    assert '--p2m-action-hover: #146C43;' in css
    assert '--p2m-on-action: #FFFFFF;' in css

    primary = re.search(r'\.btn-primary\s*\{([^}]+)\}', css)
    assert primary, '.btn-primary rule missing'
    assert 'var(--p2m-action)' in primary.group(1)
    assert 'var(--p2m-primary)' not in primary.group(1)

    outline = re.search(r'\.btn-outline-primary\s*\{([^}]+)\}', css)
    assert outline, '.btn-outline-primary rule missing'
    assert 'var(--p2m-action)' in outline.group(1)
    assert 'var(--p2m-primary)' not in outline.group(1)

    assert '--p2m-primary: #1877F2;' in css, (
        'brand primary must be Facebook blue, terracotta removed')
    assert '#D9481C' not in css.upper(), 'terracotta must not return'
