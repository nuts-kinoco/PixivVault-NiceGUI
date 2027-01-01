"""Existing tabs for explicit ugoira save and verified frame playback."""
import asyncio
import json
from uuid import uuid4
from nicegui import ui

from .management_dialog import managed_dialog
from .action_controls import primary_button, secondary_button
from ..ugoira_practical import FORMATS
from ..retained_save import RetainedAlreadySaved
from .artwork_status import RETAINED_SAVE_NOTICE
from .network_stop_message import refusal_kind, refusal_message

TIMING='GIFは10ms単位へ切捨て。MP4は原版どおり平均FPS（1〜60）、色はmp4v圧縮・アルファ除去。元のdelayと色を保つ保存はフォルダーを選択。'

class UgoiraDownloadView:
    def __init__(self,services,*,navigate):
        self.services,self.navigate=services,navigate
        self.active,self.closed,self.busy=True,False,False
        self.epoch=self.revision=0
        self.selection=None
        self.operation=None
        preferences=getattr(services,'preferences',None)
        selected_format=preferences.get_setting('ugoira_save_format','gif') if preferences else 'gif'
        if selected_format=='folder':selected_format='frames'
        with ui.column().classes('pv-jobs-view w-full').props('data-testid=ugoira-download') as self.root:
            ui.label('うごイラを保存').classes('pv-library-heading')
            with ui.row().classes('pv-toolbar w-full'):
                self.work=ui.input('作品ID').props('outlined dense data-testid=ugoira-work-id')
                self.author=ui.input('作者ID').props('outlined dense data-testid=ugoira-author-id')
                self.format=ui.select(FORMATS,value=selected_format,label='保存形式').props('outlined dense data-testid=ugoira-format').classes('pv-ugoira-format')
                self.lookup_button=secondary_button('作品を確認',self.lookup,outline=True,testid='ugoira-preview-button')
            ui.label(TIMING).classes('pv-subtitle')
            self.notice=ui.label().props('role=status data-testid=ugoira-notice')
            self.preview=ui.label().classes('pv-novel-text').props('data-testid=ugoira-preview')
            with ui.row().classes('pv-toolbar'):
                self.submit_button=primary_button('キューへ追加',self.submit,testid='ugoira-submit')
                ui.button('キューを開く',on_click=lambda:navigate('queue')).props('flat')
            for control in (self.work,self.author): control.on_value_change(lambda _:self.invalidate())
            self.format.on_value_change(lambda _:self.invalidate(format_changed=True))
        self.sync()
    def valid(self,epoch=None): return self.active and not self.closed and (epoch is None or epoch==self.epoch)
    def invalidate(self, *, format_changed=False):
        self.revision+=1
        had_confirmation = self.selection is not None and self.notice.text in (
            '保存済み。ライブラリから確認できます。', '確認済み。追加後にZIP取得・保存します。')
        self.selection=self.operation=None
        self.preview.set_text('')
        if format_changed:
            self.notice.set_text('保存形式を変更しました。もう一度作品を確認してください')
        elif had_confirmation:
            self.notice.set_text('入力を変更しました。もう一度作品を確認してください')
        self.sync()
    def sync(self):
        self.lookup_button.set_enabled(self.valid() and not self.busy)
        self.submit_button.set_enabled(self.valid() and not self.busy and self.selection is not None and self.selection.saved is None)
    async def lookup(self):
        if not self.valid() or self.busy: return
        self.busy=True; self.sync()
        captured=self.epoch,self.revision
        wid,aid,fmt=str(self.work.value or '').strip(),str(self.author.value or '').strip(),self.format.value
        try:
            selection = await self.services.preview_ugoira_save(
                wid, aid, fmt, is_current=lambda: self.valid(captured[0]) and self.revision == captured[1])
            if not self.valid(captured[0]) or self.revision!=captured[1]: return
            self.selection,self.operation=selection,uuid4().hex
            spec=selection.spec
            self.preview.set_text(f"{spec['title']} · {spec['author']} · ID {wid} · {FORMATS[fmt]} · {len(spec['frames'])} コマ · {sum(f['delay'] for f in spec['frames'])} ms")
            self.notice.set_text('保存済み。ライブラリから確認できます。' if selection.saved else '確認済み。追加後にZIP取得・保存します。')
        except Exception as error:
            if self.valid(captured[0]) and self.revision == captured[1]:
                self.notice.set_text(refusal_message(error) if refusal_kind(error) else
                                     '確認できません。ID・作者・認証・MP4用OpenCV環境を確認してください。')
        finally:
            self.busy=False; self.sync()
    async def submit(self):
        if not self.valid() or self.busy or self.selection is None or self.selection.saved is not None: return
        self.busy=True; self.sync()
        selection,operation,epoch=self.selection,self.operation,self.epoch
        try:
            job=await asyncio.to_thread(self.services.enqueue_ugoira_selection,selection,operation)
            if self.valid(epoch):
                self.selection=None
                self.notice.set_text('キューに追加しました。保存結果はキューとライブラリで確認できます。')
        except RetainedAlreadySaved:
            if self.valid(epoch) and self.selection is selection:
                self.selection=self.operation=None
                self.notice.set_text(RETAINED_SAVE_NOTICE)
        except Exception:
            if self.valid(epoch): self.notice.set_text('受付を確認できません。キューを確認し、同じ操作を再確認してください。')
        finally:
            self.busy=False; self.sync()
    def set_active(self,active):
        if self.active!=bool(active): self.epoch+=1
        self.active=bool(active)
        self.sync()
    def close(self): self.closed=True; self.active=False; self.epoch+=1

