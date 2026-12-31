"""Concurrent-publication regression: a reader must revalidate, never accept corruption."""
import json
import sys
import threading
from pathlib import Path

import pytest

from pixivvault_nicegui import managed_generations as mg
from pixivvault_nicegui.managed_downloads import ManagedDownloadError
from pixivvault_nicegui.managed_root_writer import holds_writer_fence
from test_v_dl_cap_20261117 import make_root, seed_index, publish, mark_of, journal_of


@pytest.mark.parametrize('compact', [4, 2048])
@pytest.mark.parametrize('damage', [None, 'wrong_mark_id', 'wrong_mark_chain', 'short_journal'])
def test_reader_revalidates_a_moved_mark_without_ignoring_damage(tmp_path, monkeypatch, compact, damage):
    # Initial committed generation has one real journal append. The second
    # writer operates through the real API, not a mocked mark or journal.
    monkeypatch.setattr(mg, '_COMPACT_RECORDS', compact)
    root = make_root(tmp_path)
    seed_index(root, 5)
    writer = mg.ManagedGenerations(root)
    publish(writer, root, '900000')
    trigger = threading.Event()
    published = threading.Event()
    stop = threading.Event()
    reader_ident = threading.get_ident()
    count = [0]
    writer_errors = []
    active_journal = journal_of(root)

    def writer_loop():
        try:
            for number in range(1, 9):
                if not trigger.wait(10):
                    raise RuntimeError('writer dispatch timeout')
                trigger.clear()
                if stop.is_set():
                    return
                publish(writer, root, str(900000 + number))
                if damage is not None:
                    # Separate negative control: deliberately tamper only
                    # test-owned neutral fixture after the actual publication.
                    if damage == 'short_journal':
                        path = journal_of(root)
                        data = path.read_bytes()
                        path.write_bytes(b'\\n'.join(data.split(b'\\n')[:-2]) + b'\\n')
                    else:
                        path = mark_of(root)
                        mark = json.loads(path.read_bytes())
                        if damage == 'wrong_mark_id':
                            mark['id'] = '0' * 32
                        else:
                            mark['chain'] = '0' * 64
                        path.write_text(json.dumps(mark), encoding='utf-8')
                published.set()
        except BaseException as error:
            writer_errors.append(error)
            published.set()

    real_read = mg._read_shared_identity

    def interleave(path, limit, **kwargs):
        # A completed write may naturally occur between the reader's mark
        # read and journal read. Do not invent an impossible interleaving
        # while this thread owns the existing writer fence.
        if (
            threading.get_ident() == reader_ident and not holds_writer_fence()
            and sys._getframe(1).f_code.co_name == 'assert_consistent'
            and Path(path) == active_journal
            and count[0] < (1 if damage else 8)
            and (compact != 4 or count[0] == 0)
        ):
            count[0] += 1
            published.clear()
            trigger.set()
            assert published.wait(10), 'writer did not finish'
            assert not writer_errors
        return real_read(path, limit, **kwargs)

    thread = threading.Thread(target=writer_loop)
    monkeypatch.setattr(mg, '_read_shared_identity', interleave)
    thread.start()
    try:
        if damage is not None:
            with pytest.raises(ManagedDownloadError, match='index rejected'):
                mg.ManagedGenerations(root)
        else:
            reader = mg.ManagedGenerations(root)
            assert reader.entry_count() == 6 + count[0]
            assert reader.current('900000') is not None
    finally:
        stop.set()
        trigger.set()
        thread.join(15)
    assert count[0] >= 1
    assert not thread.is_alive() and not writer_errors
    monkeypatch.setattr(mg, '_read_shared_identity', real_read)
    if damage is None:
        assert mg.ManagedGenerations(root).entry_count() == 6 + count[0]
    else:
        # Corruption is still rejected after the concurrent operation stops.
        with pytest.raises(ManagedDownloadError, match='index rejected'):
            mg.ManagedGenerations(root)
