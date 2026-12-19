from hashlib import sha256
from zipfile import ZipFile

import pytest
from pixivvault_nicegui import author_storage as a
from pixivvault_nicegui.fs_paths import logical_path
from test_author_storage_20261219 import open_writer, png


@pytest.mark.parametrize('owned',[False,True],ids=['untracked-preserve','tracked-recover'])
def test_rev3_legacy_pending_rollback_only_renames_owned_zip(tmp_path,owned):
    writer=open_writer(tmp_path)
    storage=writer.author_storage
    old=tmp_path/'old(456).zip'
    new=tmp_path/'legacy-rename(456).zip'
    if owned:
        staged=tmp_path/'seed.png'
        staged.write_bytes(png())
        storage.publish('456','old',{'a'*64:[a.Source(staged,'work(123).png',staged.stat().st_size,
                                                     sha256(staged.read_bytes()).hexdigest())]},lambda:None)
        old.rename(new)  # controlled fixture, simulates the old build crash just after rename
    else:
        with ZipFile(new,'w') as archive:
            archive.writestr('work(123).png',png())
    previous=new.read_bytes()
    pending=logical_path(storage.ledger)/'456.pending'
    a._json(pending,dict(name=new.name,old=old.name,before=sha256(previous).hexdigest(),
                         after='b'*64,index={}))
    writer.close()
    writer=open_writer(tmp_path)
    try:
        if owned:
            assert old.read_bytes()==previous and not new.exists() and not pending.exists()
            assert not writer.author_storage.author_held('456')
        else:
            assert new.read_bytes()==previous and not old.exists() and pending.exists()
            assert writer.author_storage.author_held('456')
    finally:
        writer.close()