import hashlib

from hypo_agent.schema import Bootstrap, NodeCard, guide_scopes
from hypo_agent.archive.guidance import (
    INLINE_GUIDE_CHARS, POLICY_PREFIX, distributable, node_scope_ids, private_director_node, private_node_guide,
)
from .instructions import render_instructions
from .prompts import prompts_dir
from .tool_notes import TOOLS_BY_KIND


def guide_text(guide):
    if len(guide.body or guide.summary or "") > INLINE_GUIDE_CHARS:
        heading = f"{guide.title[:48] or guide.id}（archive.read id={POLICY_PREFIX}{guide.id}，详情按需查阅）"
        hard = guide.parameters.reply_rules if guide.parameters else None
        return "\n".join([heading, *(hard or [])])
    if not guide.title and guide.summary is None and guide.parameters is None:
        return guide.body
    params = guide.parameters.model_dump_json(exclude_none=True) if guide.parameters else ""
    heading = f"{guide.title}（{guide.id}）"
    body = guide.body
    if not body and guide.summary:
        heading += " 摘要"
        body = guide.summary
    return "\n".join(part for part in (heading, body, params) if part)


LANE_PREFIX = "nd_director_lane_"
LANE_SCOPE = "主任分身：只处理按场所分到本道的群聊和外部会话，与主任同权；本人私聊和内部事务由主任处理。"


def is_lane(node) -> bool:
    return node.id.startswith(LANE_PREFIX)


def same_line(store, node_id: str, owner_id: str) -> bool:
    """A node may act on tasks it owns. Only the primary director (the owner's own line) may also act
    on a group lane's task; a group lane never touches the primary director's or another lane's work."""
    if node_id == owner_id:
        return True
    node, owner = store.nodes.get(node_id), store.nodes.get(owner_id)
    return bool(node and owner and node.kind == "director" and not is_lane(node) and is_lane(owner))


def lane_key(ctx, place_key: str) -> str:
    """Normalize both views of the same conversation (owner mirror and assistant account) to one key."""
    from hypo_agent.shared.paired_places import paired_assistant_place
    return paired_assistant_place(ctx, place_key) or place_key


class Nodes:
    is_lane = staticmethod(is_lane)

    def __init__(self, ctx):
        self.ctx = ctx
        self._lanes_version = None
        self._guide_revision = self._guides = None

    def director(self) -> NodeCard:
        """The primary director: owner conversations, internal work and fallbacks."""
        directors = [n for n in self.ctx.store.nodes.list() if n.kind == "director" and not is_lane(n)]
        if len(directors) != 1:
            raise ValueError("必须恰有一个主任节点")
        return directors[0]

    def lanes(self) -> list[NodeCard]:
        """Active director lanes for the configured count, created or parked as the config changes."""
        ctx = self.ctx
        count = ctx.config.current.routing.director_lanes
        version = (ctx.config.version, count)
        if self._lanes_version != version:
            self._sync_lanes(count)
            self._lanes_version = version
        lanes = [ctx.store.nodes.get(f"{LANE_PREFIX}{index}") for index in range(1, count + 1)]
        return [lane for lane in lanes if lane is not None]

    def _sync_lanes(self, count):
        store = self.ctx.store
        primary = self.director()
        with store.transaction():
            for index in range(1, max(count, 4) + 1):
                node_id = f"{LANE_PREFIX}{index}"
                current = store.nodes.get(node_id)
                if index <= count:
                    wanted = (current or NodeCard(id=node_id, name=f"主任（分道 {index}）", kind="director",
                                                  scope=LANE_SCOPE)).model_copy(update={
                        "state": "active", "parent_id": primary.id, "base_labels": list(primary.base_labels)})
                    if wanted != current:
                        store.nodes.put(wanted)
                elif current is not None and current.state != "dormant":
                    store.nodes.put(current.model_copy(update={"state": "dormant"}))

    def director_for(self, place_key: str | None) -> NodeCard:
        """Pick the director line for a conversation; the same place always maps to the same lane."""
        ctx = self.ctx
        primary = self.director()
        if not place_key or ctx.is_owner_place(place_key):
            return primary
        lanes = self.lanes()
        if not lanes:
            return primary
        digest = hashlib.sha256(lane_key(ctx, place_key).encode()).digest()
        return lanes[int.from_bytes(digest[:8], "big") % len(lanes)]

    def node_scopes(self, node: NodeCard) -> set[str]:
        """Lanes share the primary director's node-scoped guides."""
        return {f"node:{item}" for item in node_scope_ids(self.ctx.store, node)}

    def bootstrap(self, node: NodeCard) -> Bootstrap:
        global_guides, node_guides = [], []
        node_scopes = self.node_scopes(node)
        store = self.ctx.store
        revision = store.cache_revision("guides") if hasattr(store, "cache_revision") else None
        if revision is None or revision != self._guide_revision:
            self._guides = [(guide, guide_scopes(guide), guide_text(guide))
                            for guide in store.guides.list(limit=None)]
            self._guide_revision = revision
        # Recheck current scopes and evidence labels even on a cache hit.
        for guide, scopes, text in self._guides:
            is_node = bool(node_scopes.intersection(scopes))
            if not (is_node or "global" in scopes):
                continue
            if not distributable(self.ctx, guide):
                if private_node_guide(guide, private_director_node(self.ctx, node)):
                    node_guides.append(f"{POLICY_PREFIX}{guide.id}（仅在本人私聊派送列出时查阅）")
                continue
            if is_node:
                node_guides.append(text)
            elif "global" in scopes:
                global_guides.append(text)
        guides = global_guides + node_guides
        return Bootstrap(node=node, guides=guides, tools=list(TOOLS_BY_KIND[node.kind]),
                         instructions=render_instructions(node, guides, prompts_dir(self.ctx.config)))


def build(ctx):
    return Nodes(ctx)
