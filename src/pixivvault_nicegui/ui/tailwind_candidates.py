"""Incremental class discovery for the browser compiler shipped with NiceGUI 3.18."""
from hashlib import sha256
from pathlib import Path

import nicegui
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route


def register_tailwind_asset(app):
    # Keep the framework's default route on any other bundle. Its minified
    # compiler and CSS source handling are private to this exact build.
    asset = Path(nicegui.__file__).parent / 'static' / 'tailwindcss.min.js'
    source = asset.read_bytes()
    if sha256(source).hexdigest() != '4df034809c175da313a3e44657411bd26cbd52ceb16f52f028e35e3d646bb9c8':
        return
    path = f'/_nicegui/{nicegui.__version__}/static/tailwindcss.min.js'
    if any(getattr(route, 'path', None) == path for route in app.routes):
        return
    adapter = Path(__file__).with_suffix('.js').read_bytes()
    # Leave Vn (source stylesheet changes), the compiler, and the original
    # serialized build queue intact. Both HTTP and desktop use this asset.
    source = source.replace(b'async function Rn(t)', adapter + b'\nasync function Rn(t)', 1)
    source = source.replace(b'of document.querySelectorAll("[class]")', b'of classElements(t==="full")', 1)
    source = source.replace(b'for(let e of t){for(let i of e.addedNodes)',
                            b'for(let e of t){recordClassChanges(e);for(let i of e.addedNodes)', 1)
    source = source.replace(b'Ht.textContent=kt.build(Array.from(r))',
                            b'publishUtilities(kt.build(Array.from(r)))', 1)
    etag = '"' + sha256(source).hexdigest() + '"'
    headers = {'Cache-Control': 'no-cache', 'ETag': etag}

    async def serve(request: Request):
        if request.headers.get('if-none-match') == etag:
            return Response(status_code=304, headers=headers)
        return Response(source, media_type='text/javascript', headers=headers)

    # The existing NiceGUI static directory also matches this exact path.
    app.router.routes.insert(0, Route(path, serve, methods=['GET']))
