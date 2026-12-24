"""Ratchet for static imports between production packages. Uses only the standard library."""

from __future__ import annotations

import argparse
import ast
from collections import defaultdict
from dataclasses import dataclass
import json
import os
from pathlib import Path
from warnings import warn

ROOT = Path(__file__).resolve().parents[1]
BASELINE_PATH = Path(__file__).with_name("architecture_baseline.json")
PACKAGE_ROOTS = {"hypo_agent", "adapters"}
LAYER_0 = {"brand", "egress", "logging_setup", "schema", "shared", "timezones"}
LEGACY_PLUGINS = {"comms", "followup", "issues", "knowledge", "reports", "stickers"}
COMPOSITION = {"app", "cli", "core", "eval", "stack", "stack_config", "__main__"}
REFRESH_COMMAND = "python tests/test_architecture_boundaries.py --update-baseline"


def module_path(file: Path) -> str:
    parts = file.with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def package_bucket(module: str) -> str:
    parts = module.split(".")
    depth = 3 if parts[:2] == ["hypo_agent", "plugins"] else 2
    return ".".join(parts[:depth])


def plugin_name(bucket: str) -> str | None:
    package = bucket.removeprefix("hypo_agent.")
    if package == "plugins" or package in LEGACY_PLUGINS:
        return package
    if package.startswith("plugins."):
        return package.removeprefix("plugins.")
    return None


@dataclass(frozen=True)
class ImportEdge:
    file: str
    source: str
    target: str

    @property
    def key(self) -> str:
        return f"{self.file} -> {self.target}"


def import_targets(tree: ast.AST, package: str, modules: set[str]):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                parents = package.split(".")
                if node.level > len(parents):
                    continue
                base = ".".join(parents[:len(parents) - node.level + 1])
                if node.module:
                    base = f"{base}.{node.module}"
            else:
                base = node.module
            for alias in node.names:
                child = f"{base}.{alias.name}"
                yield child if child in modules else base


def scan_imports(root: Path) -> set[ImportEdge]:
    sources = sorted(
        path.relative_to(root)
        for package in PACKAGE_ROOTS
        for path in (root / package).rglob("*.py")
        if not {"tests", "__pycache__"}.intersection(path.relative_to(root).parts)
        and not path.name.startswith("test_")
        and path.name != "conftest.py"
    )
    modules = {module_path(file) for file in sources}
    # A directory without __init__.py can still be an importable namespace package.
    modules.update(".".join(parent.parts) for file in sources for parent in file.parents if parent.parts)
    edges = set()
    for file in sources:
        module = module_path(file)
        package = module if file.name == "__init__.py" else module.rpartition(".")[0]
        tree = ast.parse((root / file).read_text(encoding="utf-8"), filename=file.as_posix())
        for target in import_targets(tree, package, modules):
            if target.partition(".")[0] in PACKAGE_ROOTS and package_bucket(target) != package_bucket(module):
                edges.add(ImportEdge(file.as_posix(), module, target))
    return edges


def strongly_connected_components(graph: dict[str, set[str]]) -> list[set[str]]:
    """Tarjan's algorithm. Return only components that contain multiple packages."""
    index, lowlink = {}, {}
    stack, on_stack = [], set()
    components = []

    def visit(node):
        index[node] = lowlink[node] = len(index)
        stack.append(node)
        on_stack.add(node)
        for target in graph.get(node, ()):
            if target not in index:
                visit(target)
                lowlink[node] = min(lowlink[node], lowlink[target])
            elif target in on_stack:
                lowlink[node] = min(lowlink[node], index[target])
        if lowlink[node] == index[node]:
            component = set()
            while node not in component:
                member = stack.pop()
                on_stack.remove(member)
                component.add(member)
            if len(component) > 1:
                components.append(component)

    for node in graph:
        if node not in index:
            visit(node)
    return components


