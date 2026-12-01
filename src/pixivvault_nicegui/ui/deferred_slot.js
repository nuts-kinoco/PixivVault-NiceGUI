export default {
  inheritAttrs: false,
  props: {active: Boolean},
  render() {
    return this.active ? this.$slots.default?.() : null;
  },
};
