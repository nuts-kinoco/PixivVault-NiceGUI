"""Synthetic archive/cache timing only; no browser, real library or network.

Run with the approved S: Python and TEMP/TMP on S:, with src in PYTHONPATH.
The existing on-demand provider is the comparison route, not a native UI
A/B: the old viewer can also warm its next page with a browser-side request.
"""
import argparse
from pathlib import Path
import hashlib
from io import BytesIO
import json
import random
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from zipfile import ZIP_STORED, ZipFile

from PIL import Image

from pixivvault_nicegui.library_media_registry import LibraryImageRegistry
from pixivvault_nicegui.library_models import LibrarySnapshot, LibraryWork
from pixivvault_nicegui.local_media_adapter import ReadonlyLocalMediaCatalog
from pixivvault_nicegui.media import DemoImageCatalog
from pixivvault_nicegui.models import Artwork
from pixivvault_nicegui.shared_image_cache import SharedImageCache


def elapsed(call):
    start = perf_counter_ns()
    result = call()
    return (perf_counter_ns() - start) / 1_000_000, result


def compare(root, snapshot, samples):
    measurements = {mode: {'first': [], 'next': [], 'back': []}
                    for mode in ('existing_on_demand', 'shelf_neighbor_warm')}
    etags = {}
    for ix in range(samples):
        for mode in tuple(measurements)[::(1 if ix % 2 == 0 else -1)]:
            cache = SharedImageCache(max_bytes=32 * 1024 * 1024)
            registry = LibraryImageRegistry(DemoImageCatalog(()), shared_cache=cache)
            catalog = ReadonlyLocalMediaCatalog(root, snapshot)
            registry.publish(catalog, None)
            pin = registry.acquire()
            try:
                series = measurements[mode]
                duration, first = elapsed(lambda: pin.get('101', 0))
                series['first'].append(duration)
                if mode == 'shelf_neighbor_warm':
                    assert pin.warm_shelf_page('101', 1, lambda: True)
                    assert catalog.peek('101', 1, 'view') is not None
                duration, nxt = elapsed(lambda: pin.get('101', 1))
                series['next'].append(duration)
                duration, back = elapsed(lambda: pin.get('101', 0))
                series['back'].append(duration)
                assert first.etag == back.etag and first.etag != nxt.etag
                etags[mode] = (first.etag, nxt.etag)
            finally:
                pin.close()
                registry.close()
                cache.close()
    assert len(set(etags.values())) == 1
    return {mode: {key + '_ms_median': round(median(values), 3)
                   for key, values in series.items()} for mode, series in measurements.items()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--temp-root', required=True, type=Path)
    parser.add_argument('--samples', type=int, default=12)
    args = parser.parse_args()
    if args.samples < 2:
        parser.error('at least two samples required')
    with TemporaryDirectory(prefix='pv-shelf-timing-', dir=args.temp_root) as temp:
        root = Path(temp)
        archive = root / 'Author(12).zip'
        random_bytes = random.Random(33)
        with ZipFile(archive, 'w', compression=ZIP_STORED) as out:
            for page in range(3):
                img = Image.frombytes('RGB', (960, 720), random_bytes.randbytes(960 * 720 * 3))
                buf = BytesIO()
                img.save(buf, format='PNG')
                out.writestr(f'Art(101)/101_p{page}.png', buf.getvalue())
        before = hashlib.sha256(archive.read_bytes()).hexdigest()
        snapshot = LibrarySnapshot((LibraryWork(
            Artwork('101', 'Art', 'Author', author_id='12', page_count=3), '12'),))
        result = compare(root, snapshot, args.samples)
        assert hashlib.sha256(archive.read_bytes()).hexdigest() == before
        print(json.dumps({'fixture': 'ZIP / 1 author / 1 work / 3 PNGs / 960x720',
                          'samples_per_mode': args.samples, 'same_read_etags': True,
                          'archive_unchanged': True, 'measurements': result}, indent=2))


if __name__ == '__main__':
    main()
