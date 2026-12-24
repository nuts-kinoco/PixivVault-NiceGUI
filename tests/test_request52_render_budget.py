"""Exercise the real browser callbacks with a deterministic frame boundary."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from pixivvault_nicegui.ui import verified_image
from test_library_view import library


def run_js(code):
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node is needed for the deterministic browser callback test')
    result = subprocess.run([node, '-'], input=code, encoding='utf-8',
                            capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr


def click_handler(button):
    return next(event.js_handler for event in button._event_listeners.values()
                if event.type == 'click')


def test_cold_image_reveals_in_the_decode_turn():
    source = Path(verified_image.__file__).with_suffix('.js').read_text(encoding='utf-8')
    run_js(source.replace('export default {', 'const component = {', 1) + """
const assert = require('node:assert/strict');
const url = new URL('http://localhost/media/36001/0/view.png');
const image = {
    currentSrc: url.href, complete: true, naturalWidth: 64, naturalHeight: 64,
    getAttribute: () => url.href,
};
const overlay = {
    classList: new Set(['hidden']), dataset: {viewerPending: 'true'},
    setAttribute(name, value) { this[name] = value; },
};
overlay.classList.contains = overlay.classList.has;
overlay.classList.remove = overlay.classList.delete;
let acknowledges = 0;
let nextTicks = 0;
global.document = {baseURI: url.href};
global.window = {};
global.requestAnimationFrame = () => { throw new Error('cold reveal waited a frame'); };
const renderer = {
    ...component.data(), ...component.methods,
    version: 0, src: url.href, auto_reveal: true, frames: [],
    $el: {closest: () => overlay}, imageNodes: new Map([[1, image]]),
    startLoading() {},
    decodeFrame: async () => image,
    $nextTick: async () => {
        ++nextTicks;
        assert.equal(overlay.classList.has('hidden'), false);
        assert.equal(renderer.displayVersion, 1);
    },
    $emit: (event, received) => {
        assert.equal(event, 'load');
        assert.equal(received, url.href);
        ++acknowledges;
    },
};
(async () => {
    await renderer.verify();
    assert.equal(nextTicks, 1);
    assert.equal(acknowledges, 1);
    assert.equal(overlay['aria-hidden'], 'false');
})().catch(error => { console.error(error); process.exitCode = 1; });
""")


@pytest.mark.asyncio
async def test_zip_close_hides_before_focus_layout(library):
    view, _, _ = library
    callback = click_handler(view.viewer.close_button)
    run_js(f'const close = ({callback});' + """
const assert = require('node:assert/strict');
const actions = [], frames = [];
const surface = {
    classList: {add: name => actions.push(name), contains: name => actions.includes(name)},
    parentElement: null,
};
const origin = {};
global.document = {getElementById: () => surface};
global.window = {did_handshake: true, socket: {connected: true}, pvFocus: {
    viewportVersion: () => 12, originOf: () => origin,
    restore: options => {
        assert.equal(options.origin, origin);
        assert.equal(options.atViewport, 12);
        actions.push('focus');
    },
}};
global.requestAnimationFrame = callback => frames.push(callback);
global.emit = () => actions.push('emit');
close();
assert.deepEqual(actions, ['hidden', 'emit']);
assert.equal(frames.length, 1);
frames[0]();
assert.deepEqual(actions, ['hidden', 'emit', 'focus']);
""")


@pytest.mark.asyncio
async def test_author_return_recovers_if_the_first_event_is_lost(library):
    view, _, _ = library
    view.open_author('demo-author-01')
    ids = [view.root.html_id, view.authors_panel.html_id, view.pages_panel.html_id]
    callback = click_handler(view.detail_back)
    run_js(f'const back = ({callback}); const ids = {json.dumps(ids)};' + """
const assert = require('node:assert/strict');
const authors = {classList: new Set(['hidden'])};
const pages = {classList: new Set(), dataset: {}};
for (const panel of [authors, pages]) {
    panel.classList.contains = panel.classList.has;
    panel.classList.remove = panel.classList.delete;
}
const root = {dataset: {active: 'true', libraryGeneration: '23'}};
const nodes = new Map([[ids[0], root], [ids[1], authors], [ids[2], pages]]);
global.document = {getElementById: id => nodes.get(id)};
global.window = {did_handshake: true, socket: {connected: true}};
let confirmed;
const deadlines = new Map();
let timerId = 0;
global.setTimeout = callback => { deadlines.set(++timerId, callback); return timerId; };
global.clearTimeout = id => deadlines.delete(id);
global.MutationObserver = class {
    constructor(callback) { confirmed = callback; }
    observe() {}
    disconnect() {}
};
let emits = 0;
global.emit = generation => {
    ++emits;
    assert.equal(generation, '23');
    assert.equal(root.dataset.pvAuthorReturn, '23');
    assert.equal(pages.classList.has('hidden'), false);
    assert.equal(authors.classList.has('hidden'), true);
    assert.equal(authors.inert, true);
};
back();
assert.equal(emits, 1);
back();
assert.equal(emits, 1);
window.socket.connected = false;
assert.equal(deadlines.size, 1, 'lost delivery must have a recovery deadline');
const [id, expire] = deadlines.entries().next().value;
deadlines.delete(id);
expire();
assert.equal(root.dataset.pvAuthorReturn, undefined);
assert.equal(pages.dataset.pvFocusAfterUpdate, undefined);
assert.equal(authors.inert, false);
window.socket.connected = true;
back();
assert.equal(emits, 2, 'the same button must be able to resend after reconnect');
root.dataset.libraryGeneration = '24';
confirmed();
assert.equal(root.dataset.pvAuthorReturn, undefined);
assert.equal(pages.dataset.pvFocusAfterUpdate, undefined);
assert.equal(authors.inert, false);
assert.equal(deadlines.size, 0);
root.dataset.libraryGeneration = '23';
back();
root.dataset.authorReturnAck = '23';
confirmed();
assert.equal(root.dataset.pvAuthorReturn, undefined);
assert.equal(authors.inert, false);
assert.equal(deadlines.size, 0);
""")


@pytest.mark.asyncio
@pytest.mark.parametrize('test_id', ['library-back', 'library-detail-close'])
@pytest.mark.parametrize('invalid', [False, True], ids=['stale', 'malformed'])
async def test_author_return_dispatches_and_validates_browser_generation(library, test_id, invalid):
    view, _, client = library
    button = next(element for element in view.pages_panel.descendants()
                  if element.props.get('data-testid') == test_id)
    listener = next(event for event in button._event_listeners.values() if event.type == 'click')

    def deliver(generation):
        client.handle_event({'id': button.id, 'listener_id': listener.id,
                             'args': [json.dumps(generation)]})

    view.open_author('demo-author-01')
    first_generation = str(view.state.generation)
    deliver(first_generation)
    assert view.state.selected_author_id is None
    assert not view.page_cards

    # The original click arrives after its retry closed A and the user opened B.
    view.open_author('demo-author-02')
    prior_ack = view.root.props.get('data-author-return-ack')
    deliver('invalid' if invalid else first_generation)
    assert view.state.selected_author_id == 'demo-author-02'
    assert view.root.props.get('data-author-return-ack') == (prior_ack if invalid else first_generation)
    current = str(view.state.generation)
    deliver(current)
    assert view.root.props['data-author-return-ack'] == current
    closed_generation = view.state.generation
    deliver(current)
    assert view.state.selected_author_id is None
    assert view.state.generation == closed_generation
