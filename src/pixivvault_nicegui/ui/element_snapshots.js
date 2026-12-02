// This module runs between the pinned NiceGUI 3.18 renderer and app.mount().
// Both the initial page and socket updates normalize whole element snapshots.
// Vue must observe insertion/replacement/deletion by ID. Within a snapshot
// model bindings may also update props in place.
const parse = window.parseElements;
const normalize = window.replaceUndefinedAttributes;
const render = window.renderRecursively;
if (typeof parse === 'function' && typeof normalize === 'function' && typeof render === 'function' && window.Vue) {
    const native = new WeakMap();
    const buttons = new WeakMap();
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
            // A plain native text/layout element has no component slots or
            // event closures to compile. Its children are still rendered live.
            const literal = Object.entries(props).every(([name, value]) => !name.startsWith(':') &&
                (value === null || typeof value !== 'object'));
            if (literal && Object.keys(element.slots).length === 1 && !element.slots.default.template) {
                if ((element.tag === 'div' || element.tag === 'span') && !element.events.length) {
                    native.set(element, {attrs: null});
                } else if (element.tag === 'q-btn') {
                    buttons.set(element, {});
                }
            }
        }
    };
    window.renderRecursively = function renderElement(elements, id, context) {
        const element = elements[id];
        const layout = native.get(element);
        if (!layout) {
            const button = buttons.get(element);
            if (!button || context != null) return render(elements, id, context);
            // Reusing the server listener functions avoids updating an
            // unchanged button just because its parent was rendered. Slots
            // still resolve child IDs live. Never mount the prototype VNode.
            const owner = Vue.getCurrentInstance();
            if (!button.node || button.owner !== owner) {
                button.node = render(elements, id, context);
                button.owner = owner;
                button.slots = {...button.node.children, $stable: true};
                return Vue.cloneVNode(button.node);
            }
            // Only a second render of this exact snapshot can reuse its
            // slot definitions. Slot bodies themselves still read live IDs.
            const vnode = Vue.cloneVNode(button.node);
            vnode.children = button.slots;
            return vnode;
        }
        layout.attrs ??= {
            id: 'c' + id, ref: 'r' + id, key: id,
            class: element.class.join(' ') || undefined,
            style: Object.entries(element.style).map(([p, v]) => p + ':' + v + ';').join('') || undefined,
            ...element.props,
        };
        const children = element.slots.default.ids.map(child => renderElement(elements, child, context));
        if (element.text !== null) children.unshift(element.text);
        return Vue.h(element.tag, layout.attrs, children);
    };
}
