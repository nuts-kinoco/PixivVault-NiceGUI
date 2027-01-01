"""Read-only capacity measurement of verified active managed illustrations."""

def measure_managed_capacities(owner, author_ids):
    author_ids=tuple(author_ids)
    if len(author_ids)>50 or len(set(author_ids))!=len(author_ids):
        raise ValueError('invalid capacity targets')
    before=owner._generations.entries()
    reader=getattr(owner, 'saved_receipts_with_dates_tolerant', owner.saved_receipts_with_dates)
    receipts=reader()
    targets=set(author_ids); totals={};failed=set()
    archives = set()
    storage = getattr(owner, 'author_storage', None)
    # The tolerant catalog can omit an entire unreadable work. Recover only its
    # authenticated receipt metadata to identify the author; never publish a
    # partial sum when the author cannot be established.
    verify_receipt = getattr(owner, '_verify_receipt', None)
    if verify_receipt is not None:
        seen={receipt['work_id'] for _,receipt,_,_ in receipts}
        for wid in set(before) - seen:
            entry = before[wid]
            receipt, digest, _, _ = verify_receipt(
                entry['relative_receipt'], verify_pages=False, allow_missing_pages=True,
            )
            if receipt['work_id'] != wid or digest != entry['sha256']:
                raise ValueError('unreadable active work')
            author=receipt['author_id']
            if author in targets:
                failed.add(author)
    for relative,receipt,digest,_ in receipts:
        author=receipt['author_id']
        if author not in targets:continue
        try:
            binding = storage.binding(author, digest) if storage else None
            if binding and hasattr(binding, 'stores'):
                for number, store in enumerate(binding.stores):
                    path = storage.checked_location(binding, number)
                    if store.archive_stamp:
                        if path in archives:
                            continue
                        archives.add(path)
                    totals[author] = totals.get(author, 0) + path.stat().st_size
                continue
            if binding and binding[0].lower().endswith('.zip'):
                path = storage.location(binding, 0)
                if path not in archives:
                    totals[author] = totals.get(author, 0) + path.stat().st_size
                    archives.add(path)
                continue
            measured_author,size=owner.measure_active_receipt_bytes(relative,digest)
            if measured_author!=author:raise ValueError('author changed')
            totals[author]=totals.get(author,0)+size
        except Exception:
            failed.add(author)
    if owner._generations.entries()!=before:
        raise ValueError('active generation changed')
    return {author:value for author,value in totals.items() if author not in failed}, tuple(sorted(failed)), before
