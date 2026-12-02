// This module runs between the pinned NiceGUI 3.18 renderer and app.mount().
// Both the initial page and socket updates normalize whole element snapshots.
// Vue must observe insertion/replacement/deletion by ID. Within a snapshot
// props are mutable (including model loopback and preserved props on replay).
const parse = window.parseElements;
const normalize = window.replaceUndefinedAttributes;
if (typeof parse === 'function' && typeof normalize === 'function' && window.Vue) {
    window.parseElements = raw => Vue.shallowReactive(parse(raw));
    window.replaceUndefinedAttributes = element => {
        normalize(element);
        element.props = Vue.reactive(element.props);
    };
}