def collect_violations(root: Path = ROOT) -> dict[str, set[str]]:
    edges = scan_imports(root)
    violations = defaultdict(set)
    graph = defaultdict(set)
    for edge in edges:
        source, target = package_bucket(edge.source), package_bucket(edge.target)
        graph[source].add(target)
        if not source.startswith("hypo_agent"):
            continue
        source_package = source.removeprefix("hypo_agent.")
        source_plugin, target_plugin = plugin_name(source), plugin_name(target)
        target_is_layer_0 = target.removeprefix("hypo_agent.") in LAYER_0
        if target.partition(".")[0] == "adapters":
            violations["no_core_to_adapters"].add(edge.key)
        if source_package in LAYER_0 and not target_is_layer_0:
            violations["layer0_must_be_pure"].add(edge.key)
        if source_package == "store" and not target_is_layer_0:
            violations["store_must_be_leaf"].add(edge.key)
        if target_plugin and not source_plugin and source_package not in COMPOSITION and source != "hypo_agent":
            violations["core_must_not_import_plugins"].add(edge.key)
        if source_plugin and target_plugin and source_plugin != target_plugin:
            violations["plugins_must_be_isolated"].add(edge.key)

    # Freeze individual edges, so an added import inside an existing SCC still fails CI.
    component_for = {node: i for i, component in enumerate(strongly_connected_components(graph))
                     for node in component}
    for edge in edges:
        component = component_for.get(package_bucket(edge.source))
        if component is not None and component == component_for.get(package_bucket(edge.target)):
            violations["no_package_cycles"].add(edge.key)
    return dict(violations)


def load_baseline(path: Path = BASELINE_PATH) -> dict[str, set[str]]:
    return {rule: set(items) for rule, items in json.loads(path.read_text(encoding="utf-8")).items()}


def difference(left: dict[str, set[str]], right: dict[str, set[str]]) -> dict[str, set[str]]:
    return {rule: extra for rule, items in left.items() if (extra := items - right.get(rule, set()))}


def format_violations(violations: dict[str, set[str]]) -> str:
    return json.dumps({rule: sorted(items) for rule, items in violations.items()}, indent=2, sort_keys=True)


def update_baseline(current: dict[str, set[str]], path: Path = BASELINE_PATH) -> None:
    baseline = load_baseline(path)
    tightened = {rule: remaining for rule, items in baseline.items()
                 if (remaining := items & current.get(rule, set()))}
    if tightened != baseline:
        path.write_text(format_violations(tightened) + "\n", encoding="utf-8")


def test_architecture_boundaries_no_regression():
    current = collect_violations()
    if os.environ.get("HYPO_UPDATE_ARCHITECTURE_BASELINE") == "1":
        update_baseline(current)
    regressions = difference(current, load_baseline())
    assert not regressions, "新增架构边界违规，请检查导入关系：\n" + format_violations(regressions)


def test_architecture_baseline_is_tight():
    stale = difference(load_baseline(), collect_violations())
    if stale:
        warn(f"已有架构违规被修复。请运行 {REFRESH_COMMAND} 收紧基线。\n{format_violations(stale)}",
             stacklevel=1)


def test_architecture_rules_detect_relative_imports_and_edges_inside_a_cycle(tmp_path):
    sources = {
        "hypo_agent/schema/item.py": "from .. import store\nfrom adapters import fixture\n",
        "hypo_agent/store/__init__.py": "from ..runtime import engine\n",
        "hypo_agent/runtime/engine.py": "from ..schema import item\nfrom ..plugins import alpha\n",
        "hypo_agent/plugins/alpha.py": "def load():\n    from . import beta\n",
        "hypo_agent/plugins/beta.py": "",
        "adapters/fixture.py": "",
        "hypo_agent/runtime/tests/test_imports.py": "import adapters\n",
    }
    for filename, content in sources.items():
        path = tmp_path / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    adapter_edge = "hypo_agent/schema/item.py -> adapters.fixture"
    schema_edge = "hypo_agent/schema/item.py -> hypo_agent.store"
    store_edge = "hypo_agent/store/__init__.py -> hypo_agent.runtime.engine"
    runtime_edge = "hypo_agent/runtime/engine.py -> hypo_agent.schema.item"
    initial = collect_violations(tmp_path)
    assert initial == {
        "no_core_to_adapters": {adapter_edge},
        "layer0_must_be_pure": {adapter_edge, schema_edge},
        "store_must_be_leaf": {store_edge},
        "core_must_not_import_plugins": {"hypo_agent/runtime/engine.py -> hypo_agent.plugins.alpha"},
        "plugins_must_be_isolated": {"hypo_agent/plugins/alpha.py -> hypo_agent.plugins.beta"},
        "no_package_cycles": {schema_edge, store_edge, runtime_edge},
    }
    (tmp_path / "hypo_agent/schema/extra.py").write_text("import hypo_agent.runtime.engine\n", encoding="utf-8")
    edge = "hypo_agent/schema/extra.py -> hypo_agent.runtime.engine"
    assert difference(collect_violations(tmp_path), initial) == {
        "layer0_must_be_pure": {edge}, "no_package_cycles": {edge},
    }


