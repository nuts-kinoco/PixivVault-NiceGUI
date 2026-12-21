"""Read-only saved-vector search; no inference, GPU, network or DB migration.

Original contract: similar_works.py and library_tab.py at 3ac3aa0. Existing
float32 vectors are already normalized. Uses optional NumPy vectorized ops when
available and a chunked standard-library float32 array/sumprod fallback
otherwise; bounded by memory budget and cancellable between chunks.
"""
from __future__ import annotations
from array import array
from collections import Counter
import hashlib
import heapq
import math
from pathlib import Path
import sqlite3
import struct
import sys
from threading import Lock, RLock
from .managed_downloads import _safe_path
from .fs_paths import sqlite_readonly_uri

MODEL = 'egara_net_fp32'
TOP_K = 30
MIN_SIMILARITY = 0.50
STATUS_OK = 'ok'
STATUS_NO_QUERY_EMBEDDING = 'no_query_embedding'
STATUS_EMPTY_POOL = 'empty_pool'
DEFAULT_CHUNK_ROWS = 1024
# Keep resident single-kind cache safely below the 256 MiB additional RSS limit
# (50,000 * 1,024 * 4 bytes = 195.3 MiB plus metadata and one working chunk).
DEFAULT_CACHE_MAX_BYTES = 208 * 1024 * 1024

_PACK_F32 = struct.Struct('<f').pack
_UNPACK_F32 = struct.Struct('<f').unpack
_LITTLE_ENDIAN = sys.byteorder == 'little'


class SimilaritySourceError(ValueError):
    def __init__(self, message='saved similarity source unavailable or changed'):
        super().__init__(message)


class SearchCancelled(SimilaritySourceError):
    """Raised when a newer search or dialog close supersedes an in-flight search."""
    def __init__(self):
        super().__init__('similarity search cancelled')


def _numpy():
    try:
        import numpy as np
    except ImportError:
        return None
    if (hasattr(np, 'frombuffer') and hasattr(np, 'argpartition') and hasattr(np, 'einsum')
            and hasattr(np, 'isfinite')):
        return np
    return None


def _float32_array(blob: bytes) -> array:
    arr = array('f')
    arr.frombytes(blob)
    if not _LITTLE_ENDIAN:
        arr.byteswap()
    return arr


def _round_f32_scalar(value: float) -> float:
    try:
        rounded = _UNPACK_F32(_PACK_F32(value))[0]
    except OverflowError:
        raise ValueError('invalid embedding score') from None
    if not math.isfinite(rounded):
        raise ValueError('invalid embedding score')
    return rounded


def _round_f32_batch(values) -> tuple[float, ...]:
    count = len(values)
    if not count:
        return ()
    fmt = f'<{count}f'
    try:
        rounded = struct.unpack(fmt, struct.pack(fmt, *values))
    except OverflowError:
        raise ValueError('invalid embedding score') from None
    if not all(math.isfinite(v) for v in rounded):
        raise ValueError('invalid embedding score')
    return rounded


