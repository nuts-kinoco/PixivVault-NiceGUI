from types import SimpleNamespace

from pixivvault_nicegui import local_media_adapter as media


def test_backup_page_resolution_reuses_patterns_across_large_history(monkeypatch):
    patterns = set()
    fullmatch = media.re.fullmatch

    def observe(pattern, value, *args, **kwargs):
        patterns.add(pattern)
        return fullmatch(pattern, value, *args, **kwargs)

    monkeypatch.setattr(media.re, 'fullmatch', observe)
    for index in range(600):
        work = SimpleNamespace(work_id=str(100000 + index), page_count=3,
                               page_count_known=True, artwork=SimpleNamespace(title='Title'))
        assert media.ReadonlyLocalMediaCatalog._page_for(f'Title({work.work_id})_2.png', work) == 1
        assert media.ReadonlyLocalMediaCatalog._page_for(f'Title({work.work_id})_4.png', work) is None
        assert media.ReadonlyLocalMediaCatalog._page_for(f'Title({work.work_id})junk.png', work) is None
    assert len(patterns) < 10
