"""把调用绑定到登记时的后端；指纹只存于核心 meta，不改变工具或调用协议。"""
from hashlib import sha256
import json

from hypo_agent.core.labels import unique
from hypo_agent.schema.base import READONLY_PRIVATE


def fingerprint(cap, fixture_dir):
    contract = [cap.id, cap.transport.model_dump(mode="json"), cap.effect, cap.supports_status_query,
                cap.input_schema, cap.output_schema, str(fixture_dir) if cap.transport.type == "fixture" else None]
    payload = json.dumps(contract, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return "v1:" + sha256(payload.encode()).hexdigest()


def cap_key(call):
    return "cap_backend:" + call.id


def pinned_backend(ctx, call):
    row = ctx.store.db.execute("SELECT value FROM meta WHERE key=?", (cap_key(call),)).fetchone()
    return row[0] if row else None


def pin_backend(ctx, call, cap):
    ctx.store.db.execute("INSERT OR IGNORE INTO meta(key,value) VALUES(?,?)", (cap_key(call),
        fingerprint(cap, ctx.config.current.runtime.fixtures_dir)))


def same_backend(ctx, call, cap):
    saved = pinned_backend(ctx, call)
    if saved is None:
        # 旧记录没有后端指纹；仅允许旧 fixture 调用沿用 fixture，不接真实服务。
        return (cap.transport.type == "fixture"
                and not any(label.info_class == READONLY_PRIVATE for label in call.labels))
    return saved == fingerprint(cap, ctx.config.current.runtime.fixtures_dir)


def add_call_labels(call, cap):
    call.labels = unique([*call.labels, *(label.model_copy(update={"node_id": label.node_id or call.from_node})
                                        for label in cap.labels)])