class UgoiraLibraryView:
    explicit_save_kind_prefix = 'ugoira-'
    def __init__(self,services):
        self.services=services
        if hasattr(services, '_explicit_save_views'):
            services._explicit_save_views.add(self)
        self.client=ui.context.client
        self.active=self.closed=self.busy=False
        self.epoch=0
        self.playback_generation=0
        self._playback_origin = None
        self.entries=()
        with ui.column().classes('pv-jobs-view w-full').props(
                'data-testid=ugoira-library data-active=false data-playback-generation=0') as self.root:
            with ui.row().classes('pv-toolbar'):
                ui.label('うごイラライブラリ').classes('pv-library-heading')
                self.refresh_button = ui.button('保存結果を確認',color=None,on_click=self.refresh).props('flat data-testid=ugoira-library-refresh')
            self.notice=ui.label().props('role=status data-testid=ugoira-library-notice')
            self.rows=ui.column().classes('pv-jobs-scroll w-full')
        with managed_dialog().props('no-refocus data-testid=ugoira-player') as self.dialog,ui.card().classes('w-full').style('max-width:900px;background:var(--pv-surface)'):
            self.title=ui.label().classes('pv-library-heading')
            ui.label('保存形式の検証済みフレームを再生します。').classes('pv-subtitle')
            with ui.expansion('形式の詳細').props('data-testid=ugoira-format-details'):
                ui.label('GIFは10ms単位、MP4は変換後の色・平均FPSです。全コマ0msのGIFは静止表示します。').classes('pv-subtitle')
            self.canvas=ui.element('canvas').style('width:100%;max-height:60vh;object-fit:contain').props('data-testid=ugoira-canvas')
            with ui.row().classes('w-full justify-end'):
                self.play_button=secondary_button('再生',self.toggle,icon='play_arrow',outline=True,testid='ugoira-play-toggle')
                self.play_button.props['aria-pressed']='false'
                self.play_button.set_enabled(False)
                secondary_button('閉じる',self.dialog.close,outline=True,testid='ugoira-player-close')
        self.dialog.on('hide', js_handler=f'''() => {{
            const canvas = document.getElementById('{self.canvas.html_id}');
            if (canvas?.pv) {{
                canvas.pv.stop();
                delete canvas.pv;
            }}
            const root = document.getElementById('{self.root.html_id}');
            if (!root) return;
            root.dataset.playbackGeneration = 'retired';
            const button = document.getElementById(root.dataset.trigger ?? '');
            if (root.dataset.active === 'true')
                window.pvFocus.restore({{origin: root.contains(button) ? button : null, near: root,
                    alternatives: [document.getElementById('{self.refresh_button.html_id}')]}});
        }}''')
    def explicit_save_refreshed(self):
        if self.closed or not self.active:return
        self.epoch += 1
        if not self.busy:asyncio.create_task(self.refresh())

    async def refresh(self):
        if not self.active or self.closed or self.busy:return
        self.busy=True; epoch=self.epoch
        self.rows.set_visibility(False)
        try:
            library = getattr(self.services, 'saved_ugoira_library', None)
            if not callable(library):
                library = self.services.ugoira.library
            entries=await asyncio.to_thread(library)
            if not self.active or self.epoch!=epoch:return
            self.entries=entries
            from ..saved_media_guard import verification_state
            verification = verification_state(getattr(self.services, 'ugoira', None))
            pending = verification is not None and verification.has_pending('ugoira')
            unavailable = getattr(self.services, 'saved_ugoira_unavailable_count', 0)
            if callable(unavailable):
                unavailable = unavailable()
            self.rows.clear()
            with self.rows:
                for entry in entries:
                    spec=entry['spec']
                    actual=entry['actual_output']
                    format_label = FORMATS[actual] if actual == spec['output'] else FORMATS[spec['output']] + ' → ' + FORMATS[actual]
                    with ui.row().classes('pv-job-row w-full items-center'):
                        row_title = f"{spec['title']} · {format_label} · ID {spec['work_id']}"
                        title_label = ui.label(row_title).classes('pv-job-title grow')
                        title_label.props['title'] = row_title
                        button=secondary_button('再生',outline=True,testid=f"ugoira-read-{spec['work_id']}-{spec['output']}")
                        button.on_click(lambda e,entry=entry,button=button:self.read(entry,button.html_id))
                        # A completed save can rebuild all rows while the player is
                        # open. Keep the same work and requested format as its opener.
                        if (spec['work_id'], spec['output']) == self._playback_origin:
                            self.root.props['data-trigger'] = button.html_id
                if not entries:
                    empty = ('保存済みのうごイラを確認中です' if pending else
                             '表示できる保存済みのうごイラはありません' if unavailable
                             else '保存済みのうごイラはありません')
                    ui.label(empty).classes('pv-empty')
            suffix = '。以前の保存先の一部を確認できません。' if unavailable else ''
            self.notice.set_text(f'保存済み {len(entries)} 件' + ('（確認中）' if pending else '') + suffix)
        except Exception:
            if self.active and self.epoch==epoch:self.notice.set_text('保存結果の整合性を確認できません。')
        finally:
            self.busy=False
            if not self.closed:
                self.rows.set_visibility(self.active and self.epoch==epoch)
                if self.active and self.epoch!=epoch:asyncio.create_task(self.refresh())
    async def read(self,entry,trigger):
        if not self.active or self.closed or self.busy or entry not in self.entries:return
        self.busy=True; epoch=self.epoch
        try:
            playback_for = getattr(self.services, 'play_saved_ugoira', None)
            if not callable(playback_for):
                playback_for = self.services.ugoira.playback
            playback=await asyncio.to_thread(playback_for,entry)
            if not self.active or self.epoch!=epoch:return
            self.title.set_text(entry['spec']['title']+' · '+FORMATS[entry['actual_output']])
            # Retire any prior frame-decode task. A browser may complete its
            # Promise.all after the player closed or another medium opened.
            self.playback_generation+=1
            generation=self.playback_generation
            self.root.props['data-playback-generation']=str(generation)
            self._playback_origin = (entry['spec']['work_id'], entry['spec']['output'])
            self.root.props['data-trigger']=trigger; self.root.update()
            self.play_button.set_enabled(False)
            self.dialog.open()
            packet=json.dumps(playback,separators=(',',':'))
            paused = await self.client.run_javascript(f'''return await (async()=>{{
                const c=document.getElementById('{self.canvas.html_id}');
                const r=document.getElementById('{self.root.html_id}');
                const active=()=>r?.dataset.active==='true'&&r?.dataset.playbackGeneration==='{generation}';
                if(!c||!active())return false;
                if(c.pv)c.pv.stop();
                const data={packet}; let stopped=false,paused=window.matchMedia('(prefers-reduced-motion: reduce)').matches,elapsed=0,last=null,raf=null;
                const state={{stop:()=>{{stopped=true;cancelAnimationFrame(raf);}},toggle:()=>{{paused=!paused;last=null;c.dataset.paused=String(paused);}}}};
                c.pv=state;c.dataset.paused=String(paused);c.width=data.width;c.height=data.height;
                const images=await Promise.all(data.frames.map(f=>new Promise((resolve,reject)=>{{const i=new Image();i.onload=()=>resolve(i);i.onerror=reject;i.src=f.src;}})));
                if(stopped||c.pv!==state||!active()){{state.stop();if(c.pv===state)delete c.pv;return false;}}
                const ctx=c.getContext('2d');
                function tick(now){{
                    if(stopped||!c.isConnected||!active()){{state.stop();return;}}
                    if(!paused&&last!==null)elapsed+=now-last;
                    last=now;let position=(data.duration_ms>0?elapsed%data.duration_ms:0),index=0;
                    while(index<data.frames.length-1&&position>=data.frames[index].delay)position-=data.frames[index++].delay;
                    ctx.clearRect(0,0,c.width,c.height);ctx.drawImage(images[index],0,0);
                    c.dataset.frame=String(index);c.dataset.elapsed=String(Math.floor(elapsed));
                    raf=requestAnimationFrame(tick);
                }}
                raf=requestAnimationFrame(tick);return paused;
            }})()''',timeout=15)
            if self.active and self.epoch==epoch and self.playback_generation==generation and self.dialog.value:
                self._set_play_state(paused)
                self.play_button.set_enabled(True)
        except Exception:
            if self.active and self.epoch==epoch:self.notice.set_text('保存フレームを再生できません。整合性を再確認してください。')
        finally:
            self.busy=False
            if not self.closed and self.active and self.epoch!=epoch:
                asyncio.create_task(self.refresh())
    def _set_play_state(self, paused):
        self.play_button.set_text('再生' if paused else '一時停止')
        self.play_button.props['icon']='play_arrow' if paused else 'pause'
        self.play_button.props['aria-pressed']=str(not paused).lower()
        self.play_button.update()
    async def toggle(self):
        if not self.active or self.closed:return
        generation=self.playback_generation
        self.play_button.set_enabled(False)
        try:
            paused=await self.client.run_javascript(f"const c=document.getElementById('{self.canvas.html_id}'); if (!c?.pv) return null; c.pv.toggle(); return c.dataset.paused === 'true';")
            if paused is not None and self.active and not self.closed and self.playback_generation==generation and self.dialog.value:
                self._set_play_state(paused)
        finally:
            if self.active and not self.closed and self.playback_generation==generation and self.dialog.value:
                self.play_button.set_enabled(True)
    def set_active(self,active):
        if self.closed or self.active==bool(active):return
        self.epoch+=1
        self.active=bool(active)
        if not self.active:self.playback_generation+=1
        self.root.props['data-playback-generation']=str(self.playback_generation)
        self.root.props['data-active']=str(self.active).lower();self.root.update()
        self.rows.set_visibility(False)
        if not self.active:self.dialog.close()
        elif not self.busy:asyncio.create_task(self.refresh())
    def apply_card_size(self,_):pass
    def close(self):
        self.closed=True;self.active=False;self.epoch+=1
        self.playback_generation+=1
        self.root.props['data-active']='false'
        self.root.props['data-playback-generation']=str(self.playback_generation)
        self.dialog.close()
