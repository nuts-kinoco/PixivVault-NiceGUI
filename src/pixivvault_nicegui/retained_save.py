"""Application-wide, read-only decision for a verified save in an older location.

A retained proof never supplies the active writer's CAS predecessor or a new job.
"""


class RetainedAlreadySaved(ValueError):
    """Verified output already exists; no new save was admitted."""


def retained_save(services, kind, work_id, author_id, *, page_count=None,
                  illustration_type=None, output_format=None, update_date=None,
                  chapter_ids=(), allow_archive_only=True):
    if kind == 'illustration':
        history = getattr(services, '_native_saved_artworks', None)
        if (history is None or not history.previous_parents
                or type(page_count) is not int or page_count < 1
                or type(illustration_type) is not int or illustration_type not in (0, 1)):
            return None
        return history.reusable_artwork(work_id, author_id, page_count, illustration_type,
                                        update_date=update_date or None,
                                        allow_archive_only=allow_archive_only)
    if kind == 'novel':
        history = getattr(services, '_retained_novels', None)
        if history is None or not output_format:
            return None
        previous = history.current(getattr(services, 'novel_jobs', None), work_id,
                                   output_format, chapter_ids=chapter_ids)
        if previous:
            saved = previous[1]
            if (saved.author_id == author_id and saved.work_id == work_id
                    and saved.output_format == output_format):
                return saved
    if kind == 'ugoira':
        history = getattr(services, '_retained_ugoira', None)
        if history is None or not output_format:
            return None
        previous = history.current(getattr(services, 'ugoira', None), work_id, output_format)
        if previous:
            saved = previous[1]
            spec = saved['spec']
            if (spec['author_id'] == author_id and spec['work_id'] == work_id
                    and spec['output'] == output_format
                    and (not update_date or spec.get('update_date') == update_date)):
                return saved
    return None


def has_accepted_operation(owner, operation_id):
    """Let the owning queue validate an exact retry instead of denying it as a new save."""
    snapshot = getattr(owner, 'snapshot', None)
    operation_ids = getattr(owner, 'operation_ids', None)
    return bool(callable(snapshot) and callable(operation_ids) and any(
        operation_id in operation_ids(job.job_id) for job in snapshot()))
