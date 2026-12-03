from nicegui import Client, ui


def test_new_view_keeps_existing_view_ids_and_order():
    from pixivvault_nicegui.ui.view_host import ViewHost

    client = Client(ui.page('/test-view-host'))
    try:
        with client, ViewHost() as host:
            first = ui.label('first')
            second = ui.label('second')
        before = host._to_dict()['slots']
        with host:
            third = ui.label('third')
        second.move(host, target_index=0)
        after = host._to_dict()['slots']
        assert list(after) == [f'view-{node.id}' for node in (second, first, third)]
        assert all(after[key] == data for key, data in before.items())
        assert after[f'view-{third.id}'] == {'ids': [third.id]}
        assert not host._to_dict().get('children')
    finally:
        client.delete()


def test_live_panes_reorder_without_remount_and_still_deliver_events():
    from pathlib import Path

    import nicegui
    from playwright.sync_api import sync_playwright
    from pixivvault_nicegui.ui import view_host

    framework = Path(nicegui.__file__).parent / 'static' / 'vue.esm-browser.prod.js'
    module = Path(view_host.__file__).with_suffix('.js')
    with sync_playwright() as runner:
        browser = runner.chromium.launch(headless=True, args=[
            '--disable-gpu', '--disable-webgl', '--disable-software-rasterizer',
            '--disable-background-networking', '--proxy-server=http://127.0.0.1:1',
        ])
        try:
            page = browser.new_page(service_workers='block')
            files = {'/vue.js': framework, '/host.js': module}
            origin = 'http://127.0.0.1:42123'
            def respond(route):
                path = route.request.url.removeprefix(origin)
                if path == '/':
                    route.fulfill(content_type='text/html', body='<div id="app"></div>')
                elif path in files:
                    route.fulfill(content_type='text/javascript', body=files[path].read_bytes())
                else:
                    route.abort()
            page.route('**/*', respond)
            page.goto(origin)
            result = page.evaluate("""async () => {
                window.Vue = await import('/vue.js');
                const Host = (await import('/host.js')).default;
                const order = Vue.ref(['a','b']), labels = Vue.reactive({a:'A',b:'B',c:'C'});
                let clicks = 0;
                const app = Vue.createApp({render() {
                    const names = order.value;
                    const slots = Object.fromEntries(names.map(id => ['view-' + id, () =>
                        Vue.h('button', {id, ref:'button-' + id, onClick:() => clicks++}, labels[id])]));
                    return Vue.h(Host, {view_order:names}, slots);
                }}).mount('#app');
                const first = document.querySelector('#a');
                order.value = ['b','c','a'];
                await Vue.nextTick();
                const reordered = Array.from(document.querySelectorAll('button'), b => b.id);
                labels.a = 'changed';
                order.value = ['c','a'];
                await Vue.nextTick();
                first.click();
                return [reordered, app.$refs['button-a'] === first, first.textContent,
                        clicks, document.querySelector('#b') === null];
            }""")
            assert result == [['b', 'c', 'a'], True, 'changed', 1, True]
        finally:
            browser.close()

