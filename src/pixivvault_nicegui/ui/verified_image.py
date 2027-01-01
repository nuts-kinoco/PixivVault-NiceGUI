"""Verified image load events tied to the exact requested source."""

from nicegui import ui


class VerifiedImage(ui.element, component='verified_image.js'):
    def __init__(self, source: str = '', *, alt: str = '', retain_previous: bool = False,
                 auto_reveal: bool = False) -> None:
        super().__init__()
        self._request_id = 0
        self._props['src'] = ''
        self._props['request_id'] = self._request_id
        self._props['alternate_preload_src'] = ''
        self._props['alt'] = alt
        self._props['retain_previous'] = retain_previous
        self._props['auto_reveal'] = bool(auto_reveal)
        if source:
            self.set_source(source)

    def set_source(self, source: str, *, event_source: str | None = None,
                   retain_previous: bool | None = None, use_preload: bool = False,
                   awaiting_source: bool = False, park_decoded: bool = False) -> 'VerifiedImage':
        if not isinstance(source, str):
            raise TypeError('source must be a string')
        self._request_id += 1
        if retain_previous is not None:
            self._props['retain_previous'] = bool(retain_previous)
        self._props['src'] = source
        self._props['awaiting_source'] = awaiting_source
        self._props['event_source'] = event_source or ''
        self._props['request_id'] = self._request_id
        self._props['preload_src'] = ''
        self._props['alternate_preload_src'] = ''
        self._props['alternate_preload_step'] = 0
        self._props['local_preload_sources'] = []
        self._props['use_preload'] = use_preload
        self._props['park_decoded'] = bool(park_decoded) and not source and not awaiting_source
        self._props.update(pair_src='', pair_page=0, pair_unavailable=False, action_page=0)
        self.update()
        return self

    def set_preload_source(self, source: str, *, alternate_source: str = '',
                           alternate_step: int = 0, local_sources=()) -> None:
        self.props.update(preload_src=source, alternate_preload_src=alternate_source,
                          alternate_preload_step=alternate_step, local_preload_sources=list(local_sources))
