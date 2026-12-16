"""空资料库在装配时导入，后续资料由本人显式导入。"""
from pathlib import Path

from hypo_agent.brand import profile_path
from hypo_agent.schema import AgentError, NodeCard, Person, new_id
from hypo_agent.seed.files import SEED_TABLES, load_seed
from hypo_agent.seed.service import SeedService


def initial_records(directory, *, external):
    directory = Path(directory)
    if external and not directory.exists():
        records = {table: {} for table in SEED_TABLES}
    else:
        records = load_seed(directory)
    if external and not any(person.is_owner for person in records["persons"].values()):
        owner = Person(id=new_id("ps"), name="本人", is_owner=True, global_level=4,
                       accounts=[{"channel_id": "console", "account": "console-owner"}])
        records["persons"][owner.id] = owner
    directors = [node for node in records["nodes"].values()
                 if node.kind == "director" and not node.id.startswith("nd_director_lane_")]
    if len(directors) > 1:
        raise AgentError("invalid_request", "seed 中只能配置一位主任（director）")
    if not directors:
        director = NodeCard(id=new_id("nd"), name="主任", kind="director",
                            scope="接收本人的请求并协调需要跟进的事项。",
                            places=["console:owner"], base_labels=[{"info_class": "unclassified"}])
        records["nodes"][director.id] = director
    return records


def import_seed(ctx):
    with ctx.store.transaction():
        if any(getattr(ctx.store, table).list(limit=1) for table in SEED_TABLES):
            return
        external = profile_path(Path(ctx.config.directory)).is_file()
        records = initial_records(ctx.config.current.runtime.seed_dir, external=external)
        SeedService(ctx.store, config_version=ctx.config.version,
                    info_class_names=ctx.config.current.gate.info_class_names).apply_records(records)
        ctx.store.db.execute("INSERT OR REPLACE INTO meta VALUES('seeded','yes')")
