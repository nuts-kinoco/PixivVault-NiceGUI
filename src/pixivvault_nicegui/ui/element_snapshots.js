// This module runs between the pinned NiceGUI 3.18 renderer and app.mount().
// Both the initial page and socket updates normalize whole element snapshots.
// Vue must observe insertion/replacement/deletion by ID. Within a snapshot
// model bindings may also update props in place.
const parse = window.parseElements;
const normalize = window.replaceUndefinedAttributes;
if (typeof parse === 'function' && typeof normalize === 'function' && window.Vue) {
    window.parseElements = raw => Vue.shallowReactive(parse(raw));
    window.replaceUndefinedAttributes = element => {
        normalize(element);
        const props = element.props;
        if ('model-value' in props || 'loopback' in props || element.preserved_props?.length) {
            element.props = Vue.reactive(props);
        } else {
            // Scalar presentation values change with the next snapshot. Keep
            // component-owned nested objects reactive without tracking each
            // read of their containing descriptor's static attributes.
            for (const [key, value] of Object.entries(props)) {
                if (value !== null && typeof value === 'object') {
                    // CardGrid publishes a complete replacement list on every
                    // change. Its component reads card records but never edits
                    // them; the new array still triggers the cards watcher.
                    props[key] = element.tag === 'nicegui-card_grid' && key === 'cards'
                        ? Vue.markRaw(value) : Vue.reactive(value);
                }
            }
        }
    };
}
