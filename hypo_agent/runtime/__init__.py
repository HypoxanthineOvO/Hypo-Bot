from .backend import RuntimeBackend, create_backend
from .worker import WorkerManager


class Runtime:
    from .execution import deliver, start, stop, run_once, _worker, _finish, _batch_done, settle_batch
    from .processing import _execute, _failed, _notify, _execute_lightweight
    from .context_inject import attach_prior_reply, peer_image_remaining
    from .outputs import _consume
    from .activity import activity_module
    from .journal import rebuild_delivery as _rebuild_delivery
    from .cancellation import cancel, _terminate, _isolate, _close_asks, _resume_closures, _resume_fences
    from .cancellation import wake_superseded, retire_superseded
    from .maintenance import rotate_idle_sessions

    def __init__(self, ctx):
        self.ctx = ctx
        self.workers = {}
        self.lightweight = {}
        self.typing_turns = {}
        self.typing_tasks = {}
        self.end_locks = {}
        self.isolation_locks = {}
        self.monitor = None
        self.supersession_task = None
        self.backend: RuntimeBackend = create_backend(ctx)
        self.worker_manager = WorkerManager(ctx, pi_client=getattr(self.backend, "client", None))
        ctx.worker_manager = self.worker_manager
        ctx.ask_hooks.append(self.worker_manager.on_ask_answered)

    @property
    def backend_name(self):
        from .activity import backend_identity
        return backend_identity(self.backend)[0]

    @property
    def impl(self):
        from .activity import backend_identity
        return backend_identity(self.backend)[1]

    @property
    def tools_via(self):
        return self.backend.tools_via

    async def ensure(self, node, bootstrap):
        return await self.backend.ensure(node, bootstrap)

    async def submit(self, session_ref, delivery):
        return await self.backend.submit(session_ref, delivery)

    async def has_delivery(self, session_ref, dlv_id):
        return await self.backend.has_delivery(session_ref, dlv_id)

    def events(self, session_ref, after_seq):
        return self.backend.events(session_ref, after_seq)

    async def status(self, session_ref):
        return await self.backend.status(session_ref)

    async def rebuild(self, node, bootstrap):
        if not self.backend.manages_node_tokens:
            self.ctx.tools.revoke_node_token(node.id)
        ref = await self.backend.rebuild(node, bootstrap)
        current = self.ctx.store.nodes.get(node.id) or node
        current.session_ref, current.seen_labels = ref, []
        self.ctx.store.nodes.put(current)
        node.session_ref, node.seen_labels = ref, []
        return ref

    def set_mode(self, mode):
        self.backend.set_mode(mode)


def build(ctx):
    return Runtime(ctx)
