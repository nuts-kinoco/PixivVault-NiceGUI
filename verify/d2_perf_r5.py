"""Offline numeric-only D2 performance probe. No media or network access."""
import ctypes
from ctypes import wintypes
import gc
import math
import random
import sqlite3
import struct
import sys
import time
from threading import RLock
from types import SimpleNamespace

from pixivvault_nicegui.managed_similarity import (
    CombinedSimilaritySource, ManagedSimilarityIndex, MODEL, STYLE, COMPOSITION, EGARA_BB_SHA256,
)
from pixivvault_nicegui.similar_saved import search_similar_encoded


class Memory(ctypes.Structure):
    _fields_ = [('cb', wintypes.DWORD), ('PageFaultCount', wintypes.DWORD),
                ('PeakWorkingSetSize', ctypes.c_size_t), ('WorkingSetSize', ctypes.c_size_t),
                ('QuotaPeakPagedPoolUsage', ctypes.c_size_t), ('QuotaPagedPoolUsage', ctypes.c_size_t),
                ('QuotaPeakNonPagedPoolUsage', ctypes.c_size_t), ('QuotaNonPagedPoolUsage', ctypes.c_size_t),
                ('PagefileUsage', ctypes.c_size_t), ('PeakPagefileUsage', ctypes.c_size_t)]


def memory():
    counter = Memory()
    counter.cb = ctypes.sizeof(counter)
    get_process = ctypes.windll.kernel32.GetCurrentProcess
    get_process.restype = wintypes.HANDLE
    get_info = ctypes.windll.psapi.GetProcessMemoryInfo
    get_info.argtypes = (wintypes.HANDLE, ctypes.POINTER(Memory), wintypes.DWORD)
    if not get_info(get_process(), ctypes.byref(counter), counter.cb):
        raise OSError('GetProcessMemoryInfo failed')
    return counter.WorkingSetSize, counter.PeakWorkingSetSize


def p95(samples):
    return sorted(samples)[math.ceil(.95 * len(samples)) - 1]


def main():
    count = int(sys.argv[1]) if len(sys.argv) > 1 else 50000
    repeats = int(sys.argv[2]) if len(sys.argv) > 2 else 20
    started = time.perf_counter()
    rng = random.Random(712)
    chunks = [struct.pack('<8f', *(1/32 if (v >> i) & 1 else -1/32 for i in range(8)))
              for v in range(256)]
    con = sqlite3.connect(':memory:', isolation_level=None, check_same_thread=False)
    con.executescript('CREATE TABLE pages(work_id TEXT,page INTEGER,model TEXT,source_sha256 TEXT,'
                      'receipt_sha256 TEXT,model_sha256 TEXT,PRIMARY KEY(work_id,page,model));'
                      'CREATE TABLE work_embeddings(work_id TEXT,kind TEXT,model TEXT,page INTEGER,'
                      'dim INTEGER,vec BLOB,PRIMARY KEY(work_id,kind,model,page));')
    con.execute('BEGIN')
    receipt_rows, pages, allowed = [], {}, set()
    for i in range(1, count + 1):
        wid = str(i)
        con.execute('INSERT INTO pages VALUES(?,?,?,?,?,?)', (wid, 1, MODEL, 'image', 'receipt', EGARA_BB_SHA256))
        for kind in (STYLE, COMPOSITION):
            blob = b''.join(chunks[value] for value in rng.randbytes(128))
            con.execute('INSERT INTO work_embeddings VALUES(?,?,?,?,?,?)', (wid, kind, MODEL, 1, 1024, blob))
        receipt_rows.append(('r', {'work_id': wid, 'files': [{'sha256': 'image'}]}, 'receipt'))
        pages[wid] = (0,)
        allowed.add((wid, 1))
    con.execute('COMMIT')
    snapshot = SimpleNamespace(receipts=tuple(receipt_rows), source_pages=pages, revision='v1')
    writer = SimpleNamespace(catalog_snapshot_tolerant=lambda **_: snapshot)
    index = object.__new__(ManagedSimilarityIndex)
    index._conn, index._lock, index._check = con, RLock(), lambda: None
    setup = time.perf_counter() - started
    print(f'build_seconds={setup:.3f} pages={count} dimensions=1024 kinds=2', flush=True)
    baseline, previous_peak = memory()
    if '--search-only' not in sys.argv[3:]:
        begin = time.perf_counter()
        rows = index.snapshot_rows(snapshot)
        snapshot_time = time.perf_counter() - begin
        begin = time.perf_counter()
        result = search_similar_encoded(rows[COMPOSITION], ('1', 1), allowed_page_keys=allowed)
        rank_time = time.perf_counter() - begin
        print(f'snapshot_seconds={snapshot_time:.3f} ranking_seconds={rank_time:.3f} results={len(result["results"])}', flush=True)
        del rows, result
        gc.collect()
    shared = CombinedSimilaritySource(None, index, writer=writer)
    for mode in ('fresh_source', 'reused_source'):
        timings = []
        for i in range(repeats):
            source = CombinedSimilaritySource(None, index, writer=writer) if mode == 'fresh_source' else shared
            begin = time.perf_counter()
            source.search('1', allowed_page_keys=allowed, verified_only=True)
            elapsed = time.perf_counter() - begin
            timings.append(elapsed)
            print(f'{mode} sample={i+1}/{repeats} seconds={elapsed:.3f}', flush=True)
        print(f'{mode} p95_seconds={p95(timings):.3f} n={len(timings)}', flush=True)
    working, peak = memory()
    print(f'additional_peak_mib={(peak - baseline) / 1048576:.1f} '
          f'previous_peak_mib={previous_peak / 1048576:.1f} final_working_mib={working / 1048576:.1f}', flush=True)
    con.close()


if __name__ == '__main__':
    main()
