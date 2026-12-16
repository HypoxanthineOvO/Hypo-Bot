"""seed 的八类资料；运行数据不从文件恢复。"""
from pathlib import Path
import yaml
from pydantic import ValidationError
from hypo_agent.schema import AgentError, now
from hypo_agent.store.tables import TABLES

SEED_TABLES = ("persons", "nodes", "rules", "places", "objects", "guides", "quotes", "state_refs")
RUNTIME_FIELDS = {"nodes": {"seen_labels", "session_ref"}, "state_refs": {"last_read_at"}}
REVISION_FIELDS = {"objects": {"version", "updated_at"}, "guides": {"version", "confirmed_at"}}


def portable(table, obj):
    return obj.model_dump(mode="json", exclude=RUNTIME_FIELDS.get(table, set()))


def comparable(table, obj):
    return {key: value for key, value in portable(table, obj).items()
            if key not in REVISION_FIELDS.get(table, set())}


def load_seed(directory):
    root = Path(directory)
    if not root.is_dir():
        raise AgentError("invalid_request", f"seed 目录不存在：{root.resolve()}；请准备资料或检查 seed_dir 配置")
    result = {table: {} for table in SEED_TABLES}
    paths = sorted([*root.glob("*.yaml"), *root.glob("*.yml")])
    for path in paths:
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError) as exc:
            raise AgentError("invalid_request", f"{path.name} 无法读取或 YAML 不正确") from exc
        if not isinstance(data, dict):
            raise AgentError("invalid_request", f"{path.name} 顶层须为资料类型和条目列表")
        for table, records in data.items():
            if table not in SEED_TABLES or not isinstance(records, list):
                raise AgentError("invalid_request", f"{path.name} 含未知资料类型或非列表条目")
            model, key = TABLES[table]
            for record in records:
                if not isinstance(record, dict):
                    raise AgentError("invalid_request", f"{path.name} 的条目须为字段表")
                values = {k: v for k, v in record.items() if k not in RUNTIME_FIELDS.get(table, set())}
                if table in REVISION_FIELDS:
                    values.setdefault("version", 1)
                    stamp = "updated_at" if table == "objects" else "confirmed_at"
                    values.setdefault(stamp, now())
                try:
                    obj = model.model_validate(values)
                except ValidationError as exc:
                    fields = [".".join(map(str, error["loc"])) for error in exc.errors()]
                    raise AgentError("invalid_request", f"{path.name} 的 {table} 字段不正确：" + "、".join(fields)) from exc
                identifier = str(getattr(obj, key))
                if identifier in result[table]:
                    raise AgentError("duplicate", f"{path.name} 的 {table} 条目编号重复")
                result[table][identifier] = obj
    return result


def write_export(directory, tables):
    root = Path(directory)
    root.mkdir(parents=True, exist_ok=True)
    if any(root.iterdir()):
        raise AgentError("invalid_request", "导出目录必须为空，避免覆盖文件或留下旧条目")
    for table in SEED_TABLES:
        (root / f"{table}.yaml").write_text(
            yaml.safe_dump({table: tables.get(table, [])}, allow_unicode=True, sort_keys=False), encoding="utf-8")