def test_architecture_baseline_refresh_only_removes_resolved_violations(tmp_path):
    path = tmp_path / "baseline.json"
    rule = "no_core_to_adapters"
    retained = "hypo_agent/cli.py -> adapters.fixture"
    new = "hypo_agent/cli.py -> adapters.other"
    path.write_text(format_violations({rule: {retained, "hypo_agent/cli.py -> adapters.old"}}), encoding="utf-8")
    current = {rule: {retained, new}}
    update_baseline(current, path)
    assert load_baseline(path) == {rule: {retained}}
    assert difference(current, load_baseline(path)) == {rule: {new}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--update-baseline", action="store_true", required=True,
                        help="remove resolved violations from the existing baseline")
    parser.parse_args()
    current = collect_violations()
    update_baseline(current)
    if regressions := difference(current, load_baseline()):
        parser.exit(1, "新增架构边界违规：\n" + format_violations(regressions) + "\n")


# Anti-rigidity guard: user-facing notices and LLM inputs must not reintroduce silent literal
# truncation (``text[:120]``) or arbitrary ``*_LIMIT`` constants. Budgets go through
# ``hypo_agent.shared.text_budget`` (whole-item selection, explicit ``[已截断…]`` marker).
TEXT_BUDGET_GUARDED = (
    "hypo_agent/judge/brief.py",
    "hypo_agent/judge/input_privacy.py",
    "hypo_agent/judge/inputs.py",
    "hypo_agent/judge/background.py",
    "hypo_agent/runtime/context_inject.py",
    "hypo_agent/runtime/fact_budget.py",
    "hypo_agent/archive/guidance.py",
    "hypo_agent/knowledge/__init__.py",
    "hypo_agent/comms/memory.py",
    "hypo_agent/capability/summaries.py",
    "hypo_agent/capability/details.py",
    "hypo_agent/shared/notices.py",
    "hypo_agent/ops_notify/cards.py",
    "hypo_agent/ops_notify/mail_watch.py",
    "hypo_agent/ops_notify/coding_watch.py",
    "hypo_agent/ops_notify/works_recap.py",
    "hypo_agent/console/ops_events.py",
    "hypo_agent/gate/asks.py",
    "hypo_agent/gate/group_digest.py",
    "hypo_agent/gate/notify.py",
    "hypo_agent/followup/__init__.py",
    "hypo_agent/proactive/x_radar.py",
    "hypo_agent/proactive/state.py",
    "hypo_agent/proactive/pulse.py",
    "hypo_agent/proactive/idle_scheduler.py",
    "hypo_agent/proactive/family_care.py",
    "hypo_agent/proactive/classmate_audit.py",
    "adapters/wechat/mapping.py",
    "adapters/telegram/mapping.py",
    "adapters/qq/mapping.py",
    "adapters/telegram/agenda/viewmodel.py",
    "adapters/readonly_real/idle_tasks.py",
    "adapters/readonly_real/ops.py",
)
# Identifier slices (hashes, digests, stable keys) are not text truncation.
HASH_SLICE_CALLS = {"hexdigest", "stable_key", "digest"}
HASH_SLICE_NAMES = {"digest", "suffix"}
# Protocol/transport constants and scan sizes are not reading budgets.
ALLOWED_LIMIT_CONSTANTS = {"DOWNLOAD_LIMIT", "SCAN_LIMIT"}
# Reviewed count caps on lists/identifiers that are not text clipping: "file:line-source".
ALLOWED_LITERAL_SLICES = {
    "hypo_agent/judge/background.py:tuple(dict.fromkeys((text for fact, text in allowed if person_id in fact.person_ids)))[:3]",
    "hypo_agent/judge/background.py:tuple(dict.fromkeys([*(text for fact, text in allowed if place_key in fact.place_keys), *confirmed_facts]))[:6]",
    "hypo_agent/runtime/context_inject.py:open_asks(store, node, enforce_labels=enforce_labels)[:15]",
    "adapters/telegram/agenda/viewmodel.py:entries[:3]",
    "hypo_agent/proactive/x_radar.py:unseen[:200]",
    "hypo_agent/proactive/x_radar.py:out[:100]",
    "hypo_agent/proactive/x_radar.py:(directed_items + public_items[:config.max_highlights])[:100]",
    "hypo_agent/proactive/x_radar.py:clean_topics(item.get('topics'))[:12]",
    "hypo_agent/proactive/x_radar.py:clean_topics([*posts[highlight.url].get('topics', []), *highlight.topics])[:12]",
    "hypo_agent/proactive/x_radar.py:occurred_at.strip()[:16]",
    "hypo_agent/proactive/pulse.py:writes[:20]",
    "hypo_agent/proactive/pulse.py:asks[:20]",
    "hypo_agent/proactive/pulse.py:_event_text(event).splitlines()[0].strip()[:80]",
    "hypo_agent/proactive/pulse.py:[str(x).strip() for x in ev if x is not None and str(x).strip()][:12]",
    "hypo_agent/proactive/pulse.py:key.split(':', 2)[:2]",
    "hypo_agent/proactive/pulse.py:parts[:5]",
    "hypo_agent/proactive/pulse.py:related_id.strip()[:200]",
    "hypo_agent/proactive/pulse.py:sid.strip()[:200]",
    "hypo_agent/proactive/idle_scheduler.py:sorted(upcoming, key=lambda item: (item['date'], item['time'] or '99:99'))[:40]",
    "hypo_agent/proactive/idle_scheduler.py:radar_hits[:12]",
    "hypo_agent/proactive/idle_scheduler.py:chat_hits[:12]",
    "hypo_agent/proactive/idle_scheduler.py:err_text[-2000:]",
    "hypo_agent/proactive/family_care.py:sorted(completed, key=lambda row: row['date'], reverse=True)[:15]",
    "hypo_agent/proactive/classmate_audit.py:sorted(large_dirs.items(), key=lambda item: (-item[1], item[0]))[:4]",
    "hypo_agent/ops_notify/works_recap.py:path[:2]",
    "hypo_agent/ops_notify/mail_watch.py:(sentences[:1] + keyed)[:2]",
    "hypo_agent/ops_notify/mail_watch.py:labels[-2:]",
    "hypo_agent/gate/group_digest.py:hits[:2]",
    "hypo_agent/gate/notify.py:key.removeprefix('ops:').split(':', 2)[:2]",
}


