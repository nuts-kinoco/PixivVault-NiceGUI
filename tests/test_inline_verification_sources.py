"""Bounded inline loaders must use the same STOP evidence as static script tags."""
import pytest

from pixivvault_nicegui.verification_page import verification_markers


@pytest.mark.parametrize('code,url,expected', [
    ('''const e=document.createElement('script');e.src="{url}";document.head.appendChild(e)''',
     '/cdn-cgi/challenge-platform/h/b/orchestrate/chl_page/v1', (True, True, False)),
    ('''import("{url}")''', 'https://challenges.cloudflare.com/turnstile/v0/api.js', (False, True, False)),
    ('''document.write('<script src="{url}"><\\/script>')''',
     'https://www.google.com/recaptcha/api.js', (False, True, False)),
    ('''const e=document.createElement('script');e.src="{url}";document.head.appendChild(e)''',
     'https://s.pximg.net/error.js', (False, False, False)),
])
def test_inline_equivalent_to_static(code, url, expected):
    static = f'<script src="{url}"></script>'.encode()
    inline = ('<script>' + code.format(url=url) + '</script>').encode()
    assert verification_markers(static) == expected
    assert verification_markers(inline) == expected


@pytest.mark.parametrize('wrap', [
    "/* {example} */ window.ready=true;",
    "const help='{example}';window.ready=true;",
    "// {example}\nwindow.ready=true;",
])
def test_documentation_is_not_a_script_load(wrap):
    example = 'document.write("<script src=/cdn-cgi/challenge-platform/h/b/orchestrate/chl_page/v1>")'
    body = ('<script>' + wrap.format(example=example) + '</script>').encode()
    assert verification_markers(body) == (False, False, False)
