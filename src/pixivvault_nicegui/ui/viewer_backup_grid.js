export default {
  props: {
    tiles: {type: Array, default: () => []},
    revision: Number,
    can_open: Boolean,
  },
  emits: ['open-tile'],
  template: `
    <div @load.capture="settle($event, 'loaded')" @error.capture="settle($event, 'failed')">
      <div v-for="tile in tiles" :key="tile.author_id" class="pv-card pv-backup-card"
           :data-testid="'backup-author-' + tile.author_id">
        <div class="pv-backup-tile pv-focus-ring" role="button" :tabindex="can_open ? 0 : -1"
             :aria-disabled="!can_open || undefined" :title="tile.title" :aria-label="tile.label"
             :data-testid="'backup-open-' + tile.author_id" @click="openTile(tile)"
             @keydown.enter.prevent="openTile(tile)" @keydown.space.prevent="openTile(tile)">
          <div class="pv-thumb pv-native-thumb">
            <img :key="revision" :src="tile.thumbnail" alt="" loading="lazy" />
            <div class="pv-native-thumb-loading">
              <span class="pv-image-skeleton" role="status" aria-live="off" aria-busy="true">
                <span class="pv-image-ring" aria-hidden="true"></span>
                <span class="pv-image-skeleton-label">読込中</span>
              </span>
            </div>
          </div>
          <div class="pv-backup-name">{{ tile.author_name }}</div>
        </div>
      </div>
    </div>
  `,
  methods: {
    settle(event, status) {
      if (event.target.tagName === 'IMG') event.target.classList.add('pv-native-thumb-' + status);
    },
    openTile(tile) {
      if (this.can_open) this.$emit('open-tile', {author_id: tile.author_id, revision: this.revision});
    },
  },
};
