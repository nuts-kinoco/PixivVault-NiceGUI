"""Read-only saved-vector search; no inference, GPU, network or DB migration.

Original contract: similar_works.py and library_tab.py at 3ac3aa0. Existing
float32 vectors are already normalized. Scores use a standard-library dot
product rounded to float32; BLAS reduction order and equal-score tie order
are not promised bit-identical. No optional numpy dependency is loaded.
"""
from __future__ import annotations
from collections import Counter
import hashlib
import heapq
import math
from operator import mul
from pathlib import Path
import sqlite3
import struct
from threading import RLock
from .managed_downloads import _safe_path
from .fs_paths import sqlite_readonly_uri

MODEL = 'egara_net_fp32'
TOP_K = 30
MIN_SIMILARITY = 0.50
STATUS_OK = 'ok'
STATUS_NO_QUERY_EMBEDDING = 'no_query_embedding'
STATUS_EMPTY_POOL = 'empty_pool'

class SimilaritySourceError(ValueError):
    def __init__(self):super().__init__('saved similarity source unavailable or changed')

def normalize_key(key):
    if isinstance(key,(tuple,list)):
        if len(key)!=2 or type(key[1]) is not int or key[1]<1:raise ValueError('invalid page key')
        return str(key[0]),key[1]
    return str(key)

def decode_embeddings(rows):
    """Choose original most frequent dimension, then discard corrupt vectors.

    Ties choose the first dimension observed, as the original insertion-ordered
    dictionary did. Finite-value rejection additionally prevents NaN sorting.
    """
    rows=tuple(rows)
    counts=Counter(dim for _,dim,_ in rows if type(dim) is int and dim>0)
    if not counts:return [],None
    target=max(counts,key=counts.get)
    keys,vectors=[],[];seen=set()
    for key,dim,blob in rows:
        if dim!=target or not isinstance(blob,bytes) or len(blob)!=4*target:continue
        values=struct.unpack('<'+'f'*target,blob)
        if not all(math.isfinite(v) for v in values):continue
        try:key=normalize_key(key)
        except (TypeError,ValueError):continue
        if key in seen:raise ValueError('duplicate embedding identity')
        seen.add(key)
        keys.append(key);vectors.append(values)
    return (keys,vectors) if keys else ([],None)

def decode_embeddings_pages(rows):
    return decode_embeddings([((wid,page),dim,blob) for wid,page,dim,blob in rows])


def encoded_page_keys(rows):
    """Validate page identities without retaining their decoded vectors."""
    counts = Counter(dim for _, _, dim, _ in rows if type(dim) is int and dim > 0)
    if not counts:
        return set()
    target = max(counts, key=counts.get)
    keys = set()
    for wid, page, dim, blob in rows:
        if dim != target or not isinstance(blob, bytes) or len(blob) != 4 * target:
            continue
        if not all(math.isfinite(value[0]) for value in struct.iter_unpack('<f', blob)):
            continue
        try:
            key = normalize_key((wid, page))
        except (TypeError, ValueError):
            continue
        if key in keys:
            raise ValueError('duplicate embedding identity')
        keys.add(key)
    return keys

