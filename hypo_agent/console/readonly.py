"""Run console reads against a separate SQLite snapshot."""
from copy import copy

DIRECTORY_SOURCES = ('persons', 'nodes', 'places')


def directory_revision(store):
    if store.depth:
        return None
    return tuple(store.cache_revision(source) for source in DIRECTORY_SOURCES)


async def read_console(ctx, query, *args, **kwargs):
    store = ctx.store
    cache = vars(store).setdefault('_console_presentation_cache', {})
    revision = directory_revision(store)

    async def read(revision, cached):
        view = copy(ctx)

        def run(db):
            db.execute('BEGIN')
            reader = store.readonly_snapshot(db)
            reader._console_directory_revision = revision
            reader._console_directory_used = False
            reader._console_presentation_cache = {'directory': cached} if cached is not None else {}
            view.store, view.config = reader, copy(ctx.config)
            view.config.store = reader
            return (
                query(view, *args, **kwargs),
                reader._console_presentation_cache.get('directory'),
                reader._console_directory_used,
            )

        return await store.run_readonly(run)

    cached = cache.get('directory')
    result, directory, used = await read(revision, cached)
    if revision is not None:
        if revision == directory_revision(store):
            if directory is not None:
                cache['directory'] = directory
        elif used:
            # A directory write overlapped the snapshot. Re-read without the shared cache.
            result, _, _ = await read(None, None)
    return result
