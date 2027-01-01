from pathlib import Path
from io import BytesIO
from types import SimpleNamespace as S
from PIL import Image
from test_author_storage_20261219 import open_writer

def test_author_count_uses_external_receipt_metadata_not_page_payload(tmp_path, monkeypatch):
    from pixivvault_nicegui.services import ApplicationServices
    root=tmp_path
    pic=BytesIO()
    Image.new('RGB',(3,4),(23,83,163)).save(pic,format='PNG')
    a=root/'fixture(79100820)'
    a.mkdir()
    (a/'fixture(89100820).png').write_bytes(pic.getvalue())
    writer=open_writer(root)
    payload=[]
    original=writer.author_storage.external_receipt
    def observed(*args,**kwargs):
        payload.append(kwargs.get('verify'))
        return original(*args,**kwargs)
    monkeypatch.setattr(writer.author_storage,'external_receipt',observed)
    try:
        probe=S(closing=False, ugoira=None, novel_jobs=None,
                library_repository=None, managed_downloads=writer)
        assert ApplicationServices.saved_author_counts(probe)=={'79100820':1}
        assert payload==[]
    finally:
        writer.close()

