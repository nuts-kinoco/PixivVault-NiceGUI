const CardThumbnail = {
  template: `
    <div class="pv-thumb pv-grid-image" :class="{'pv-grid-cover': placeholder}"
         :style="overlay ? {backgroundImage: 'url(' + overlay + ')', backgroundSize: 'contain', backgroundPosition: 'center', backgroundRepeat: 'no-repeat'} : undefined"
         :aria-busy="loading ? 'true' : undefined">
      <img ref="image" draggable="false" @dragstart.prevent :key="attempt" v-if="src !== null" v-show="!failed" :src="saved ? admitted : src" :style="hide_original || overlay ? {opacity: 0} : undefined" alt="" :loading="eager ? 'eager' : 'lazy'"
           :fetchpriority="first ? 'high' : undefined" decoding="async" />
      <div v-if="loading" class="pv-image-skeleton" role="status" aria-live="off"
           data-testid="thumbnail-loading">
        <span class="pv-image-ring" aria-hidden="true"></span>
        <span class="pv-image-skeleton-label">読込中</span>
      </div>
      <div v-else-if="missing || (src === null && placeholder)" class="pv-grid-image-empty">
        <q-icon v-if="placeholder || missing_icon" :name="placeholder || missing_icon" role="img" aria-label="画像未表示"
                aria-hidden="false" data-testid="library-image-placeholder" />
        <span>{{ missing_label || '画像なし' }}</span>
      </div>
      <div v-else-if="failed || src === null" class="pv-grid-image-error column flex-center q-pa-sm"
           role="status" data-testid="thumbnail-unavailable">
        <q-icon name="broken_image" size="32px" />
        <span class="text-caption text-center">{{ saved && missing_label || '画像を取得できませんでした' }}</span>
        <q-tooltip>{{ saved && missing_label || '通信の混雑や取得失敗で画像を表示できません。処理が終わってから画面を再表示してください。' }}</q-tooltip>
      </div>
    </div>
  `,
  props: {src: String, saved: Boolean, active: Boolean, eager: Boolean, first: Boolean, placeholder: String, retry: Number, missing: Boolean, overlay: String, hide_original: Boolean, missing_label: String, missing_icon: String},
  inject: ['observeThumbnail'],
  data() {
    return {failed: false, loading: false, attempt: 0, admitted: undefined};
  },
  mounted() {
    if (this.src === null || this.missing) return;
    this.tracking = this.observeThumbnail(this.$el, near => {
      this.near = near;
      this.updateLoading();
    }, visible => {
      this.loading = visible && Boolean(this.$refs.image && (!this.$refs.image.complete || (this.saved && !this.admitted)));
    }, this.settle);
    if (this.saved) this.updateLoading();
  },
  beforeUnmount() {
    if (this.saved) libraryThumbs.release(this);
    this.tracking?.dispose();
  },
  watch: {
    src: {flush: 'post', handler() { this.updateLoading(); }},
    active() { if (this.saved) this.updateLoading(); },
    eager() { if (this.saved) this.updateLoading(); },
    retry() {
      if (this.failed) {
        this.failed = false;
        this.admitted = undefined;
        this.attempt += 1;
        this.tracking?.update(null);
        this.$nextTick(this.updateLoading);
      }
    },
  },
  methods: {
    updateLoading() {
      if (this.saved && !this.admitted) {
        libraryThumbs.request(this, this.active && (this.eager || this.near) && this.src && !this.failed);
      }
      if (!this.near || this.failed) return;
      const image = this.$refs.image;
      if (!this.src || !image) {
        this.tracking?.update(null);
        return;
      }
      if (image.complete && image.naturalWidth) {
        this.tracking?.update('ready');
        return;
      }
      // These native lazy images are inside Chromium's loading range once
      // they intersect the viewport or its immediate scroll margin.
      this.tracking?.update('pending');
    },
    settle(failed) {
      this.failed = failed;
      this.tracking?.update(failed ? 'failed' : 'ready');
    },
  },
};

