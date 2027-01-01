const MiB = 1024 * 1024;
const localReservations = new Map();
const reservedBytes = () => [...localReservations.values()].reduce((sum, value) => sum + value, 0);
let localDecode;

const LoadingStatus = {
  props: {elapsed: Number, page: Number},
  template: `
    <div class="pv-image-loading-status">
      <div role="status">
        <span ref="ring" class="pv-image-ring" style="animation:none" aria-hidden="true"></span>
        <span>{{ page ? 'ページ ' + page + ' を読み込み中…' : '画像を読み込んでいます' }}</span>
      </div>
      <span v-if="elapsed" class="pv-image-loading-elapsed" aria-live="off">
        時間がかかっています（{{ elapsed }} 秒）
      </span>
    </div>
  `,
  mounted() {
    const ring = this.$refs.ring;
    this.ringAlive = true;
    this.ringAnimation = null;
    this.ringMotion = window.matchMedia('(prefers-reduced-motion: reduce)');
    this.retireRingAnimation = () => {
      if (!this.ringAnimation) return;
      this.ringAnimation.effect?.updateTiming({iterations: 0});
      this.ringAnimation.cancel();
      this.ringAnimation = null;
    };
    this.syncRingAnimation = () => {
      if (!this.ringAlive) return;
      if (this.ringMotion.matches || document.hidden || !ring.isConnected || !ring.checkVisibility()) {
        this.retireRingAnimation();
      } else if (!this.ringAnimation) {
        this.ringAnimation = ring.animate(
          [{transform: 'rotate(0turn)'}, {transform: 'rotate(1turn)'}],
          {duration: 1200, iterations: Infinity, easing: 'linear'},
        );
      }
    };
    this.ringObserver = new ResizeObserver(this.syncRingAnimation);
    this.ringObserver.observe(ring);
    this.ringMotion.addEventListener('change', this.syncRingAnimation);
    document.addEventListener('visibilitychange', this.syncRingAnimation);
    this.syncRingAnimation();
  },
  beforeUnmount() {
    this.ringAlive = false;
    this.ringObserver.disconnect();
    this.ringMotion.removeEventListener('change', this.syncRingAnimation);
    document.removeEventListener('visibilitychange', this.syncRingAnimation);
    this.retireRingAnimation();
  },
};