def decode_vector_block(blobs, dim: int, *, check_unit_norm: bool = False,
                        skip_invalid: bool = False, np_mod=None):
    """Decode a chunk of raw little-endian float32 blobs into a contiguous block.

    Returns ``(vectors, valid_indices)`` when ``skip_invalid=True`` or
    ``vectors`` when ``skip_invalid=False`` (raising ``ValueError`` with
    ``'non-finite'`` or ``'norm'`` on invalid rows).
    """
    n = len(blobs)
    if n == 0:
        if np_mod is None:
            np_mod = _numpy()
        empty = np_mod.empty((0, dim), dtype=np_mod.float32) if np_mod is not None else memoryview(array('f'))
        return (empty, ()) if skip_invalid else empty

    expected_bytes = 4 * dim
    if np_mod is None:
        np_mod = _numpy()

    if np_mod is not None:
        if not skip_invalid:
            for blob in blobs:
                if type(blob) is not bytes or len(blob) != expected_bytes:
                    raise ValueError('dim')
            raw = b''.join(blobs)
            mat = np_mod.frombuffer(raw, dtype='<f4').reshape(n, dim)
            f64 = mat.astype(np_mod.float64)
            norms = np_mod.einsum('ij,ij->i', f64, f64)
            if not bool(np_mod.all(np_mod.isfinite(norms))):
                raise ValueError('non-finite')
            if check_unit_norm and not bool(np_mod.all((norms >= 0.99) & (norms <= 1.01))):
                raise ValueError('norm')
            return np_mod.ascontiguousarray(mat, dtype=np_mod.float32)

        raw = b''.join(blobs)
        mat = np_mod.frombuffer(raw, dtype='<f4').reshape(n, dim)
        f64 = mat.astype(np_mod.float64)
        norms = np_mod.einsum('ij,ij->i', f64, f64)
        valid_mask = np_mod.isfinite(norms)
        if check_unit_norm:
            valid_mask = valid_mask & (norms >= 0.99) & (norms <= 1.01)
        if bool(np_mod.all(valid_mask)):
            return np_mod.ascontiguousarray(mat, dtype=np_mod.float32), tuple(range(n))
        idx = np_mod.flatnonzero(valid_mask)
        return np_mod.ascontiguousarray(mat[idx], dtype=np_mod.float32), tuple(int(i) for i in idx)

    # Standard-library contiguous float32 block (array('f') + memoryview).
    if not skip_invalid:
        for blob in blobs:
            if type(blob) is not bytes or len(blob) != expected_bytes:
                raise ValueError('dim')
    block = array('f')
    block.frombytes(b''.join(blobs))
    if not _LITTLE_ENDIAN:
        block.byteswap()
    mv = memoryview(block)
    sumprod = math.sumprod
    isfinite = math.isfinite
    if not skip_invalid:
        for offset in range(0, n * dim, dim):
            row = mv[offset:offset + dim]
            norm = sumprod(row, row)
            if not isfinite(norm):
                raise ValueError('non-finite')
            if check_unit_norm and not (0.99 <= norm <= 1.01):
                raise ValueError('norm')
        return mv

    valid = []
    all_valid = True
    for i in range(n):
        offset = i * dim
        row = mv[offset:offset + dim]
        norm = sumprod(row, row)
        ok = isfinite(norm) and (not check_unit_norm or 0.99 <= norm <= 1.01)
        if ok:
            valid.append(i)
        else:
            all_valid = False
    if all_valid:
        return mv, tuple(valid)
    if not valid:
        return memoryview(array('f')), ()
    compacted = array('f')
    compacted.frombytes(b''.join(blobs[i] for i in valid))
    if not _LITTLE_ENDIAN:
        compacted.byteswap()
    return memoryview(compacted), tuple(valid)


def _prepare_query_vector(vec, dim: int, *, np_mod=None):
    """Prepare query vector for fast dot products with the active backend."""
    if np_mod is not None:
        if hasattr(vec, 'dtype') and hasattr(vec, 'shape'):
            return np_mod.ascontiguousarray(vec, dtype=np_mod.float32).reshape(dim)
        if isinstance(vec, (bytes, bytearray, memoryview)):
            return np_mod.frombuffer(vec, dtype='<f4').astype(np_mod.float32, copy=True).reshape(dim)
        return np_mod.asarray(vec, dtype=np_mod.float32).reshape(dim)
    if isinstance(vec, tuple):
        return vec
    if isinstance(vec, bytes):
        return struct.unpack(f'<{dim}f', vec)
    return tuple(vec)


def _score_block(block_vecs, query_vec, dim: int, *, indices=None, np_mod=None):
    """Compute float32-rounded dot products for all or selected rows in a block.

    When ``indices`` is provided, ONLY those rows are scored (early candidate
    filtering). Returns a NumPy float32 1D array (with NumPy) or tuple of
    float32-rounded Python floats (without NumPy).
    """
    if np_mod is not None:
        target = block_vecs if indices is None else block_vecs[indices]
        if target.shape[0] == 0:
            return np_mod.empty((0,), dtype=np_mod.float32)
        # Accumulate before rounding to float32, as in the sumprod fallback.
        # Float32 BLAS accumulation also changes with the selected row shape.
        scores = np_mod.einsum('ij,j->i', target, query_vec, dtype=np_mod.float64).astype(np_mod.float32)
        if not bool(np_mod.all(np_mod.isfinite(scores))):
            raise ValueError('invalid embedding score')
        return scores

    sumprod = math.sumprod
    if indices is None:
        n = len(block_vecs) // dim
        if n == 0:
            return ()
        raw = [sumprod(block_vecs[offset:offset + dim], query_vec)
               for offset in range(0, n * dim, dim)]
        return _round_f32_batch(raw)
    if not indices:
        return ()
    raw = [sumprod(block_vecs[i * dim:(i + 1) * dim], query_vec) for i in indices]
    return _round_f32_batch(raw)


