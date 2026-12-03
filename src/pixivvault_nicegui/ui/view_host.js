const ViewPane = {
  props: {draw: Function},
  setup(props) {
    return () => props.draw();
  },
};

export default {
  setup(_, {slots}) {
    // Each named slot refers to one fixed element ID. Its NiceGUI renderer
    // reads the current descriptor (and descendants) even after a reconnect.
    const readers = new Map();
    return () => {
      for (const name of readers.keys()) {
        if (!slots[name]) readers.delete(name);
      }
      const panes = [];
      for (const name of Object.keys(slots)) {
        if (!name.startsWith('view-')) continue;
        if (!readers.has(name)) readers.set(name, slots[name]);
        panes.push(Vue.h(ViewPane, {key: name, draw: readers.get(name)}));
      }
      return Vue.h('div', null, panes);
    };
  },
};