const ThumbnailProgress = {
  template: `
    <div v-if="loading || failed" class="pv-image-progress">
      <div v-if="loading" class="pv-image-progress-loading">
        <div class="pv-image-progress-caption">
          <span role="status">画像を読み込んでいます</span>
          <span aria-live="off" data-testid="thumbnail-progress-count">（{{ done }} / {{ total }}）</span>
        </div>
        <div class="pv-image-progress-track" role="progressbar" aria-label="一覧の画像読み込み"
             :aria-valuenow="done" :aria-valuemax="total">
          <div :style="{transform: 'scaleX(' + done / total + ')'}"></div>
        </div>
      </div>
      <div v-if="failed" class="pv-image-progress-failed" aria-live="off">
        {{ failed }} 件失敗。画面に取得停止の表示がないか、通信状態を確認してください。
      </div>
    </div>
  `,
  data() {
    return {loading: false, done: 0, total: 0, failed: 0};
  },
  methods: {
    show(loading, done, total, failed) {
      this.loading = loading;
      this.done = done;
      this.total = total;
      this.failed = failed;
    },
  },
};

export default {
  components: { PvCardThumbnail: CardThumbnail, ThumbnailProgress },
  provide() {
    return {observeThumbnail: (...args) => this.observeThumbnail(...args)};
  },
  template: `
    <div ref="grid" :data-render-epoch="render_epoch"
         @load.capture="thumbnailSettled($event, false)" @error.capture="thumbnailSettled($event, true)">
      <Teleport v-if="progress_slot" defer :to="'#' + progress_slot">
        <thumbnail-progress ref="progress" />
      </Teleport>
      <template v-if="layout === 'library-author'">
        <div v-for="(card, index) in cards" :key="card.work_id" class="pv-card pv-library-author-card"
             :data-author-id="card.work_id" :data-representative-id="card.representative_id"
             @click="openCard(card)" @contextmenu="contextMenu($event, card)">
          <div class="pv-library-author-open" role="button" :tabindex="grid_active ? 0 : -1"
               :aria-label="card.title" aria-haspopup="menu" data-testid="library-author-open"
               :aria-disabled="!grid_active || undefined"
               @keydown="onKey($event, card)">
            <div class="pv-library-thumb-wrap">
              <pv-card-thumbnail :key="card.src" :src="imageSource(card.src)"
                                 :saved="card.saved_thumb" :first="index === 0 && card.saved_thumb"
                                 :active="grid_active && (index === 0 || !pendingCover)"
                                 :eager="index < columns * 3" :placeholder="library_placeholder" :retry="retry_epoch" />
            </div>
            <div class="pv-library-card-title" :title="card.title">{{ card.title }}</div>
            <div class="row pv-library-card-info" :title="card.work_count + '点 閲覧 ' + card.view_count + '回 ' + card.capacity">
              <div>{{ card.work_count }}点</div><div>閲覧 {{ card.view_count }}回</div><div>{{ card.capacity }}</div>
            </div>
            <div v-if="card.managed" class="pv-library-card-info" :title="card.managed" data-testid="library-managed-capacity">
              {{ card.managed }}
            </div>
            <div v-if="card.ai_match" class="pv-library-card-info" data-testid="library-ai-match">AI予測</div>
          </div>
          <q-btn icon="open_in_new" flat dense round class="pv-library-profile"
                 :href="grid_active ? card.profile : undefined" :target="card.profile ? '_blank' : undefined"
                 :rel="card.profile ? 'noopener noreferrer' : undefined" :disable="!grid_active || !card.profile"
                 aria-label="Pixivの作者ページを開く" data-testid="library-author-profile" @click.stop>
            <q-tooltip>{{ card.profile ? 'Pixivの作者ページを開く' : 'Pixivの作者IDを確認できません' }}</q-tooltip>
          </q-btn>
        </div>
      </template>
      <template v-else-if="layout === 'library-page'">
        <div v-for="(card, index) in cards" :key="card.work_id" class="pv-card pv-library-page-card"
             role="button" :tabindex="grid_active && !card.disabled ? 0 : -1"
             :aria-disabled="!grid_active || card.disabled || undefined"
             :aria-haspopup="card.menu?.length ? 'menu' : undefined"
             :data-work-id="card.artwork_id"
             :data-page-no="card.page_no" @click="openCard(card)" @keydown="onKey($event, card)"
             @contextmenu="contextMenu($event, card)">
          <pv-card-thumbnail :key="card.src" :src="imageSource(card.src)"
                             :saved="card.saved_thumb" :missing_label="card.missing_label"
                             :active="grid_active" :eager="index < columns * 3" :placeholder="library_placeholder" :retry="retry_epoch" />
          <div class="pv-library-card-title" :title="card.title">{{ card.title }}</div>
          <div class="pv-library-card-info" :title="card.partial_saved ? card.info : card.info + ' ／ ' + (card.downloaded ? '保存済み' : '未保存')">{{ card.info }}<template v-if="!card.partial_saved"> ／ {{ card.downloaded ? '保存済み' : '未保存' }}</template></div>
          <div v-if="card.count !== null" class="pv-library-card-info" :title="card.count" data-testid="library-page-bookmark-count">
            {{ card.count }}
          </div>
          <q-btn v-if="card.external" label="外部ビューアで開く" :disable="!grid_active" flat dense data-testid="library-external-open"
                 @click.stop="send(card, 'external')" @keydown.stop />
          <q-btn v-if="card.similar" label="似た絵を探す" :disable="!grid_active" flat dense data-testid="library-similar-open"
                 @click.stop="send(card, 'similar')" @keydown.stop />
          <q-tooltip v-if="card.disabled">この形式の表示は未接続です</q-tooltip>
        </div>
      </template>
      <template v-else-if="layout === 'bookmark'">
        <div v-for="(card, index) in cards" :key="card.work_id" class="pv-card pv-bookmark-card"
             :data-work-id="card.work_id" data-testid="bookmark-card" @contextmenu="contextMenu($event, card)">
          <div class="pv-library-thumb-wrap">
            <div class="pv-library-author-open" role="button"
                 :tabindex="grid_active && !card.disabled ? 0 : -1" :aria-disabled="!grid_active || card.disabled || undefined"
                 :aria-haspopup="card.menu.length ? 'menu' : undefined"
                 aria-label="作品を開く" data-testid="bookmark-open"
                 @mousedown.right="card.disabled && $event.preventDefault()"
                 @click="openCard(card)" @keydown="onKey($event, card)">
              <pv-card-thumbnail :key="card.src" :src="imageSource(card.src)" :missing="!card.src"
                                 :eager="index < columns * 3" :retry="retry_epoch" />
              <q-tooltip v-if="card.disabled">表示未対応の形式、または利用できる画像接続がありません</q-tooltip>
            </div>
            <div class="pv-bookmark-badge" :class="{'pv-bookmark-unsaved': !card.downloaded}"
                 :data-testid="card.downloaded ? 'bookmark-downloaded' : 'bookmark-unsaved'">{{ card.storage_label }}</div>
            <q-checkbox class="pv-bookmark-select" :model-value="card.checked"
                        aria-label="選択" data-testid="bookmark-select" :disable="!grid_active"
                        @update:model-value="value => send(card, 'select', render_epoch, value)" />
          </div>
          <div class="pv-card-title" :title="card.title">{{ card.title }}</div>
          <div class="pv-card-author" :title="card.author">{{ card.author }}</div>
          <template v-if="layout === 'history'">
            <div class="pv-card-author pv-history-facts" :title="card.facts">{{ card.facts }}</div>
            <div v-if="card.badge" data-testid="view-history-badge">{{ card.badge }}</div>
            <q-btn v-if="card.pixiv" data-testid="view-history-pixiv" label="Pixivで開く…" :href="grid_active ? card.pixiv : undefined"
                   target="_blank" rel="noopener noreferrer" flat dense no-caps @click.stop @keydown.stop />
          </template>
          <div v-if="card.actions?.length" class="row items-center no-wrap">
            <q-btn v-for="action in card.actions" :key="action.key" :icon="action.icon"
                   :aria-label="action.label" :data-testid="action.testid" :disable="!grid_active || !action.enabled"
                   flat dense round @click.stop="send(card, action.key)" @keydown.stop>
              <q-tooltip>{{ action.disabled_reason || action.label }}</q-tooltip>
            </q-btn>
          </div>
          <div v-if="card.count !== null" class="pv-library-card-info" :title="card.count" data-testid="bookmark-card-count">
            {{ card.count }}
          </div>
        </div>
      </template>
      <template v-else-if="layout === 'recommend'">
        <div v-for="(card, index) in cards" :key="card.key || card.work_id"
             class="pv-recommend-tile w-full min-w-0"
             :data-testid="'recommend-work-' + card.kind + '-' + card.work_id"
             @contextmenu="contextMenu($event, card)">
          <div class="pv-card pv-focus-ring w-full" role="button"
               :tabindex="grid_active && !card.disabled ? 0 : -1"
               :aria-disabled="!grid_active || card.disabled || undefined"
               :aria-label="card.disabled ? '表示できません: ' + card.title : '画集ビューアで開く: ' + card.title"
               :aria-haspopup="card.menu?.length ? 'menu' : undefined"
               :data-testid="'recommend-open-' + card.kind + '-' + card.work_id"
               @click="openCard(card)" @keydown="onKey($event, card)">
            <pv-card-thumbnail :key="card.src" :src="imageSource(card.src)" :missing="!card.src"
                               :data-testid="card.src ? 'recommend-thumb-' + card.kind + '-' + card.work_id : undefined"
                               :overlay="card.visual_src?.startsWith('data:image/png;base64,') ? card.visual_src : null"
                               :hide_original="card.hide_original"
                               :missing_label="card.missing_label" missing_icon="image_not_supported"
                               :retry="retry_epoch" />
            <div class="pv-card-meta">
              <div class="pv-card-title" :title="card.title">{{ card.title }}</div>
              <div class="pv-card-author" :title="card.author">{{ card.author }}</div>
              <div v-if="card.disabled" class="pv-subtitle"
                   :data-testid="'recommend-unavailable-' + card.work_id">⚠ 表示できません</div>
            </div>
          </div>
          <div class="pv-recommend-menu-anchor" style="position:absolute;top:4px;right:4px;z-index:1">
            <q-btn icon="more_vert" flat dense round class="pv-hit28 pv-focus-ring pv-recommend-menu-trigger"
                   aria-haspopup="menu" :aria-expanded="String(recommendMenuExpanded(card))"
                   :aria-label="'「' + card.title + '」の操作'" :data-testid="card.menu_id + '-open'"
                   :disable="!grid_active || !card.menu?.length" @click.stop="contextMenu($event, card)" />
          </div>
        </div>
      </template>
      <template v-else>
      <div v-for="(card, index) in cards" :key="card.work_id" class="pv-card"
           :data-work-id="card.work_id" :data-testid="layout === 'history' ? 'view-history-row' : undefined"
           :role="card.src || card.open_without_image ? 'button' : undefined"
           :tabindex="card.src || card.open_without_image ? (grid_active ? 0 : -1) : undefined"
           :aria-disabled="(card.src || card.open_without_image) && !grid_active || undefined"
           :aria-haspopup="card.menu?.length ? 'menu' : undefined"
           @click="openCard(card)" @keydown="onKey($event, card)"
           @contextmenu="contextMenu($event, card)">
        <div v-if="card.heart" class="row items-center no-wrap gap-1 pv-card-head">
          <div class="pv-card-rank">{{ card.rank }}</div>
          <q-icon name="favorite" size="12px" class="pv-card-heart" aria-label="好みのタグを含む作品"
                  :data-testid="'ranking-heart-' + card.work_id" />
        </div>
        <div v-else-if="card.rank" class="pv-card-rank">{{ card.rank }}</div>
        <pv-card-thumbnail :key="card.src" :missing="!card.src"
                           :src="deferredSiblingIds?.has(card.work_id) ? undefined : imageSource(card.src)"
                           :eager="layout !== &quot;history&quot; && index < columns * 3" :first="layout !== &quot;history&quot; && index === 0" :retry="retry_epoch" />
        <div class="pv-card-meta">
          <div class="pv-card-title" :title="card.title">{{ card.title }}</div>
          <div class="pv-card-author" :title="card.author">{{ card.author }}</div>
          <template v-if="layout === 'history'">
            <div class="pv-card-author pv-history-facts" :title="card.facts">{{ card.facts }}</div>
            <div v-if="card.badge" data-testid="view-history-badge">{{ card.badge }}</div>
            <q-btn v-if="card.pixiv" data-testid="view-history-pixiv" label="Pixivで開く…" :href="grid_active ? card.pixiv : undefined"
                   target="_blank" rel="noopener noreferrer" flat dense no-caps @click.stop @keydown.stop />
          </template>
          <div v-if="card.actions?.length" class="row items-center no-wrap">
            <q-btn v-for="action in card.actions" :key="action.key" :icon="action.icon"
                   :aria-label="action.label" :data-testid="action.testid" :disable="!grid_active || !action.enabled"
                   flat dense round @click.stop="send(card, action.key)" @keydown.stop>
              <q-tooltip>{{ action.disabled_reason || action.label }}</q-tooltip>
            </q-btn>
          </div>
        </div>
      </div>
      </template>
      <div class="pv-more-anchor" style="display:contents"></div>
      <span v-for="session in menuSession ? [menuSession] : []" :key="session.sequence"
            class="pv-card-menu-anchor" :style="{left: session.x + 'px', top: session.y + 'px'}">
        <q-menu ref="menu" no-parent-event no-refocus anchor="top left" self="top left" role="menu" class="pv-card-context-menu"
                :id="session.focusId" :data-testid="session.card.menu_id"
                @before-show="onMenuBeforeShow(session)" @hide="onMenuHide(session)">
          <q-item v-for="entry in session.card.menu" :key="entry.key" clickable
                  :data-testid="entry.testid" :disable="!menuEntryEnabled(entry, session) || !grid_active" role="menuitem"
                  :title="!menuEntryEnabled(entry, session) ? (menuEntryState(entry, session)?.disabled_reason || entry.disabled_reason) : undefined"
                  :data-disabled-reason="!menuEntryEnabled(entry, session) ? (menuEntryState(entry, session)?.disabled_reason || entry.disabled_reason) : undefined"
                  :href="entry.enabled && grid_active && session.epoch === render_epoch ? entry.href : undefined"
                  :target="entry.href ? '_blank' : undefined" :rel="entry.href ? 'noopener noreferrer' : undefined"
                  @click="menuAction($event, entry, session)">
            <q-icon v-if="menuEntryState(entry, session)?.icon || entry.icon" :name="menuEntryState(entry, session)?.icon || entry.icon" class="pv-menu-icon" aria-hidden="true" />
            <span v-else class="pv-menu-icon" aria-hidden="true"></span>
            <q-item-section>
              <q-item-label>{{ menuEntryState(entry, session)?.label || entry.label }}</q-item-label>
              <q-item-label v-if="!menuEntryEnabled(entry, session) && (menuEntryState(entry, session)?.disabled_reason || entry.disabled_reason)" caption>{{ menuEntryState(entry, session)?.disabled_reason || entry.disabled_reason }}</q-item-label>
            </q-item-section>
          </q-item>
        </q-menu>
      </span>
    </div>
  `,
  props: {
    cards: {type: Array, default: () => []},
    layout: String,
    library_placeholder: String,
    grid_active: Boolean,
    render_epoch: Number,
    retry_epoch: Number,
    recommend_menu_state: Object,
    progress_slot: String,
  },
  emits: ['card-action'],
  data() {
    return {columns: 6, resizeObserver: null, menuSession: null, menuSequence: 0,
            ready: window.path_prefix !== undefined, deferredSiblingIds: null, coverPriorityDone: false};
  },
  computed: {
    pendingCover() {
      if (this.layout !== 'library-author' || this.coverPriorityDone || !this.grid_active || !this.ready) return null;
      const first = this.cards[0];
      return first?.saved_thumb ? this.imageSource(first.src) : null;
    },
  },
  watch: {
    pendingCover: {
      immediate: true,
      handler(src) {
        clearTimeout(this.coverTimer);
        // Give the first saved cover a head start on the shared archive checks.
        // A stalled request must not hold the rest of the grid indefinitely.
        if (src) this.coverTimer = setTimeout(() => { this.coverPriorityDone = true; }, 200);
      },
    },
    cards(cards, previous) {
      this.deferredSiblingIds = null;
      const first = cards[0];
      if (this.layout || !previous.length || !first?.src ||
          (previous[0].work_id === first.work_id && previous[0].src === first.src)) return;
      const previousSources = new Map(previous.map(card => [card.work_id, card.src]));
      if (previousSources.get(first.work_id) === first.src) return;
      // Mount the new first image before its new siblings. Reused images keep
      // their sources even when Vue moves their cards during the keyed update.
      this.deferredSiblingIds = new Set(cards.slice(1)
        .filter(card => card.src && previousSources.get(card.work_id) !== card.src)
        .map(card => card.work_id));
      this.$nextTick(() => {
        if (this.cards === cards) this.deferredSiblingIds = null;
      });
    },
    render_epoch() {
      this.menuSession = null;
      libraryThumbs.leave(this);
    },
    grid_active(active) {
      if (!active) {
        this.menuSession = null;
        libraryThumbs.leave(this);
      }
      this.queueImageFeedback();
    },
  },
  mounted() {
    // NiceGUI initializes path_prefix in the parent app's mounted hook.
    if (!this.ready) this.$nextTick(() => { this.ready = true; });
    this.resizeObserver = new ResizeObserver(() => {
      const tracks = getComputedStyle(this.$refs.grid).gridTemplateColumns;
      if (tracks && tracks !== 'none') this.columns = tracks.trim().split(/\s+/).length;
    });
    this.resizeObserver.observe(this.$refs.grid);
  },
  beforeUnmount() {
    this.stopping = true;
    libraryThumbs.leave(this);
    this.resizeObserver.disconnect();
    this.thumbnailObserver?.disconnect();
    cancelAnimationFrame(this.feedbackFrame);
    clearTimeout(this.feedbackTimer);
    clearTimeout(this.coverTimer);
  },
  methods: {
    thumbnailSettled(event, failed) {
      this.thumbnails?.get(event.target.parentElement)?.settle(failed);
      if (this.pendingCover && event.target === this.$refs.grid.querySelector('img')) {
        this.coverPriorityDone = true;
      }
    },
    observeThumbnail(element, onNear, reveal, settle) {
      if (!this.thumbnailObserver) {
        this.thumbnails = new Map();
        this.nearbyThumbnails = new Set();
        this.failedThumbnails = new Set();
        const range = '180px 0px';
        const options = 'scrollMargin' in IntersectionObserver.prototype
          ? {scrollMargin: range}
          : {root: element.closest('.pv-gallery-scroll'), rootMargin: range};
        this.thumbnailObserver = new IntersectionObserver(entries => {
          for (const entry of entries) {
            const thumbnail = this.thumbnails.get(entry.target);
            if (!thumbnail || thumbnail.near === entry.isIntersecting) continue;
            thumbnail.near = entry.isIntersecting;
            if (thumbnail.near) {
              this.nearbyThumbnails.add(thumbnail);
              thumbnail.onNear(true);
            } else {
              this.nearbyThumbnails.delete(thumbnail);
              thumbnail.onNear(false);
              if (thumbnail.loading) {
                thumbnail.loading = false;
                thumbnail.reveal(false);
              }
            }
            this.queueImageFeedback();
          }
        }, options);
      }
      const thumbnail = {near: false, state: null, started: 0, loading: false, onNear, reveal, settle};
      this.thumbnails.set(element, thumbnail);
      this.thumbnailObserver.observe(element);
      return {
        update: state => {
          const previous = thumbnail.state;
          if (previous === state) return;
          thumbnail.state = state;
          if (state === 'pending') thumbnail.started = performance.now();
          if (thumbnail.loading && state !== 'pending') {
            thumbnail.loading = false;
            reveal(false);
          }
          if (state === 'failed') this.failedThumbnails.add(thumbnail);
          else if (previous === 'failed') this.failedThumbnails.delete(thumbnail);
          if (thumbnail.near || state === 'failed' || previous === 'failed'
              || this.historyProgressPending?.has(thumbnail)) this.queueImageFeedback();
        },
        dispose: () => {
          this.thumbnailObserver.unobserve(element);
          this.thumbnails.delete(element);
          this.nearbyThumbnails.delete(thumbnail);
          this.failedThumbnails.delete(thumbnail);
          this.historyProgressPending?.delete(thumbnail);
          this.queueImageFeedback();
        },
      };
    },
    queueImageFeedback() {
      if (this.feedbackFrame || this.stopping) return;
      this.feedbackFrame = requestAnimationFrame(() => {
        this.feedbackFrame = null;
        this.updateImageFeedback();
      });
    },
    updateImageFeedback() {
      clearTimeout(this.feedbackTimer);
      if (!this.nearbyThumbnails) return;
      const now = performance.now();
      let pending = 0, done = 0, oldest = Infinity, next = Infinity;
      for (const thumbnail of this.nearbyThumbnails) {
        if (thumbnail.state === 'pending') {
          pending += 1;
          oldest = Math.min(oldest, thumbnail.started);
          const revealIn = thumbnail.started + 150 - now;
          if (revealIn > 0) next = Math.min(next, revealIn);
          else if (!thumbnail.loading) {
            thumbnail.loading = true;
            thumbnail.reveal(true);
          }
        } else if (thumbnail.state) {
          done += 1;
        }
      }
      const progress = this.$refs.progress;
      if (progress) {
        // In history the in-flow footer can shrink the observed scrollport.
        // Keep an already shown load episode alive until its pending cards
        // settle, even if this shrink moves them out of the nearby set.
        // The image observer, admission, and per-card indicators stay unchanged.
        let historyPending;
        if (this.layout === 'history') {
          historyPending = this.historyProgressPending ??= new Set();
          const scrollTop = this.$refs.grid.closest('.pv-tone-b-history-list')?.scrollTop;
          if (!progress.loading || this.historyProgressScrollTop !== scrollTop) historyPending.clear();
          this.historyProgressScrollTop = scrollTop;
          for (const thumbnail of historyPending) {
            if (thumbnail.state !== 'pending') historyPending.delete(thumbnail);
            else if (!this.nearbyThumbnails.has(thumbnail)) pending += 1;
          }
        }
        const delay = oldest + 1000 - now;
        const loading = this.grid_active && pending > 0 && (progress.loading || delay <= 0);
        if (historyPending) {
          if (!loading) historyPending.clear();
          else for (const thumbnail of this.nearbyThumbnails) {
            if (thumbnail.state === 'pending') historyPending.add(thumbnail);
          }
        }
        if (this.grid_active && pending && !loading) next = Math.min(next, delay);
        if (loading !== progress.loading) this.$refs.grid.setAttribute('aria-busy', String(loading));
        const failed = this.grid_active ? this.failedThumbnails.size : 0;
        progress.show(loading, done, pending + done, failed);
      }
      if (Number.isFinite(next)) {
        this.feedbackTimer = setTimeout(() => this.queueImageFeedback(), Math.ceil(next));
      }
    },
    imageSource(src) {
      if (!this.ready) return undefined;
      if (src?.startsWith('/media/')) return (window.path_prefix || '') + src;
      return src?.startsWith('data:image/') ? src : null;
    },
    send(card, action, epoch = this.render_epoch, value) {
      if (this.grid_active) {
        const args = {work_id: card?.work_id ?? null, action, epoch, value};
        if (this.layout === 'recommend') args.card_key = card?.key ?? null;
        this.$emit('card-action', args);
      }
    },
    openCard(card) {
      if (!card.disabled && (card.src || card.open_without_image || this.layout === 'bookmark')) {
        if (this.grid_active && this.layout === 'library-page') libraryThumbs.opening(this);
        this.send(card, 'open');
      }
    },
    onKey(event, card) {
      if (event.isComposing) return;
      if (event.repeat) {
        if (event.key === ' ') event.preventDefault();
        return;
      }
      if (event.key === 'ContextMenu' || (event.shiftKey && event.key === 'F10')) {
        const bounds = event.currentTarget.getBoundingClientRect();
        this.contextMenu(event, card, bounds.left, bounds.bottom);
      } else if (event.key === 'Enter' || event.key === ' ') {
        event.preventDefault();
        event.stopPropagation();
        this.openCard(card);
      }
    },
    recommendMenuExpanded(card) {
      const session = this.menuSession;
      // A props update can replace the card object without replacing its menu session.
      return this.grid_active && !!session && session.epoch === this.render_epoch &&
             !!card.key && card.key === session.card.key &&
             !!card.menu_id && card.menu_id === session.card.menu_id &&
             card.work_id === session.card.work_id;
    },
    async contextMenu(event, card, x = event.clientX, y = event.clientY) {
      if (!this.grid_active || !card.menu?.length) return;
      event.preventDefault();
      event.stopPropagation();
      const trigger = this.layout === 'recommend' ? event.target?.closest?.('.pv-recommend-menu-trigger') : null;
      const target = trigger || (this.layout === 'recommend' && event.currentTarget.querySelector('.pv-card[role=button]')) ||
                     event.currentTarget.querySelector('[data-testid=library-author-open], [data-testid=bookmark-open]') ||
                     event.currentTarget;
      const previous = document.activeElement;
      const previousOpener = this.menuSession && previous?.closest('.q-menu')
        ? this.menuSession.opener : previous;
      const opener = target.tabIndex >= 0 ? target :
        (previousOpener !== target && previousOpener?.isConnected ? previousOpener : null);
      if (!opener && previous === target) target.blur();
      opener?.focus({preventScroll: true});
      const sequence = ++this.menuSequence;
      const epoch = this.render_epoch;
      const focusId = this.$el.id + '-card-menu-' + sequence;
      if (this.layout === 'recommend' && opener) opener.id = this.$el.id + '-recommend-origin-' + sequence;
      this.menuSession = {sequence, epoch, card, opener, x, y, focusId};
      if (this.layout === 'recommend') this.send(card, 'menu-open', epoch, sequence);
      await this.$nextTick();
      if (this.menuSession?.sequence === sequence && epoch === this.render_epoch && this.grid_active) {
        this.$refs.menu?.[0]?.show();
      }
    },
    onMenuBeforeShow(session) {
      window.pvFocus.focusOnOpen(() => {
        if (this.menuSession?.sequence !== session.sequence || !this.grid_active ||
            session.epoch !== this.render_epoch) return null;
        const menu = document.getElementById(session.focusId);
        // Expose the opener before portal removal for every card layout.
        if (menu) {
          menu.dataset.pvFocusRegion = 'true';
          menu.pvFocusOrigin = session.opener;
        }
        return menu;
      }, {trackDialogOrigin: false});
    },
    hideMenu() {
      const menu = this.$refs.menu?.[0];
      if (menu?.$el && this.menuSession) menu.hide();
      else this.menuSession = null;
    },
    menuEntryState(entry, session) {
      if (this.layout !== 'recommend' || !['bookmark', 'follow'].includes(entry.key)) return null;
      const state = this.recommend_menu_state;
      if (!state || state.work_id !== session.card.work_id || state.epoch !== session.epoch ||
          state.sequence !== session.sequence) return {enabled: false};
      return state[entry.key] || {enabled: false};
    },
    menuEntryEnabled(entry, session) {
      const state = this.menuEntryState(entry, session);
      return state === null ? !!entry.enabled : !!state.enabled;
    },
    menuAction(event, entry, session) {
      if (!this.menuEntryEnabled(entry, session) || session.sequence !== this.menuSession?.sequence ||
          session.epoch !== this.render_epoch || !this.grid_active) {
        event.preventDefault();
        return;
      }
      const state = this.menuEntryState(entry, session);
      const value = this.layout === 'recommend' ? {sequence: session.sequence, token: state?.token,
                                                     origin: session.opener?.id} : undefined;
      if (!entry.href) this.send(session.card, entry.key, session.epoch, value);
      this.hideMenu();
    },
    onMenuHide(session) {
      if (session.sequence !== this.menuSession?.sequence) return;
      if (this.layout === 'recommend') this.send(session.card, 'menu-close', session.epoch, session.sequence);
      if (this.grid_active && session.epoch === this.render_epoch &&
          (document.activeElement === document.body || document.activeElement === session.opener)) {
        window.pvFocus.focusVisible(session.opener);
      }
      this.menuSession = null;
    },
  },
};