def _normalize_allowed(allowed_page_keys):
    if allowed_page_keys is None:
        return None
    return frozenset(
        k if (type(k) is tuple and len(k) == 2 and type(k[0]) is str
              and type(k[1]) is int and k[1] >= 1)
        else normalize_key(k)
        for k in allowed_page_keys
    )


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
        arr = _float32_array(blob)
        if not math.isfinite(math.sumprod(arr, arr)):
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
        allowed=_normalize_allowed(allowed_page_keys)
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
        score=_round_f32_scalar(score)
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


class _TopKRanker:
    """Bounded top-K accumulator matching search_similar tie-breaking and exclusions."""

    def __init__(self, query, top_k: int, min_similarity: float, candidates):
        self.query = query
        self.query_work = query[0]
        self.top_k = top_k
        self.min_similarity = min_similarity
        self.candidates = candidates
        self.same_work = []
        self.below = None
        self.best = {}
        self.heap = []

    def _clean_heap(self):
        heap = self.heap
        best = self.best
        while heap and best.get(heap[0][2]) != heap[0]:
            heapq.heappop(heap)

    def _push(self, key, score: float, index: int):
        group = key[0] if self.candidates is not None else key
        entry = (score, -index, group, key)
        previous = self.best.get(group)
        if previous is not None and entry[:2] <= previous[:2]:
            return
        self.best[group] = entry
        heapq.heappush(self.heap, entry)
        self._clean_heap()
        if len(self.best) > self.top_k:
            removed = heapq.heappop(self.heap)
            del self.best[removed[2]]
        if len(self.heap) > 3 * self.top_k:
            self.heap = list(self.best.values())
            heapq.heapify(self.heap)

    def update_below(self, score: float, index: int):
        rank = (score, -index)
        if self.below is None or rank > self.below:
            self.below = rank

    def add_scored_block(self, keys, global_indices, scores, *, np_mod=None):
        """Ingest scores aligned with ``keys`` and ``global_indices``."""
        count = len(keys)
        if count == 0:
            return
        query = self.query
        query_work = self.query_work
        min_sim = self.min_similarity
        candidates = self.candidates

        if np_mod is not None and hasattr(scores, 'dtype'):
            if candidates is None:
                # Vectorized unfiltered path: use np.argpartition for O(N) top-K.
                eligible = np_mod.ones(count, dtype=bool)
                for pos, key in enumerate(keys):
                    if key == query:
                        eligible[pos] = False
                    elif key[0] == query_work:
                        eligible[pos] = False
                        self.same_work.append((float(scores[pos]), -global_indices[pos]))
                above_mask = eligible & (scores >= min_sim)
                hits = np_mod.flatnonzero(above_mask)
                n_hits = int(hits.size)
                if n_hits > self.top_k:
                    hit_scores = scores[hits]
                    part = np_mod.argpartition(-hit_scores, self.top_k - 1)
                    cutoff = hit_scores[part[self.top_k - 1]]
                    gt = hits[hit_scores > cutoff]
                    remaining = self.top_k - int(gt.size)
                    eq = hits[hit_scores == cutoff][:remaining] if remaining > 0 else hits[:0]
                    chosen = np_mod.concatenate((gt, eq))
                else:
                    chosen = hits
                for pos in chosen:
                    ipos = int(pos)
                    self._push(keys[ipos], float(scores[ipos]), global_indices[ipos])
                below_mask = eligible & (~above_mask)
                if bool(np_mod.any(below_mask)):
                    max_below = scores[below_mask].max()
                    first_pos = int(np_mod.flatnonzero(below_mask & (scores == max_below))[0])
                    self.update_below(float(max_below), global_indices[first_pos])
                return

            # Filtered NumPy path (usually small candidate subset).
            for pos in range(count):
                key = keys[pos]
                if key == query:
                    continue
                score = float(scores[pos])
                gidx = global_indices[pos]
                if key[0] == query_work:
                    self.same_work.append((score, -gidx))
                elif score < min_sim:
                    self.update_below(score, gidx)
                else:
                    self._push(key, score, gidx)
            return

        # Standard-library path: hoist scalar below-bound to avoid per-row
        # tuple allocations and method calls across tens of thousands of rows.
        below_score = self.below[0] if self.below is not None else -math.inf
        below_neg = self.below[1] if self.below is not None else 0
        below_changed = False
        same_work = self.same_work
        push = self._push
        for key, gidx, score in zip(keys, global_indices, scores):
            if key[0] == query_work:
                if key != query:
                    same_work.append((score, -gidx))
                continue
            if score < min_sim:
                if score > below_score or (score == below_score and -gidx > below_neg):
                    below_score = score
                    below_neg = -gidx
                    below_changed = True
                continue
            push(key, score, gidx)
        if below_changed:
            self.below = (below_score, below_neg)

    def needs_below_revisit(self) -> bool:
        return (self.candidates is not None
                and len(self.best) < self.top_k
                and any(score < self.min_similarity for score, _ in self.same_work))

    def finalize(self, pool_size: int, has_origin: bool, *, omitted=None):
        selected = sorted(self.best.values(), key=lambda item: (-item[0], -item[1]))
        boundary = selected[-1][:2] if len(selected) == self.top_k else self.below
        excluded = sum(boundary is None or rank > boundary for rank in self.same_work)
        status = (STATUS_EMPTY_POOL if not pool_size
                  else STATUS_NO_QUERY_EMBEDDING if not has_origin
                  else STATUS_OK)
        result = dict(
            status=status,
            results=[(item[3], item[0]) for item in selected],
            pool_size=pool_size,
            excluded_same_work=excluded,
        )
        if omitted is not None:
            result['omitted_unverified'] = omitted
        return result