def _literal_bound(node) -> int | None:
    if isinstance(node, ast.Constant) and type(node.value) is int:
        return abs(node.value)
    if isinstance(node, ast.UnaryOp) and isinstance(node.operand, ast.Constant) and type(node.operand.value) is int:
        return abs(node.operand.value)
    return None


def _is_hash_slice(value) -> bool:
    if isinstance(value, ast.Call):
        func = value.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        return name in HASH_SLICE_CALLS
    return isinstance(value, ast.Name) and value.id in HASH_SLICE_NAMES


def text_budget_violations(root: Path = ROOT, files=TEXT_BUDGET_GUARDED) -> list[str]:
    found = []
    for name in files:
        tree = ast.parse((root / name).read_text(encoding="utf-8"), filename=name)
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Slice)):
                continue
            bounds = [b for b in (_literal_bound(node.slice.lower), _literal_bound(node.slice.upper)) if b is not None]
            if not bounds or max(bounds) < 2 or _is_hash_slice(node.value):
                continue
            key = f"{name}:{ast.unparse(node)}"
            if key not in ALLOWED_LITERAL_SLICES:
                found.append(f"{key} (line {node.lineno})")
        for node in tree.body:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
            for target in targets:
                if isinstance(target, ast.Name) and target.id.endswith("_LIMIT") and target.id not in ALLOWED_LIMIT_CONSTANTS:
                    found.append(f"{name}:{target.id} (line {node.lineno})")
    return found


def test_user_facing_and_llm_text_paths_have_no_literal_truncation():
    assert text_budget_violations() == [], (
        "面向用户或喂给 LLM 的文本路径出现字面截断或新的 *_LIMIT 常量；"
        "请改用 hypo_agent.shared.text_budget（整条取舍、带截断标记），"
        "确属协议分片/hash/条数上限时再加入白名单。")


def test_text_budget_guard_detects_new_truncation(tmp_path):
    (tmp_path / "mod.py").write_text(
        "MESSAGE_LIMIT = 10\n"
        "def f(text, key):\n"
        "    a = text[:120]\n"
        "    b = hashlib.sha256(key).hexdigest()[:16]\n"
        "    c = text[-300:]\n"
        "    return a, b, c, text[:1]\n", encoding="utf-8")
    found = text_budget_violations(tmp_path, ("mod.py",))
    assert any("text[:120]" in item for item in found) and any("text[-300:]" in item for item in found)
    assert any("MESSAGE_LIMIT" in item for item in found)
    assert not any("hexdigest" in item or "text[:1]" in item for item in found)
