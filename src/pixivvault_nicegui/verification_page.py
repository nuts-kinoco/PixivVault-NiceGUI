"""Classify only the bounded start of a wire response. Never retain page text."""
from html.parser import HTMLParser
import re
from urllib.parse import urlsplit
from zlib import MAX_WBITS, decompressobj, error as ZlibError


PREFIX_LIMIT = 256 * 1024
HTML_START = re.compile(rb'(?:\xef\xbb\xbf)?\s*<')
_JSON_START = re.compile(rb'(?:\xef\xbb\xbf)?\s*[\[{]')
_CF_SCRIPT = re.compile(
    r"""(?:^|[;{,(])\s*(?:(?:(?:var|let|const)\s+|window\s*\.\s*)?_cf_chl_opt"""
    r"""|window\s*\[\s*['"]_cf_chl_opt['"]\s*\])\s*=(?!=)""")
_RECAPTCHA_HOSTS = ('www.google.com', 'www.recaptcha.net', 'www.gstatic.com', 'recaptcha.net')
_CF_PLATFORM = '/cdn-cgi/challenge-platform/'


def _target(value):
    try:
        target = urlsplit(value)
        return target.hostname, target.path.casefold()
    except ValueError:
        return None, ''


def _platform_challenge(path):
    # JS Detections are also injected into ordinary pages (including /h/*/scripts/jsd/).
    return path.startswith(_CF_PLATFORM) and '/scripts/jsd/' not in path


def _verification_path(path):
    return _platform_challenge(path) or path.startswith('/captcha/') or (
        path.rstrip('/') in ('/cdn-cgi/l/chk_captcha', '/cdn-cgi/l/chk_jschl',
                            '/captcha', '/recaptcha', '/hcaptcha'))


def challenge_headers(status, headers):
    if any(k.lower() == 'cf-mitigated' and v.strip().lower() == 'challenge'
           for k, v in headers.items()):
        return True
    if 300 <= status < 400:
        host, path = _target(headers.get('Location', ''))
        return _verification_path(path) or (host == 'challenges.cloudflare.com' and '/scripts/jsd/' not in path)
    return False


def is_html(data, headers, *, expect_json):
    if HTML_START.match(data, endpos=PREFIX_LIMIT):
        return True
    media_type = headers.get('Content-Type', '').split(';', 1)[0].strip().lower()
    return (expect_json and bool(data) and media_type in ('text/html', 'application/xhtml+xml')
            and not _JSON_START.match(data, endpos=PREFIX_LIMIT))


class _VerificationPage(HTMLParser):
    challenge = False
    widget = False
    placeholder = False
    javascript = False

    def handle_starttag(self, tag, attrs):
        fields = {key: (value or '').casefold() for key, value in attrs}
        if tag == 'script':
            self.javascript = fields.get('type', '').split(';', 1)[0].strip() in (
                '', 'text/javascript', 'application/javascript', 'module')
        target = fields.get('action' if tag == 'form' else 'src', '')
        host, path = _target(target)
        hcaptcha = host == 'hcaptcha.com' or (host and host.endswith('.hcaptcha.com'))
        # A verification submission or challenge frame is stronger evidence
        # than a library, checkbox/anchor or widget on the login page.
        if (tag == 'script' and _platform_challenge(path)
                and re.search(r'/orchestrate/chl_page(?:/|$)', path)
                or tag == 'form' and (
                    _verification_path(path) or fields.get('id') == 'challenge-form'
                    or re.search(r'[?&]__cf_chl_[a-z_]+=', target))
                or tag == 'iframe' and (
                    _platform_challenge(path)
                    or host in _RECAPTCHA_HOSTS and path in (
                        '/recaptcha/api2/bframe', '/recaptcha/enterprise/bframe')
                    or hcaptcha and re.search(r'[#?&]frame=challenge(?:&|$)', target))):
            self.challenge = True
        # An error template may contain an empty mount or an input without
        # ever loading a widget. Keep that evidence separate from its loader,
        # frame or generated controls.
        if ({'g-recaptcha', 'h-captcha', 'cf-turnstile'} & set(fields.get('class', '').split())
                or tag in ('input', 'form') and 'captcha' in (fields.get('id'), fields.get('name'))):
            self.placeholder = True
        if (fields.get('id') in ('cf-challenge-running', 'cf-challenge-error')
                or fields.get('id', '').startswith('cf-chl-widget-')
                or (tag in ('input', 'form') and
                    any(fields.get(key) in ('g-recaptcha-response', 'h-captcha-response',
                                            'cf-turnstile-response') for key in ('id', 'name')))
                or (tag in ('script', 'iframe') and (
                    _platform_challenge(path)
                    or (host == 'challenges.cloudflare.com' and
                     (path == '/turnstile' or path.startswith('/turnstile/')))
                    or (host in _RECAPTCHA_HOSTS and path.startswith('/recaptcha/'))
                    or hcaptcha))):
            self.widget = True

    def handle_data(self, data):
        if self.cdata_elem == 'script' and self.javascript and _CF_SCRIPT.search(data):
            self.challenge = True

    def close(self):
        # HTMLParser keeps an unfinished script buffered even after close().
        if self.cdata_elem == 'script':
            self.feed('</script>')
        super().close()


def verification_markers(prefix):
    parser = _VerificationPage()
    try:
        # All markers are ASCII. Text, titles and embedded JSON are not evidence.
        parser.feed(prefix.decode('utf-8', errors='replace'))
        parser.close()
    except (AssertionError, ValueError):
        pass
    return parser.challenge, parser.widget, parser.placeholder


def decode_prefix(data, encoding):
    """Inspection only. Never admit an unnegotiated encoding as product data."""
    if encoding in ('', 'identity'):
        return data
    if encoding in ('gzip', 'deflate'):
        for bits in ((16 + MAX_WBITS,) if encoding == 'gzip' else (MAX_WBITS, -MAX_WBITS)):
            try:
                return decompressobj(bits).decompress(data, PREFIX_LIMIT)
            except ZlibError:
                continue
    return b''
