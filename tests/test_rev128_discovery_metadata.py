from types import SimpleNamespace as S

def test_discovery_restoration_uses_published_metadata_without_page_reads():
    from pixivvault_nicegui.services import ApplicationServices
    payload_reads=[]
    def verify(**opts):
        payload_reads.append(opts)
        return S(source_pages={'managed-1':(0,)},unreadable=())
    valid=(S(work_id='legacy-1'),S(work_id='managed-1'))
    svc=S(closing=False,ugoira=None,library=S(works=valid),
          _legacy_library_snapshot=S(works=valid[:1]),
          managed_downloads=S(catalog_snapshot_tolerant=verify))
    svc._saved_library_ids=lambda:ApplicationServices._saved_library_ids(svc)
    assert ApplicationServices.saved_discovery_ids(svc)==frozenset({'legacy-1','managed-1'})
    assert payload_reads==[]