export default {
  components: {LoadingStatus},
  inheritAttrs: false,
  template: `
    <div v-bind="$attrs" :aria-busy="state === 'loading' || pairState === 'loading' ? 'true' : 'false'"
         :data-pv-spread="showPair ? 'true' : null" :data-pv-binding="spread_rtl ? 'right' : 'left'"
         style="position:relative; overflow:hidden; display:flex; align-items:center; justify-content:center;">
      <div v-if="state === 'empty' && spread_enabled" role="status">表示できるページがありません</div>
      <svg v-if="state === 'empty' && !spread_enabled" role="img" aria-label="画像未表示"
           data-testid="viewer-image-placeholder" viewBox="0 0 24 24" width="48" height="48"
           style="fill:currentColor;opacity:.55;flex-shrink:0;transform:translateY(-56px)" focusable="false">
        <path d="M21 19V5c0-1.1-.9-2-2-2H5c-1.1 0-2 .9-2 2v14c0 1.1.9 2 2 2h14c1.1 0 2-.9 2-2zM5 5h14v14H5V5zm8.5 6.5-3 3.51-2-2.5L6 17h12l-4.5-5.5z" />
      </svg>
      <img :fetchpriority="frame.speculative ? 'low' : (auto_reveal && frame.id !== preloadFrame?.id ? 'high' : 'auto')" v-for="frame in renderedFrames" :key="frame.id" :ref="node => setFrameRef(frame.id, node)"
           :src="frame.url" :alt="displayed(frame) ? (showPair ? 'ページ ' + pageOf(frame) : (alt || '')) : ''"
           :aria-hidden="!displayed(frame)" :data-pv-displayed="displayed(frame) ? 'true' : 'false'"
           :data-pv-page="displayed(frame) && main_page ? pageOf(frame) : null"
           :data-pv-selected="showPair && displayed(frame) && pageOf(frame) === action_page ? 'true' : null"
           @click="selectPane(frame, $event)"
           :style="{display:'block', maxWidth:'100%', maxHeight:'100%', width:'auto', height:'auto',
                    objectFit:'contain', position:displayed(frame) ? 'static' : 'absolute',
                    order:showPair ? paneOrder(pageOf(frame)) : 0,
                    visibility:displayed(frame) ? 'visible' : 'hidden',
                    pointerEvents:displayed(frame) ? 'auto' : 'none'}" />
      <div v-if="showPair && pairState !== 'ready'" class="pv-spread-pane-status" role="status"
           :style="{order:paneOrder(pair_page)}">
        {{ pairState === 'failed' ? 'ページ ' + pair_page + ' を表示できません' : 'ページ ' + pair_page + ' を読み込み中…' }}
      </div>
      <loading-status v-if="state === 'loading'" :elapsed="elapsed" :page="pair_page ? main_page : 0"
                      :class="{'pv-image-loading-retained': displayVersion}" />
      <div v-if="state === 'failed'" role="status" class="pv-image-failed">画像を取得できませんでした</div>
      <Teleport v-if="floatingTarget && state === 'loading'" :to="floatingTarget">
        <div :id="viewerOverlay.id + '-loading'" ref="loadingDialog" class="pv-image-loading-float"
             role="dialog" aria-modal="true" aria-label="画集ビューアの読み込み"
             data-pv-focus-region data-pv-focus-after-update @pointerdown.self.prevent>
          <loading-status :elapsed="elapsed" :page="pair_page ? main_page : 0" />
          <q-btn flat round dense icon="close" aria-label="閉じる" class="pv-image-loading-close pv-hit28"
                 data-testid="viewer-loading-close" @click="cancelPendingViewer" />
        </div>
      </Teleport>
    </div>
  `,
  props: {
    src: { type: String, default: '' },
    event_source: { type: String, default: '' },
    request_id: { type: Number, default: 0 },
    alt: { type: String, default: '' },
    retain_previous: { type: Boolean, default: false },
    preload_src: { type: String, default: '' },
    alternate_preload_src: { type: String, default: '' },
    alternate_preload_step: { type: Number, default: 0 },
    use_preload: { type: Boolean, default: false },
    local_preload: { type: Boolean, default: false },
    local_preload_sources: { type: Array, default: () => [] },
    park_decoded: { type: Boolean, default: false },
    auto_reveal: { type: Boolean, default: false },
    awaiting_source: { type: Boolean, default: false },
    spread_enabled: {type:Boolean, default:false},
    spread_rtl: {type:Boolean, default:true},
    main_page: {type:Number, default:0},
    pair_page: {type:Number, default:0},
    pair_src: {type:String, default:''},
    pair_unavailable: {type:Boolean, default:false},
    action_page: {type:Number, default:0},
  },
  data() {
    return { frames: [], imageNodes: new Map(), displayVersion: 0, version: 0,
             preloadFrame: null, localFrames: [], preloadSerial: 0, state: 'empty', elapsed: 0, floatingTarget: null,
             pairFrame: null, pairState: '', mainWide: false };
  },
  computed: {
    verificationRequest() {
      return [this.src, this.request_id, this.retain_previous, this.awaiting_source];
    },
    preloadRequest() {
      return [this.preload_src, this.alternate_preload_src, this.alternate_preload_step, this.request_id,
              this.local_preload_sources];
    },
    renderedFrames() {
      const frames = this.pairFrame && this.pair_page < this.main_page
        ? [this.pairFrame, ...this.frames] : [...this.frames, ...(this.pairFrame ? [this.pairFrame] : [])];
      return [...frames, ...this.localFrames, ...(this.preloadFrame ? [this.preloadFrame] : [])];
    },
    showPair() {
      return this.spread_enabled && this.pair_page && this.state === 'ready' && !this.mainWide &&
        this.pairState !== 'wide';
    },
    pairRequest() {
      return [this.pair_src, this.pair_page, this.pair_unavailable];
    },
  },
  watch: {
    // Vue applies these props together for one source update. Verify that update once.
    verificationRequest() { this.verify(); },
    state: { flush: 'post', handler() { this.focusPendingViewer(); } },
    preloadRequest: { flush: 'post', handler() { this.preload(); } },
    pairRequest: { flush: 'post', handler() { this.syncPair(); } },
    spread_enabled: {flush:'post', handler(enabled) {
      if (!enabled || this.state !== 'ready') return;
      const image = this.imageNodes.get(this.displayVersion);
      if (image) this.reportSpread(this.event_source || this.src, this.mainWide ? 'wide' : 'ready', image);
    }},
  },
  mounted() {
    this.viewerOverlay = this.$el.closest('.pv-viewer-overlay');
    if (this.auto_reveal) this.floatingTarget = this.viewerOverlay?.parentElement;
    this.viewerOverlay?.addEventListener('pointerover', this.preloadForNavigation, true);
    this.viewerOverlay?.addEventListener('keydown', this.preloadForNavigation, true);
    this.viewerOverlay?.addEventListener('click', this.preloadForNavigation, true);
    this.verify();
    this.preload();
  },
  beforeUnmount() {
    this.viewerOverlay?.removeEventListener('pointerover', this.preloadForNavigation, true);
    this.viewerOverlay?.removeEventListener('keydown', this.preloadForNavigation, true);
    this.viewerOverlay?.removeEventListener('click', this.preloadForNavigation, true);
    this.version += 1;
    clearTimeout(this.elapsedTimer);
    this.frames = [];
    this.pairFrame = null;
    this.retireParkedFrame();
    this.preloadFrame = null;
    this.retireLocalFrames();
    this.imageNodes.clear();
  },
  methods: {
    displayed(frame) {
      return frame.id === this.displayVersion ||
        Boolean(this.showPair && this.pairState === 'ready' && frame.id === this.pairFrame?.id);
    },
    pageOf(frame) {
      return frame.id === this.pairFrame?.id ? this.pair_page : this.main_page;
    },
    paneOrder(page) {
      return this.spread_rtl ? -page : page;
    },
    selectPane(frame, event) {
      if (!this.showPair || !this.displayed(frame)) return;
      event.stopPropagation();
      this.$emit('spread-select', {owner:this.request_id, page:this.pageOf(frame)});
    },
    reportSpread(source, status, image) {
      const size = image ? [image.naturalWidth, image.naturalHeight] : null;
      this.$emit('spread-result', {owner:this.request_id, source, status, size});
    },
    async checkedPreload(frame) {
      const image = frame.ready ? this.imageNodes.get(frame.id) : await frame.decoded;
      const url = new URL(frame.url, document.baseURI);
      if (url.searchParams.has('shelf_media')) {
        const proof = await fetch(url.href, {method:'HEAD', cache:'no-store', credentials:'same-origin'});
        if (!proof.ok) throw new Error('saved preload is no longer available');
      }
      return image;
    },
    async syncPair() {
      if (this.state !== 'ready' || this.mainWide || !this.pair_page || this.pair_unavailable) {
        this.pairExpected = '';
        if (this.state !== 'loading' || !this.pair_page) this.pairFrame = null;
        this.pairState = this.pair_unavailable ? 'failed' : '';
        return;
      }
      const source = this.pair_src;
      const owner = this.version;
      if (!source || (this.pairExpected === source && this.pairOwner === owner)) return;
      this.pairExpected = source;
      this.pairOwner = owner;
      this.pairState = 'loading';
      this.retireLocalFrames();
      const current = () => owner === this.version && source === this.pair_src;
      let frame = this.pairFrame;
      let image;
      try {
        if (frame?.ready && frame.url.split('#', 1)[0].replace(/&verified_view=1$/, '') ===
            this.imageUrl(source).split('#', 1)[0]) {
          try {
            image = await this.checkedPreload(frame);
          } catch (_) { /* Foreground may still use its normal URL. */ }
        }
        if (!current()) return;
        if (image && (image !== this.imageNodes.get(frame.id) || !this.resourceMatches(image, frame.url) ||
                      !image.complete || !image.naturalWidth || !image.naturalHeight)) image = null;
        if (!image) {
          frame = {id: --this.preloadSerial, url:this.imageUrl(source)};
          this.pairFrame = frame;
          image = await this.decodeFrame(frame);
        }
        if (!current()) return;
        if (image.naturalWidth / image.naturalHeight >= 1.20) {
          this.pairState = 'wide';
          this.pairFrame = null;
        } else {
          this.pairState = 'ready';
        }
      } catch (_) {
        if (!current()) return;
        this.pairState = 'failed';
        this.pairFrame = null;
      }
      await this.$nextTick();
      await new Promise(resolve => requestAnimationFrame(resolve));
      if (current()) {
        this.reportSpread(source, this.pairState, image);
        this.scheduleLocalPreload();
      }
    },
    focusPendingViewer() {
      const overlay = this.viewerOverlay;
      const dialog = this.$refs.loadingDialog;
      if (!dialog?.getClientRects().length || overlay.dataset.viewerPending !== 'true' ||
          !overlay.classList.contains('hidden')) return;
      overlay.pvFocusOrigin ??= document.activeElement;
      dialog.querySelector('button')?.focus({preventScroll:true});
    },
    cancelPendingViewer() {
      this.viewerOverlay.dispatchEvent(new KeyboardEvent('keydown', {key:'Escape', cancelable:true}));
    },
    startLoading() {
      this.state = 'loading';
      this.elapsed = 0;
      const started = performance.now();
      const tick = () => {
        this.elapsed = Math.floor((performance.now() - started) / 1000);
        this.elapsedTimer = setTimeout(tick, 1000);
      };
      this.elapsedTimer = setTimeout(tick, 8001);
    },
    setFrameRef(id, node) {
      if (node) this.imageNodes.set(id, node);
      else this.imageNodes.delete(id);
    },
    imageUrl(source) {
      return (source.startsWith('/') ? (window.path_prefix || '') : '') + source;
    },
    resourceMatches(image, url) {
      const actualResource = new URL(image.currentSrc || image.src, document.baseURI);
      const expectedResource = new URL(url, document.baseURI);
      actualResource.hash = '';
      expectedResource.hash = '';
      return actualResource.href === expectedResource.href;
    },
    preloadForNavigation(event) {
      // Input can precede the server's neighbor URLs or the current frame's decode.
      // Keep intent on this request so late cache admission selects the right neighbor.
      if (!this.src || this.state === 'failed') return;
      let step;
      if (event.type === 'keydown') {
        if (event.shiftKey || event.ctrlKey || event.altKey || event.metaKey || event.isComposing ||
            event.target?.closest?.('input, textarea, select, [contenteditable="true"]')) return;
        step = {ArrowLeft: -1, ArrowRight: 1}[event.key];
      } else {
        const button = event.target.closest('.pv-viewer-page-prev, .pv-viewer-page-next');
        if (!button || button.matches(':disabled, .disabled, [aria-disabled="true"]')) return;
        step = button.matches('.pv-viewer-page-prev') ? -1 : 1;
      }
      if (!step) return;
      if (this.local_preload) {
        // Keep completed hits while the next foreground selection is issued.
        if (event.type !== 'pointerover') this.retireLocalFrames(this.localFrames.filter(frame => frame.ready));
        return;
      }
      if (event.type === 'click') return;
      this.navigationHint = {owner: this.request_id, step};
      if (this.alternate_preload_step) this.preload();
    },
    async decodeFrame(frame) {
      await this.$nextTick();
      const image = this.imageNodes.get(frame.id);
      if (!image) throw new Error('candidate image was not mounted');
      await image.decode();
      if (image !== this.imageNodes.get(frame.id) || image.getAttribute('src') !== frame.url ||
          !image.complete || !image.naturalWidth || !image.naturalHeight ||
          !this.resourceMatches(image, frame.url)) {
        throw new Error('candidate image changed before verification');
      }
      return image;
    },
    async preload() {
      if (this.local_preload) {
        this.retireLocalFrames(this.localFrames.filter(frame =>
          frame.ready && this.local_preload_sources.some(source => this.imageUrl(source) === frame.url)));
        this.scheduleLocalPreload();
        return;
      }
      // While the shelf viewer is closed this same slot can hold its last
      // verified first page; it is not a second prefetch allocation.
      if (!this.preload_src && this.park_decoded && this.preloadFrame?.parked &&
          this.preloadFrame.owner === this.request_id) return;
      const step = this.navigationHint?.owner === this.request_id ? this.navigationHint.step : 0;
      const source = step && step === this.alternate_preload_step && this.alternate_preload_src
        ? this.alternate_preload_src : this.preload_src;
      const url = this.imageUrl(source);
      if (source && this.preloadFrame?.url === url && this.preloadFrame.owner === this.request_id) {
        if (this.alternate_preload_step) this.preloadFrame.reusableWhileDecoding = true;
        return;
      }
      if (this.preloadFrame && !this.preloadFrame.ready) {
        this.imageNodes.get(this.preloadFrame.id)?.removeAttribute('src');
      }
      this.preloadFrame = null;
      if (!source.startsWith('/media/')) return;
      const frame = {id: --this.preloadSerial, url, owner: this.request_id, ready: false,
                     reusableWhileDecoding: Boolean(this.alternate_preload_step)};
      this.preloadFrame = frame;
      frame.decoded = this.decodeFrame(frame);
      const current = () => this.preloadFrame?.id === frame.id && frame.owner === this.request_id;
      try {
        await frame.decoded;
        if (current()) this.preloadFrame.ready = true;
      } catch (_) {
        if (current()) this.preloadFrame = null;
      }
    },
    retireLocalFrames(keep = []) {
      this.localEpoch = (this.localEpoch || 0) + 1;
      clearTimeout(this.localTimer);
      for (const frame of this.localFrames) {
        if (keep.includes(frame)) continue;
        if (frame.ready) localReservations.delete(frame.reservation);
        else this.imageNodes.get(frame.id)?.removeAttribute('src');
      }
      this.localFrames = keep;
    },
    retireParkedFrame() {
      if (this.preloadFrame?.parked) localReservations.delete(this.preloadFrame.reservation);
    },
    scheduleLocalPreload() {
      clearTimeout(this.localTimer);
      if (this.state !== 'ready' || this.pairState === 'loading' || !this.local_preload_sources.length) return;
      const epoch = this.localEpoch;
      const owner = this.request_id;
      this.localTimer = setTimeout(() => this.preloadLocal(epoch, owner), 85);
    },
    async preloadLocal(epoch, owner) {
      const current = () => epoch === this.localEpoch && owner === this.request_id &&
        this.state === 'ready' && this.pairState !== 'loading';
      for (const source of this.local_preload_sources) {
        if (!current() || this.localFrames.length >= 2) return;
        if (!source.startsWith('/media/')) continue;
        const url = this.imageUrl(source);
        const target = new URL(url, document.baseURI);
        if (target.origin !== location.origin || !target.pathname.endsWith('/view.png') ||
            !target.searchParams.get('catalog') || !target.searchParams.get('shelf_media') ||
            target.searchParams.get('verified_view') !== '1' || this.localFrames.some(frame => frame.url === url)) continue;
        while (localDecode) await localDecode;
        if (!current()) return;
        if (this.localFrames.length >= 2 || this.localFrames.some(frame => frame.url === url)) continue;
        let finish;
        localDecode = new Promise(resolve => { finish = resolve; });
        let frame;
        try {
          const proof = await fetch(url, {method:'HEAD', cache:'no-store', credentials:'same-origin'});
          if (!current()) return;
          const size = /^(\d+)x(\d+)$/.exec(proof.headers.get('X-PV-Image-Size') || '');
          if (!proof.ok || !size) continue;
          const bytes = Number(size[1]) * Number(size[2]) * 4;
          const viewerBytes = this.localFrames.reduce((sum, item) => sum + item.bytes, 0);
          if (!bytes || viewerBytes + bytes > 48 * MiB || reservedBytes() + bytes > 64 * MiB) continue;
          frame = {id: --this.preloadSerial, url, owner, bytes, reservation: Symbol(), speculative: true};
          localReservations.set(frame.reservation, bytes);
          this.localFrames.push(frame);
          const image = await this.decodeFrame(frame);
          if (current() && image.naturalWidth * image.naturalHeight * 4 <= bytes) {
            this.localFrames.find(item => item.id === frame.id).ready = true;
          }
        } catch (_) {
          // A speculative read never changes foreground state.
        } finally {
          if (frame && !this.localFrames.some(item => item.id === frame.id && item.ready)) {
            this.localFrames = this.localFrames.filter(item => item.id !== frame.id);
            localReservations.delete(frame.reservation);
          }
          localDecode = null;
          finish();
        }
      }
    },
    async verify() {
      const version = ++this.version;
      const source = this.src || '';
      const reportedSource = this.event_source || source;
      const continuing = source && this.preparingSource && this.preparingSource === reportedSource;
      this.preparingSource = this.awaiting_source ? reportedSource : null;
      if (!continuing) clearTimeout(this.elapsedTimer);
      const url = this.imageUrl(source);
      const matches = (frame, destination = url) => frame?.owner + 1 === this.request_id &&
        frame.url.split('#', 1)[0].replace(/&verified_view=1$/, '') === destination.split('#', 1)[0];
      const preloaded = this.localFrames.find(frame => frame.ready && matches(frame)) || this.preloadFrame;
      this.pairFrame = this.use_preload && this.pair_src
        ? this.localFrames.find(frame => frame.ready && matches(frame, this.imageUrl(this.pair_src))) || null
        : null;
      this.pairState = '';
      this.mainWide = false;
      this.retireLocalFrames();
      const parkedFrame = !source && this.park_decoded
        ? this.frames.find(frame => frame.id === this.displayVersion) : null;
      const parkedImage = parkedFrame && this.imageNodes.get(parkedFrame.id);
      // Bound the parked RGBA surface to 16 MiB without changing the server
      // budget or the number of active/next visual frames.
      const parkedUrl = parkedFrame && new URL(parkedFrame.url, document.baseURI);
      const parkedBytes = parkedImage && parkedImage.naturalWidth * parkedImage.naturalHeight * 4;
      this.retireParkedFrame();
      const canPark = parkedImage && parkedImage.complete &&
        parkedImage.naturalWidth && parkedImage.naturalHeight &&
        parkedBytes <= 16 * MiB && reservedBytes() + parkedBytes <= 64 * MiB &&
        parkedUrl.origin === new URL(document.baseURI).origin && parkedUrl.pathname.includes('/media/') &&
        this.resourceMatches(parkedImage, parkedFrame.url);
      this.preloadFrame = canPark
        ? {...parkedFrame, owner: this.request_id, ready: true, parked: true, reservation: Symbol()}
        : null;
      if (this.preloadFrame) localReservations.set(this.preloadFrame.reservation, parkedBytes);
      // Only the accepted front image is retained. A superseded pending request
      // must never become the next request's rollback image.
      const front = this.retain_previous
        ? this.frames.find(frame => frame.id === this.displayVersion) : null;
      this.frames = source && front ? [front] : [];
      if (!source || !front) this.displayVersion = 0;
      if (!source) {
        if (this.awaiting_source) {
          this.startLoading();
          return;
        }
        this.state = 'empty';
        if (this.auto_reveal) {
          const overlay = this.$el?.closest?.('.pv-viewer-overlay');
          if (overlay && overlay.dataset.pvAutoRevealed === 'true' && overlay.dataset.viewerPending !== 'true') {
            overlay.classList.add('hidden');
            overlay.setAttribute('aria-hidden', 'true');
            delete overlay.dataset.pvAutoRevealed;
          }
        }
        return;
      }
      if (!continuing) this.startLoading();
      // The fragment identifies the accepted foreground request. Leave the
      // hidden node's src untouched so promotion cannot cause another fetch.
      // The verified-view query only restricts whether that route can read
      // metadata. It does not change the requested catalog, page or bytes.
      const warmed = this.use_preload && (preloaded?.ready || preloaded?.reusableWhileDecoding) && matches(preloaded);
      let candidate = warmed ? preloaded : {id: version, url};
      this.frames = [...this.frames, candidate];
      try {
        let image;
        if (warmed) {
          try {
            image = await this.checkedPreload(candidate);
            if (version !== this.version || source !== this.src) return;
          } catch (_) {
            // The cache-only endpoint may miss after an eviction. Only the
            // confirmed foreground selection may retry through the normal route.
            if (version !== this.version || source !== this.src) return;
            candidate = {id: version, url};
            this.frames = front ? [front, candidate] : [candidate];
            image = await this.decodeFrame(candidate);
          }
        } else {
          image = await this.decodeFrame(candidate);
        }
        if (version !== this.version || source !== this.src) return;
        if (!image || image !== this.imageNodes.get(candidate.id) || image.getAttribute('src') !== candidate.url ||
            !image.complete || !image.naturalWidth || !image.naturalHeight) {
          throw new Error('candidate image changed before verification');
        }
        // 画素のHTTP資源も照合する。ブラウザが保持する古いfragmentだけを除く。
        // サーバーへは引き続き捕捉した要求のfragmentを送り、世代検証を維持する。
        if (!this.resourceMatches(image, candidate.url)) {
          throw new Error('decoded image resource does not match request');
        }
        this.displayVersion = candidate.id;
        this.frames = [candidate];
        clearTimeout(this.elapsedTimer);
        this.state = 'ready';
        this.mainWide = image.naturalWidth / image.naturalHeight >= 1.20;
        if (this.spread_enabled) this.reportSpread(reportedSource, this.mainWide ? 'wide' : 'ready', image);
        this.syncPair();
        let revealed = false;
        if (this.auto_reveal) {
          const overlay = this.$el?.closest?.('.pv-viewer-overlay');
          if (overlay && overlay.dataset.viewerPending === 'true' && overlay.classList.contains('hidden')) {
            // Queue the frame patch and reveal in the same render turn. Vue's
            // microtask presents the verified frame before the browser paints.
            overlay.classList.remove('hidden');
            overlay.setAttribute('aria-hidden', 'false');
            overlay.dataset.pvAutoRevealed = 'true';
            revealed = true;
          }
        }
        await this.$nextTick();
        if (!revealed) {
          await new Promise(resolve => requestAnimationFrame(resolve));
        }
        if (version === this.version && image === this.imageNodes.get(candidate.id))
          this.$emit('load', reportedSource);
        if (version === this.version && this.local_preload) this.scheduleLocalPreload();
      } catch (_) {
        if (version === this.version) {
          clearTimeout(this.elapsedTimer);
          this.state = 'failed';
          this.pairFrame = null;
          this.frames = this.frames.filter(frame => frame.id === this.displayVersion);
          this.$emit('error', reportedSource);
        }
      }
    },
  },
};