def search_similar(keys,matrix,query_work_id,top_k=TOP_K,min_similarity=MIN_SIMILARITY, *, candidate_work_ids=None, allowed_page_keys=None):
    if type(top_k) is not int or top_k<1 or not math.isfinite(min_similarity):raise ValueError('invalid similarity request')
    if allowed_page_keys is not None and matrix is not None:
        if len(matrix)!=len(keys):raise ValueError('inconsistent embedding matrix')
        allowed=frozenset(normalize_key(key) for key in allowed_page_keys)
        retained=[(key,row) for key,row in zip(keys,matrix) if key in allowed]
        result=search_similar([item[0] for item in retained], [item[1] for item in retained],
                              query_work_id,top_k,min_similarity,candidate_work_ids=candidate_work_ids)
        result['omitted_unverified']=len(keys)-len(retained)
        return result
    empty=dict(status=STATUS_EMPTY_POOL,results=[],pool_size=0,excluded_same_work=0)
    if matrix is None or not keys:return empty
    query=normalize_key(query_work_id)
    if query not in keys:return dict(empty,status=STATUS_NO_QUERY_EMBEDDING,pool_size=len(keys))
    if len(matrix)!=len(keys):raise ValueError('inconsistent embedding matrix')
    origin=keys.index(query);vector=matrix[origin];scores=[]
    for index,row in enumerate(matrix):
        if len(row)!=len(vector):raise ValueError('inconsistent embedding dimensions')
        score=math.fsum(a*b for a,b in zip(row,vector))
        try:score=struct.unpack('<f',struct.pack('<f',score))[0]
        except OverflowError:raise ValueError('invalid embedding score') from None
        if not math.isfinite(score):raise ValueError('invalid embedding score')
        scores.append((index,score))
    # None preserves the legacy page-by-page ranking.  An empty set is a
    # real filtered request and must never fall back to the whole library.
    candidates=None if candidate_work_ids is None else frozenset(str(wid) for wid in candidate_work_ids)
    results=[];excluded=0;seen_works=set()
    for index,score in sorted(scores,key=lambda x:-x[1]):
        if index==origin:continue
        key=keys[index]
        if isinstance(query,tuple) and isinstance(key,tuple) and key[0]==query[0]:
            excluded+=1;continue
        if score<min_similarity:break
        if candidates is not None:
            work_id=key[0] if isinstance(key,tuple) else key
            if work_id not in candidates or work_id in seen_works:continue
            seen_works.add(work_id)
        results.append((key,score))
        if len(results)>=top_k:break
    return dict(status=STATUS_OK,results=results,pool_size=len(keys),excluded_same_work=excluded)