class _CachedKindIndex:
    """Generation-pinned block index of validated float32 vectors for one kind."""

    def __init__(self, dim: int, blocks, *, np_mod=None):
        self.dim = dim
        # Each block is (keys_tuple, vec_block, base_index)
        self.blocks = tuple(blocks)
        self.np_mod = np_mod
        self.total_rows = sum(len(keys) for keys, _, _ in self.blocks)
        self.key_to_loc = {}
        for block_idx, (keys, _, _) in enumerate(self.blocks):
            for local_idx, key in enumerate(keys):
                self.key_to_loc[key] = (block_idx, local_idx)
        self._work_to_locs = None

    def _ensure_work_index(self):
        if self._work_to_locs is None:
            by_work = {}
            for block_idx, (keys, _, _) in enumerate(self.blocks):
                for local_idx, key in enumerate(keys):
                    by_work.setdefault(key[0], []).append((block_idx, local_idx))
            self._work_to_locs = by_work
        return self._work_to_locs

    def has_key(self, key) -> bool:
        return key in self.key_to_loc

    def _get_query_vector(self, query):
        loc = self.key_to_loc.get(query)
        if loc is None:
            return None
        block_idx, local_idx = loc
        _, vec_block, _ = self.blocks[block_idx]
        if self.np_mod is not None:
            return vec_block[local_idx]
        start = local_idx * self.dim
        return tuple(vec_block[start:start + self.dim])

    def search(self, query_work_id, top_k=TOP_K, min_similarity=MIN_SIMILARITY,
               *, candidate_work_ids=None, allowed_page_keys=None, cancelled=None):
        if type(top_k) is not int or top_k < 1 or not math.isfinite(min_similarity):
            raise ValueError('invalid similarity request')
        query = normalize_key(query_work_id)
        if not isinstance(query, tuple):
            raise ValueError('page query required')
        allowed = _normalize_allowed(allowed_page_keys)
        candidates = (None if candidate_work_ids is None
                      else frozenset(str(wid) for wid in candidate_work_ids))
        if cancelled is not None and cancelled():
            raise SearchCancelled()

        all_allowed = False
        if allowed is None:
            pool_size = self.total_rows
            omitted = None
            all_allowed = True
        elif len(allowed) >= self.total_rows and self.key_to_loc.keys() <= allowed:
            pool_size = self.total_rows
            omitted = 0
            all_allowed = True
        else:
            pool_size = sum(1 for key in self.key_to_loc if key in allowed)
            omitted = self.total_rows - pool_size

        if pool_size == 0:
            result = dict(status=STATUS_EMPTY_POOL, results=[], pool_size=0, excluded_same_work=0)
            if omitted is not None:
                result['omitted_unverified'] = omitted
            return result

        origin_allowed = query in self.key_to_loc and (all_allowed or query in allowed)
        if not origin_allowed:
            result = dict(status=STATUS_NO_QUERY_EMBEDDING, results=[], pool_size=pool_size,
                          excluded_same_work=0)
            if omitted is not None:
                result['omitted_unverified'] = omitted
            return result

        q_vec = self._get_query_vector(query)
        ranker = _TopKRanker(query, top_k, min_similarity, candidates)
        dim = self.dim
        np_mod = self.np_mod

        if candidates is not None:
            # Early candidate filtering: touch ONLY candidate & same-work rows.
            by_work = self._ensure_work_index()
            per_block = {}
            target_works = set(candidates)
            target_works.add(query[0])
            for wid in target_works:
                for b_idx, l_idx in by_work.get(wid, ()):
                    per_block.setdefault(b_idx, []).append(l_idx)
            for b_idx in sorted(per_block):
                if cancelled is not None and cancelled():
                    raise SearchCancelled()
                keys, vec_block, base_index = self.blocks[b_idx]
                local_indices = sorted(per_block[b_idx])
                sel_indices = []
                sel_keys = []
                sel_gidx = []
                for l_idx in local_indices:
                    key = keys[l_idx]
                    if key == query or (not all_allowed and key not in allowed):
                        continue
                    sel_indices.append(l_idx)
                    sel_keys.append(key)
                    sel_gidx.append(base_index + l_idx)
                if not sel_indices:
                    continue
                scores = _score_block(vec_block, q_vec, dim, indices=sel_indices, np_mod=np_mod)
                ranker.add_scored_block(sel_keys, sel_gidx, scores, np_mod=np_mod)

            if ranker.needs_below_revisit():
                for keys, vec_block, base_index in self.blocks:
                    if cancelled is not None and cancelled():
                        raise SearchCancelled()
                    sel_indices = []
                    sel_gidx = []
                    for l_idx, key in enumerate(keys):
                        if ((not all_allowed and key not in allowed)
                                or key[0] == query[0] or key[0] in candidates):
                            continue
                        sel_indices.append(l_idx)
                        sel_gidx.append(base_index + l_idx)
                    if not sel_indices:
                        continue
                    scores = _score_block(vec_block, q_vec, dim, indices=sel_indices, np_mod=np_mod)
                    if np_mod is not None and hasattr(scores, 'dtype'):
                        below_mask = scores < min_similarity
                        if bool(np_mod.any(below_mask)):
                            max_below = scores[below_mask].max()
                            pos = int(np_mod.flatnonzero(below_mask & (scores == max_below))[0])
                            ranker.update_below(float(max_below), sel_gidx[pos])
                    else:
                        for pos, score in enumerate(scores):
                            if score < min_similarity:
                                ranker.update_below(score, sel_gidx[pos])
            return ranker.finalize(pool_size, True, omitted=omitted)

        # Unfiltered scan across cached contiguous blocks.
        for keys, vec_block, base_index in self.blocks:
            if cancelled is not None and cancelled():
                raise SearchCancelled()
            if all_allowed:
                scores = _score_block(vec_block, q_vec, dim, np_mod=np_mod)
                gidx = range(base_index, base_index + len(keys))
                ranker.add_scored_block(keys, gidx, scores, np_mod=np_mod)
            else:
                sel_indices = []
                sel_keys = []
                sel_gidx = []
                for l_idx, key in enumerate(keys):
                    if key in allowed:
                        sel_indices.append(l_idx)
                        sel_keys.append(key)
                        sel_gidx.append(base_index + l_idx)
                if not sel_indices:
                    continue
                scores = _score_block(vec_block, q_vec, dim, indices=sel_indices, np_mod=np_mod)
                ranker.add_scored_block(sel_keys, sel_gidx, scores, np_mod=np_mod)
        return ranker.finalize(pool_size, True, omitted=omitted)


