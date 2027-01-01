"""Offline synthetic warm-cache measurement; requires an empty S: subdirectory."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import statistics
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'tests')]

from pixivvault_nicegui.local_media_adapter import ReadonlyLocalMediaCatalog
from pixivvault_nicegui.shared_image_cache import DiskThumbnailCache, SharedImageCache
from test_local_thumb_cache_opt2 import _jpeg_bytes, _snapshot


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--dir', type=Path, required=True)
    args = parser.parse_args()
    root = args.dir.absolute()
    if root.drive.upper() != 'S:' or root.exists():
        raise ValueError('use a new S: directory')
    root.mkdir(parents=True)
    folder = root / 'media' / 'Author(12)'
    folder.mkdir(parents=True)
    ids = [str(101 + i) for i in range(24)]
    image = _jpeg_bytes((100, 140, 180), size=(640, 480), pad_comment=256 * 1024)
    for wid in ids:
        (folder / f'Art({wid})_1.jpg').write_bytes(image)
    disk = DiskThumbnailCache(root / 'disk', max_bytes=64 * 1024 * 1024)
    shared = SharedImageCache(max_bytes=64 * 1024 * 1024, disk=disk)
    snapshot = _snapshot(ids)
    disk_hits = []
    disk_get = disk.get
    def counted_get(identity):
        result = disk_get(identity)
        if result is not None:
            disk_hits.append(1)
        return result
    disk.get = counted_get
    try:
        def measure():
            catalog = ReadonlyLocalMediaCatalog(root / 'media', snapshot)
            catalog.configure_cache(shared)
            try:
                catalog._ensure_index()
                start = time.perf_counter()
                with ThreadPoolExecutor(max_workers=8) as pool:
                    blobs = list(pool.map(lambda wid: catalog.get(wid, 0, 'thumb'), ids))
                return (time.perf_counter() - start) * 1000, tuple(blob.data for blob in blobs)
            finally:
                catalog.close()
        cold_ms, expected = measure()
        samples = []
        for _ in range(5):
            before = len(disk_hits)
            elapsed, blobs = measure()
            if blobs != expected:
                raise AssertionError('warm output differs from cold output')
            if len(disk_hits) - before != len(ids):
                raise AssertionError('warm measurement did not use disk cache for every item')
            samples.append(elapsed)
        print(json.dumps(dict(count=len(ids), source_bytes=len(image), width=640, height=480,
                              threads=8, warm_runs=len(samples), disk_hits_per_warm_run=len(ids), cold_ms=round(cold_ms, 2),
                              warm_ms=[round(x, 2) for x in samples],
                              warm_median_ms=round(statistics.median(samples), 2))))
    finally:
        shared.close()


if __name__ == '__main__':
    main()