def search_similar_encoded(rows, query_work_id, top_k=TOP_K, min_similarity=MIN_SIMILARITY,
                           *, candidate_work_ids=None, allowed_page_keys=None):
    """Rank a repeatable sequence of encoded pages without retaining decoded vectors."""
    if type(top_k) is not int or top_k < 1 or not math.isfinite(min_similarity):
        raise ValueError('invalid similarity request')
    query = normalize_key(query_work_id)
    if not isinstance(query, tuple):
        raise ValueError('page query required')
    allowed = None if allowed_page_keys is None else frozenset(normalize_key(k) for k in allowed_page_keys)
    candidates = None if candidate_work_ids is None else frozenset(str(wid) for wid in candidate_work_ids)
    counts = Counter(dim for _, _, dim, _ in rows if type(dim) is int and dim > 0)
    target = max(counts, key=counts.get) if counts else None

    def decoded(row):
        wid, page, dim, blob = row
        if dim != target or not isinstance(blob, bytes) or len(blob) != 4 * dim:
            return None
        values = struct.unpack('<' + 'f' * dim, blob)
        if not all(math.isfinite(v) for v in values):
            return None
        try:
            key = normalize_key((wid, page))
        except (TypeError, ValueError):
            return None
        return key, values

    origin = None
    if target is not None:
        for row in rows:
            if str(row[0]) == query[0] and row[1] == query[1]:
                item = decoded(row)
                if item is not None and (allowed is None or item[0] in allowed):
                    origin = item[1]
                    break
    pool = omitted = 0
    seen = set()
    same_work = []
    below = None
    best = {}
    heap = []

    def clean_heap():
        while heap and best.get(heap[0][2]) != heap[0]:
            heapq.heappop(heap)

    for index, row in enumerate(rows):
        item = decoded(row) if target is not None else None
        if item is None:
            continue
        key, values = item
        if key in seen:
            raise ValueError('duplicate embedding identity')
        seen.add(key)
        if allowed is not None and key not in allowed:
            omitted += 1
            continue
        pool += 1
        if origin is None or key == query:
            continue
        same_origin_work = key[0] == query[0]
        if candidates is not None and not same_origin_work and key[0] not in candidates:
            continue
        score = math.fsum(map(mul, values, origin))
        try:
            score = struct.unpack('<f', struct.pack('<f', score))[0]
        except OverflowError:
            raise ValueError('invalid embedding score') from None
        if not math.isfinite(score):
            raise ValueError('invalid embedding score')
        rank = (score, -index)
        if same_origin_work:
            same_work.append(rank)
            continue
        if score < min_similarity:
            if below is None or rank > below:
                below = rank
            continue
        group = key[0] if candidates is not None else key
        if candidates is not None and group not in candidates:
            continue
        entry = (score, -index, group, key)
        previous = best.get(group)
        if previous is not None and entry[:2] <= previous[:2]:
            continue
        best[group] = entry
        heapq.heappush(heap, entry)
        clean_heap()
        if len(best) > top_k:
            removed = heapq.heappop(heap)
            del best[removed[2]]
        if len(heap) > 3 * top_k:
            heap = list(best.values())
            heapq.heapify(heap)

    selected = sorted(best.values(), key=lambda item: (-item[0], -item[1]))
    # If fewer than K candidates survived, the legacy excluded-same-work
    # count uses the highest below-threshold score from the entire pool.
    # Revisit filtered-out pages only when that boundary can affect the count.
    if candidates is not None and same_work and len(selected) < top_k:
        for index, row in enumerate(rows):
            item = decoded(row) if target is not None else None
            if item is None:
                continue
            key, values = item
            if ((allowed is not None and key not in allowed) or key[0] == query[0]
                    or key[0] in candidates):
                continue
            score = math.fsum(map(mul, values, origin))
            try:
                score = struct.unpack('<f', struct.pack('<f', score))[0]
            except OverflowError:
                raise ValueError('invalid embedding score') from None
            if not math.isfinite(score):
                raise ValueError('invalid embedding score')
            rank = (score, -index)
            if score < min_similarity and (below is None or rank > below):
                below = rank
    boundary = selected[-1][:2] if len(selected) == top_k else below
    excluded = sum(boundary is None or rank > boundary for rank in same_work)
    status = STATUS_EMPTY_POOL if not pool else STATUS_NO_QUERY_EMBEDDING if origin is None else STATUS_OK
    result = dict(status=status, results=[(item[3], item[0]) for item in selected],
                  pool_size=pool, excluded_same_work=excluded)
    if allowed is not None:
        result['omitted_unverified'] = omitted
    return result