def search_similar_encoded(rows, query_work_id, top_k=TOP_K, min_similarity=MIN_SIMILARITY,
                           *, candidate_work_ids=None, allowed_page_keys=None,
                           chunk_size=DEFAULT_CHUNK_ROWS, cancelled=None):
    """Rank a repeatable sequence of encoded pages in fixed-size chunks."""
    if type(top_k) is not int or top_k < 1 or not math.isfinite(min_similarity):
        raise ValueError('invalid similarity request')
    query = normalize_key(query_work_id)
    if not isinstance(query, tuple):
        raise ValueError('page query required')
    allowed = _normalize_allowed(allowed_page_keys)
    candidates = None if candidate_work_ids is None else frozenset(str(wid) for wid in candidate_work_ids)
    np_mod = _numpy()
    counts = Counter(dim for _, _, dim, _ in rows if type(dim) is int and dim > 0)
    target = max(counts, key=counts.get) if counts else None

    origin_vec = None
    if target is not None:
        expected_bytes = 4 * target
        for row in rows:
            if cancelled is not None and cancelled():
                raise SearchCancelled()
            if str(row[0]) == query[0] and row[1] == query[1]:
                wid, page, dim, blob = row
                if dim != target or not isinstance(blob, bytes) or len(blob) != expected_bytes:
                    continue
                try:
                    key = normalize_key((wid, page))
                except (TypeError, ValueError):
                    continue
                if allowed is not None and key not in allowed:
                    continue
                vec_block, valid = decode_vector_block((blob,), target, skip_invalid=True, np_mod=np_mod)
                if valid:
                    origin_vec = _prepare_query_vector(
                        vec_block[0] if np_mod is not None else vec_block, target, np_mod=np_mod)
                    break

    pool = omitted = 0
    seen = set()
    ranker = _TopKRanker(query, top_k, min_similarity, candidates)
    expected_bytes = 4 * target if target is not None else 0

    def process_chunk(chunk_items):
        nonlocal pool, omitted
        if not chunk_items:
            return
        if cancelled is not None and cancelled():
            raise SearchCancelled()
        blobs = [item[2] for item in chunk_items]
        vec_block, valid = decode_vector_block(blobs, target, skip_invalid=True, np_mod=np_mod)
        if not valid:
            return
        score_local = []
        score_keys = []
        score_gidx = []
        for out_pos, src_pos in enumerate(valid):
            gidx, key, _ = chunk_items[src_pos]
            if key in seen:
                raise ValueError('duplicate embedding identity')
            seen.add(key)
            if allowed is not None and key not in allowed:
                omitted += 1
                continue
            pool += 1
            if origin_vec is None or key == query:
                continue
            same_origin_work = key[0] == query[0]
            if candidates is not None and not same_origin_work and key[0] not in candidates:
                continue
            score_local.append(out_pos)
            score_keys.append(key)
            score_gidx.append(gidx)
        if score_local:
            indices_arg = None if len(score_local) == len(valid) else score_local
            scores = _score_block(vec_block, origin_vec, target, indices=indices_arg, np_mod=np_mod)
            ranker.add_scored_block(score_keys, score_gidx, scores, np_mod=np_mod)

    if target is not None:
        chunk_items = []
        for index, row in enumerate(rows):
            wid, page, dim, blob = row
            if dim != target or not isinstance(blob, bytes) or len(blob) != expected_bytes:
                continue
            try:
                key = normalize_key((wid, page))
            except (TypeError, ValueError):
                continue
            chunk_items.append((index, key, blob))
            if len(chunk_items) >= chunk_size:
                process_chunk(chunk_items)
                chunk_items.clear()
        if chunk_items:
            process_chunk(chunk_items)

    # If fewer than K candidates survived and a same-work page scored below
    # min_similarity, revisit filtered-out pages to compute exact below bound.
    if origin_vec is not None and target is not None and ranker.needs_below_revisit():
        revisit_items = []

        def process_revisit(items):
            if not items:
                return
            if cancelled is not None and cancelled():
                raise SearchCancelled()
            blobs = [item[1] for item in items]
            vec_block, valid = decode_vector_block(blobs, target, skip_invalid=True, np_mod=np_mod)
            if not valid:
                return
            scores = _score_block(vec_block, origin_vec, target, np_mod=np_mod)
            if np_mod is not None and hasattr(scores, 'dtype'):
                below_mask = scores < min_similarity
                if bool(np_mod.any(below_mask)):
                    max_below = scores[below_mask].max()
                    pos = int(np_mod.flatnonzero(below_mask & (scores == max_below))[0])
                    ranker.update_below(float(max_below), items[valid[pos]][0])
            else:
                for pos, score in enumerate(scores):
                    if score < min_similarity:
                        ranker.update_below(score, items[valid[pos]][0])

        for index, row in enumerate(rows):
            wid, page, dim, blob = row
            if dim != target or not isinstance(blob, bytes) or len(blob) != expected_bytes:
                continue
            try:
                key = normalize_key((wid, page))
            except (TypeError, ValueError):
                continue
            if ((allowed is not None and key not in allowed)
                    or key[0] == query[0] or key[0] in candidates):
                continue
            revisit_items.append((index, blob))
            if len(revisit_items) >= chunk_size:
                process_revisit(revisit_items)
                revisit_items.clear()
        if revisit_items:
            process_revisit(revisit_items)

    return ranker.finalize(pool, origin_vec is not None,
                           omitted=omitted if allowed is not None else None)


