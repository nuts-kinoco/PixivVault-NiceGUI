// This module runs between the pinned NiceGUI 3.18 renderer and app.mount().
// Both the initial page and socket updates normalize whole element snapshots.
// Vue must observe insertion/replacement/deletion by ID. Within a snapshot
// model bindings may also update props in place.
const parse = window.parseElements;
const normalize = window.replaceUndefinedAttributes;
const render = window.renderRecursively;
if (typeof parse === 'function' && typeof normalize === 'function' && window.Vue) {
    const leaves = new WeakMap();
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
                    props[key] = Vue.reactive(value);
                }
            }
            if (!element.update_method && Object.keys(element.slots).length === 1 &&
                !element.slots.default.template && !element.slots.default.ids.length &&
                Object.entries(props).every(([key, value]) => !key.startsWith(':') &&
                    (value === null || typeof value !== 'object'))) {
                leaves.set(element, []);
            }
        }
    };
    window.renderRecursively = (elements, id, context) => {
        const leaf = leaves.get(elements[id]);
        if (!leaf || context != null) return render(elements, id, context);
        // The ID map invalidates this cache when the snapshot changes. A leaf
        // has no child IDs for its parent to track. Vue keeps the component's
        // own reactive state and effects running normally under v-memo.
        const owner = Vue.getCurrentInstance();
        if (leaf[0] && (leaf[0].ctx !== owner || !leaf[0].el?.isConnected)) leaf.length = 0;
        return Vue.withMemo([], () => render(elements, id, context), leaf, 0);
    };
}