// Keep native eager/lazy loading and browser concurrency. Only withhold new
// library stills during foreground requests, never abort or reissue an image.
const libraryThumbs = (() => {
  const waiting = new Set();
  let opening = null;
  let timer = 0;
  const viewer = new MutationObserver(schedule);
  let draining = false;

  function drain() {
    draining = false;
    viewer.disconnect();
    if (!opening && !waiting.size) return;
    const nodes = document.querySelectorAll('[data-testid="library-viewer"],[data-testid="library-viewer-image"]');
    const busy = Array.from(nodes).some(node =>
      node.dataset.viewerPending === 'true' || node.getAttribute('aria-busy') === 'true');
    if (busy) clearOpening();
    if (busy || opening) {
      // An error, Escape, or detaching the viewer must all free held work.
      viewer.observe(document.documentElement, {
        childList: true, subtree: true, attributeFilter: ['data-viewer-pending', 'aria-busy'],
      });
      return;
    }
    for (const job of waiting) {
      if (job.active && job.src && !job.admitted && !job.failed) job.admitted = job.src;
    }
    waiting.clear();
  }

  function schedule() {
    // Vue can retire several nodes in one patch. Never admit a stale sibling.
    if (!draining) {
      draining = true;
      queueMicrotask(drain);
    }
  }

  function clearOpening() {
    opening = null;
    clearTimeout(timer);
  }

  return {
    request(job, eligible) {
      if (eligible) waiting.add(job);
      else waiting.delete(job);
      schedule();
    },
    release(job) {
      waiting.delete(job);
      if (!waiting.size) schedule();
    },
    opening(grid) {
      // Bridge the click until the viewer reports its own activity. A stale
      // or rejected click never creates a viewer, so bound this bridge only.
      clearOpening();
      opening = grid;
      timer = setTimeout(() => { clearOpening(); schedule(); }, 1500);
      schedule();
    },
    leave(grid) {
      if (opening === grid) {
        clearOpening();
        schedule();
      }
    },
  };
})();