class SavedSimilaritySource:
    """Explicit standalone copied SQLite, fingerprinted; no original DB writer.

    A changed copy, WAL/journal, links or unsupported schema fails closed.
    Open only per request so reads can run in a UI worker thread. Callers must
    supply an authorized static copy, never create a copy from a live DB here.
    """
    def __init__(self, db_path):
        self.path = Path(db_path)
        if not self.path.is_absolute():
            raise SimilaritySourceError()
        self._lock = RLock()
        self._seq_lock = Lock()
        self._search_seq = 0
        self._closed = False
        self._cache = None
        self._cache_max_bytes = DEFAULT_CACHE_MAX_BYTES
        self._signature = self._fingerprint()

    def _fingerprint(self, *, cancelled=None):
        _safe_path(self.path, file=True)
        if not self.path.is_file() or any(Path(str(self.path) + s).exists() for s in ('-wal', '-shm', '-journal')):
            raise SimilaritySourceError()
        before = self.path.stat()
        digest = hashlib.sha256()
        with self.path.open('rb') as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b''):
                if cancelled is not None and cancelled():
                    raise SearchCancelled()
                digest.update(block)
        after = self.path.stat()
        if (before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_ino, after.st_size, after.st_mtime_ns):
            raise SimilaritySourceError()
        return after.st_ino, after.st_size, after.st_mtime_ns, digest.digest()

    def _check_fingerprint(self, cancelled=None):
        if cancelled is None:
            return self._fingerprint()
        try:
            return self._fingerprint(cancelled=cancelled)
        except TypeError:
            return self._fingerprint()

    def _next_search_seq(self) -> int:
        seq_lock = getattr(self, '_seq_lock', None)
        if seq_lock is None:
            seq_lock = Lock()
            self._seq_lock = seq_lock
        with seq_lock:
            seq = getattr(self, '_search_seq', 0) + 1
            self._search_seq = seq
            return seq

    def search(self, work_id, page=1, *, candidate_work_ids=None,
               allowed_page_keys=None, verified_only=False, cancelled=None):
        if verified_only and allowed_page_keys is None:
            raise SimilaritySourceError()
        return self._search(normalize_key((work_id, page)), candidate_work_ids=candidate_work_ids,
                            allowed_page_keys=allowed_page_keys, verified_only=verified_only,
                            cancelled=cancelled)

    def search_author(self, work_ids, representative_id, *, candidate_work_ids=None,
                      allowed_page_keys=None, verified_only=False, cancelled=None):
        """Original author-card query: prefer an embedded first page, not p2."""
        if verified_only and allowed_page_keys is None:
            raise SimilaritySourceError()
        work_ids = tuple(str(value) for value in work_ids)
        representative_id = str(representative_id)
        if not work_ids or representative_id not in work_ids:
            raise ValueError('invalid author similarity origin')
        return self._search((representative_id, 1), author_ids=work_ids,
                            candidate_work_ids=candidate_work_ids, allowed_page_keys=allowed_page_keys,
                            verified_only=verified_only, cancelled=cancelled)

    def _build_cached_kind(self, connection, kind: str, *, cancelled=None):
        dim_counts = Counter()
        for dim, cnt in connection.execute(
                'SELECT dim, COUNT(*) FROM work_embeddings WHERE kind=? AND model=? '
                'GROUP BY dim ORDER BY MIN(rowid)', (kind, MODEL)):
            if type(dim) is int and dim > 0:
                dim_counts[dim] = cnt
        if not dim_counts:
            return _CachedKindIndex(0, (), np_mod=_numpy())
        target = max(dim_counts, key=dim_counts.get)
        max_bytes = getattr(self, '_cache_max_bytes', DEFAULT_CACHE_MAX_BYTES)
        if dim_counts[target] * target * 4 > max_bytes:
            return None
        np_mod = _numpy()
        expected_bytes = 4 * target
        cursor = connection.execute(
            'SELECT work_id,page,dim,vec FROM work_embeddings WHERE kind=? AND model=? ORDER BY work_id,page',
            (kind, MODEL))
        blocks = []
        seen = set()
        base_index = 0
        while True:
            if cancelled is not None and cancelled():
                raise SearchCancelled()
            batch = cursor.fetchmany(DEFAULT_CHUNK_ROWS)
            if not batch:
                break
            valid_keys = []
            valid_blobs = []
            for wid, page, dim, blob in batch:
                if dim != target or not isinstance(blob, bytes) or len(blob) != expected_bytes:
                    continue
                try:
                    key = normalize_key((wid, page))
                except (TypeError, ValueError):
                    continue
                valid_keys.append(key)
                valid_blobs.append(blob)
            if not valid_blobs:
                continue
            vec_block, valid_idx = decode_vector_block(
                valid_blobs, target, skip_invalid=True, np_mod=np_mod)
            if not valid_idx:
                continue
            kept_keys = tuple(valid_keys[i] for i in valid_idx)
            for key in kept_keys:
                if key in seen:
                    raise ValueError('duplicate embedding identity')
                seen.add(key)
            blocks.append((kept_keys, vec_block, base_index))
            base_index += len(kept_keys)
        return _CachedKindIndex(target, blocks, np_mod=np_mod)

    def _search(self, origin, *, author_ids=None, candidate_work_ids=None,
                allowed_page_keys=None, verified_only=False, cancelled=None):
        if allowed_page_keys is not None:
            allowed_page_keys = _normalize_allowed(allowed_page_keys)
        if candidate_work_ids is not None:
            candidate_work_ids = frozenset(str(wid) for wid in candidate_work_ids)
        my_seq = self._next_search_seq()

        def is_cancelled():
            return (self._closed or getattr(self, '_search_seq', my_seq) != my_seq
                    or (cancelled is not None and cancelled()))

        with self._lock:
            if self._closed:
                raise SimilaritySourceError()
            if is_cancelled():
                raise SearchCancelled()
            if self._check_fingerprint(cancelled=is_cancelled) != self._signature:
                raise SimilaritySourceError()
            connection = None
            try:
                connection = sqlite3.connect(sqlite_readonly_uri(self.path, immutable=True), uri=True)
                connection.execute('PRAGMA query_only=ON')
                columns = {r[1] for r in connection.execute('PRAGMA table_info(work_embeddings)')}
                if not {'work_id', 'page', 'kind', 'model', 'dim', 'vec'} <= columns:
                    raise SimilaritySourceError()
                if author_ids is not None:
                    embedded = {str(row[0]) for row in connection.execute(
                        "SELECT DISTINCT work_id FROM work_embeddings WHERE page=1 AND model=? AND kind IN ('composition','style')",
                        (MODEL,))}
                    if allowed_page_keys is not None:
                        embedded.intersection_update(str(wid) for wid, page in allowed_page_keys if page == 1)
                    chosen = (origin[0] if origin[0] in embedded else
                              next((wid for wid in author_ids if wid in embedded), origin[0]))
                    origin = (chosen, 1)

                def find(kind):
                    if verified_only:
                        cached = getattr(self, '_cache', None)
                        cache_key = (self._signature, kind)
                        if cached is not None and cached[0] == cache_key:
                            return cached[1].search(
                                origin, candidate_work_ids=candidate_work_ids,
                                allowed_page_keys=allowed_page_keys, cancelled=is_cancelled)
                        self._cache = None
                        built = self._build_cached_kind(connection, kind, cancelled=is_cancelled)
                        if built is not None:
                            self._cache = (cache_key, built)
                            return built.search(
                                origin, candidate_work_ids=candidate_work_ids,
                                allowed_page_keys=allowed_page_keys, cancelled=is_cancelled)

                        class Rows:
                            def __iter__(self):
                                cursor = connection.execute(
                                    'SELECT work_id,page,dim,vec FROM work_embeddings WHERE kind=? AND model=? ORDER BY work_id,page',
                                    (kind, MODEL))
                                while True:
                                    batch = cursor.fetchmany(DEFAULT_CHUNK_ROWS)
                                    if not batch:
                                        break
                                    yield from batch
                        return search_similar_encoded(
                            Rows(), origin, candidate_work_ids=candidate_work_ids,
                            allowed_page_keys=allowed_page_keys, cancelled=is_cancelled)
                    rows = connection.execute(
                        'SELECT work_id,page,dim,vec FROM work_embeddings WHERE kind=? AND model=? ORDER BY work_id,page',
                        (kind, MODEL)).fetchall()
                    keys, matrix = decode_embeddings_pages(rows)
                    return search_similar(keys, matrix, origin, candidate_work_ids=candidate_work_ids,
                                          allowed_page_keys=allowed_page_keys)

                result = find('composition')
                kind = 'composition'
                if result['status'] == STATUS_NO_QUERY_EMBEDDING:
                    result = find('style')
                    kind = 'style'
                if is_cancelled():
                    raise SearchCancelled()
                if self._check_fingerprint(cancelled=is_cancelled) != self._signature:
                    raise SimilaritySourceError()
                result = dict(result, kind=kind)
                return (origin[0], result) if author_ids is not None else result
            except SearchCancelled:
                raise
            except (sqlite3.Error, OSError, ValueError):
                raise SimilaritySourceError() from None
            finally:
                if connection is not None:
                    connection.close()

    def close(self):
        with self._lock:
            self._closed = True
            self._cache = None
