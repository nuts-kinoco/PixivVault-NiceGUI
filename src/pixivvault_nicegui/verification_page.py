"""Classify only the bounded start of a wire response. Never retain page text."""
from html.parser import HTMLParser
import re
from urllib.parse import urlsplit
from zlib import MAX_WBITS, decompressobj, error as ZlibError


PREFIX_LIMIT = 256 * 1024
HTML_START = re.compile(rb'(?:\xef\xbb\xbf)?\s*<')
_JSON_START = re.compile(rb'(?:\xef\xbb\xbf)?\s*[\[{]')
_CF_SCRIPT = re.compile(
    r"""(?:^|[;{])\s*(?:(?:var|let|const)\s+|window\.)?_cf_chl_opt\s*="""
    r"""|\.src\s*=\s*['"]/cdn-cgi/challenge-platform/""")


def _target(value):
    try:
        target = urlsplit(value)
        return target.hostname, target.path.casefold()
    except ValueError:
        return None, ''


def _verification_path(path):
    return path.startswith(('/cdn-cgi/challenge-platform/', '/captcha/')) or (
        path.rstrip('/') in ('/cdn-cgi/l/chk_captcha', '/captcha', '/recaptcha', '/hcaptcha'))


def challenge_headers(status, headers):
    if headers.get('cf-mitigated', '').strip().lower() == 'challenge':
        return True
    if 300 <= status < 400:
        host, path = _target(headers.get('Location', ''))
        return _verification_path(path) or host == 'challenges.cloudflare.com'
    return False


def is_html(data, headers, *, expect_json):
    if HTML_START.match(data, endpos=PREFIX_LIMIT):
        return True
    media_type = headers.get('Content-Type', '').split(';', 1)[0].strip().lower()
    return (expect_json and bool(data) and media_type in ('text/html', 'application/xhtml+xml')
            and not _JSON_START.match(data, endpos=PREFIX_LIMIT))


class _VerificationPage(HTMLParser):
    cloudflare = False
    widget = False
    javascript = False

    def handle_starttag(self, tag, attrs):
        fields = {key: (value or '').casefold() for key, value in attrs}
        if tag == 'script':
            self.javascript = fields.get('type', '').split(';', 1)[0].strip() in (
                '', 'text/javascript', 'application/javascript', 'module')
        host, path = _target(fields.get('action' if tag == 'form' else 'src', ''))
        if ((tag in ('script', 'form', 'iframe') and path.startswith('/cdn-cgi/challenge-platform/'))
                or fields.get('id') == 'cf-challenge-running'):
            self.cloudflare = True
        if ({'g-recaptcha', 'h-captcha', 'cf-turnstile'} & set(fields.get('class', '').split())
                or (tag == 'form' and _verification_path(path))
                or (tag in ('input', 'form') and
                    any(fields.get(key) in ('captcha', 'g-recaptcha-response', 'h-captcha-response',
                                            'cf-turnstile-response') for key in ('id', 'name')))
                or (tag in ('script', 'iframe') and (
                    (host == 'challenges.cloudflare.com' and
                     (path == '/turnstile' or path.startswith('/turnstile/')))
                    or (host in ('www.google.com', 'www.recaptcha.net', 'www.gstatic.com')
                        and path.startswith('/recaptcha/'))
                    or host == 'hcaptcha.com' or (host and host.endswith('.hcaptcha.com'))))):
            self.widget = True

    def handle_data(self, data):
        if self.cdata_elem == 'script' and self.javascript and _CF_SCRIPT.search(data):
            self.cloudflare = True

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
    return parser.cloudflare, parser.widget


def decode_prefix(data, encoding):
    """Inspection only. Never admit an unnegotiated encoding as product data."""
    if encoding in ('', 'identity'):
        return data
    if encoding == 'br':
        import brotli
        decoder = brotli.Decompressor()
        output = bytearray()
        try:
            while len(output) < PREFIX_LIMIT:
                chunk = decoder.process(data, 32768)
                output.extend(chunk[:PREFIX_LIMIT - len(output)])
                # A decoder may accept new input while still holding output.
                if not chunk or decoder.is_finished():
                    break
                data = b''
        except brotli.error:
            pass
        return bytes(output)
    if encoding in ('gzip', 'deflate'):
        for bits in ((16 + MAX_WBITS,) if encoding == 'gzip' else (MAX_WBITS, -MAX_WBITS)):
            try:
                return decompressobj(bits).decompress(data, PREFIX_LIMIT)
            except ZlibError:
                continue
    return b''