class SavedSimilaritySource:
    """Explicit standalone copied SQLite, fingerprinted; no original DB writer.

    A changed copy, WAL/journal, links or unsupported schema fails closed.
    Open only per request so reads can run in a UI worker thread. Callers must
    supply an authorized static copy, never create a copy from a live DB here.
    """
    def __init__(self,db_path):
        self.path=Path(db_path)
        if not self.path.is_absolute():raise SimilaritySourceError()
        self._lock=RLock();self._closed=False
        self._signature=self._fingerprint()
    def _fingerprint(self, *, cancelled=None):
        _safe_path(self.path,file=True)
        if not self.path.is_file() or any(Path(str(self.path)+s).exists() for s in ('-wal','-shm','-journal')):
            raise SimilaritySourceError()
        before=self.path.stat();digest=hashlib.sha256()
        with self.path.open('rb') as stream:
            for block in iter(lambda:stream.read(1024*1024),b''):
                if cancelled is not None and cancelled():
                    raise SimilaritySourceError()
                digest.update(block)
        after=self.path.stat()
        if (before.st_ino,before.st_size,before.st_mtime_ns)!=(after.st_ino,after.st_size,after.st_mtime_ns):raise SimilaritySourceError()
        return after.st_ino,after.st_size,after.st_mtime_ns,digest.digest()
    def search(self,work_id,page=1,*,candidate_work_ids=None,allowed_page_keys=None,verified_only=False):
        if verified_only and allowed_page_keys is None:raise SimilaritySourceError()
        return self._search(normalize_key((work_id,page)),candidate_work_ids=candidate_work_ids,
                            allowed_page_keys=allowed_page_keys,verified_only=verified_only)

    def search_author(self,work_ids,representative_id,*,candidate_work_ids=None,allowed_page_keys=None,verified_only=False):
        """Original author-card query: prefer an embedded first page, not p2."""
        if verified_only and allowed_page_keys is None:raise SimilaritySourceError()
        work_ids=tuple(str(value) for value in work_ids)
        representative_id=str(representative_id)
        if not work_ids or representative_id not in work_ids:
            raise ValueError('invalid author similarity origin')
        return self._search((representative_id,1),author_ids=work_ids,
                            candidate_work_ids=candidate_work_ids,allowed_page_keys=allowed_page_keys,
                            verified_only=verified_only)

    def _search(self,origin,*,author_ids=None,candidate_work_ids=None,allowed_page_keys=None,verified_only=False):
        if allowed_page_keys is not None:
            allowed_page_keys=frozenset(normalize_key(key) for key in allowed_page_keys)
        if candidate_work_ids is not None:
            candidate_work_ids=frozenset(str(wid) for wid in candidate_work_ids)
        with self._lock:
            if self._closed:raise SimilaritySourceError()
            if self._fingerprint()!=self._signature:raise SimilaritySourceError()
            connection=None
            try:
                connection=sqlite3.connect(sqlite_readonly_uri(self.path, immutable=True),uri=True)
                connection.execute('PRAGMA query_only=ON')
                columns={r[1] for r in connection.execute('PRAGMA table_info(work_embeddings)')}
                if not {'work_id','page','kind','model','dim','vec'}<=columns:raise SimilaritySourceError()
                if author_ids is not None:
                    # Match Flet's get_embedded_work_ids: presence at p1 in
                    # either kind chooses the origin; decoding/search below
                    # still controls valid vectors, fallback and candidates.
                    embedded={str(row[0]) for row in connection.execute(
                        "SELECT DISTINCT work_id FROM work_embeddings WHERE page=1 AND model=? AND kind IN ('composition','style')",
                        (MODEL,))}
                    if allowed_page_keys is not None:
                        embedded.intersection_update(str(wid) for wid,page in allowed_page_keys if page == 1)
                    chosen=(origin[0] if origin[0] in embedded else
                            next((wid for wid in author_ids if wid in embedded),origin[0]))
                    origin=(chosen,1)
                def find(kind):
                    if verified_only:
                        class Rows:
                            def __iter__(self):
                                return iter(connection.execute(
                                    'SELECT work_id,page,dim,vec FROM work_embeddings WHERE kind=? AND model=? ORDER BY work_id,page',
                                    (kind,MODEL)))
                        return search_similar_encoded(Rows(),origin,candidate_work_ids=candidate_work_ids,
                                                      allowed_page_keys=allowed_page_keys)
                    rows=connection.execute('SELECT work_id,page,dim,vec FROM work_embeddings WHERE kind=? AND model=? ORDER BY work_id,page',(kind,MODEL)).fetchall()
                    keys,matrix=decode_embeddings_pages(rows)
                    return search_similar(keys,matrix,origin,candidate_work_ids=candidate_work_ids,
                                          allowed_page_keys=allowed_page_keys)
                result=find('composition');kind='composition'
                if result['status']==STATUS_NO_QUERY_EMBEDDING:
                    result=find('style');kind='style'
                if self._fingerprint()!=self._signature:raise SimilaritySourceError()
                result=dict(result,kind=kind)
                return (origin[0],result) if author_ids is not None else result
            except (sqlite3.Error,OSError,ValueError):raise SimilaritySourceError() from None
            finally:
                if connection is not None:connection.close()
    def close(self):
        with self._lock:self._closed=True
