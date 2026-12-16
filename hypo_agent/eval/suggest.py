"""Recommend scenario tags from Git changes and one hop of Python imports."""
import ast
from fnmatch import fnmatchcase
from pathlib import Path
import subprocess

from hypo_agent.config.loader import read_yaml, resource

LEVELS = ("none", "small", "medium", "large")


def git(root, *args, required=True):
    result = subprocess.run(["git", "-C", str(root), *args], capture_output=True, check=False)
    if result.returncode and required:
        raise ValueError("无法读取 Git 变更，请检查仓库与 --base")
    return result.stdout if result.returncode == 0 else None


def names(output):
    return {name for name in output.decode(errors="surrogateescape").split("\0") if name}


def python_ast(data):
    if data is None:
        return None
    try:
        return ast.parse(data)
    except (SyntaxError, ValueError):
        return None


def changed_files(root, base=None, *, staged=False):
    if staged:
        files = names(git(root, "diff", "--cached", "--name-only", "-z"))
        old_ref = "HEAD"
    else:
        ref = base or ("main" if git(root, "rev-parse", "--verify", "main", required=False) else "HEAD")
        old_ref = git(root, "merge-base", ref, "HEAD").decode().strip()
        files = names(git(root, "diff", "--name-only", "-z", old_ref))
        files |= names(git(root, "ls-files", "--others", "--exclude-standard", "-z"))
    for path in files:
        if not path.endswith(".py"):
            yield path
            continue
        old = python_ast(git(root, "show", f"{old_ref}:{path}", required=False))
        new = python_ast(git(root, "show", f":{path}", required=False) if staged
                         else (root / path).read_bytes() if (root / path).is_file() else None)
        if old is None or new is None or ast.dump(old) != ast.dump(new):
            yield path


def module_name(path):
    return path.removesuffix(".py").removesuffix("/__init__").replace("/", ".")


def imported_modules(tree, path):
    package = module_name(path) if path.endswith("/__init__.py") else module_name(path).rpartition(".")[0]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            parts = package.split(".")
            if node.level:
                parts = parts[:len(parts) - node.level + 1]
            else:
                parts = []
            module = ".".join([*parts, *(node.module or "").split(".")]).rstrip(".")
            yield module
            yield from (f"{module}.{alias.name}" for alias in node.names)


def upstream(root, changed):
    modules = {module_name(path) for path in changed if path.endswith(".py")}
    if not modules:
        return set()
    result = set()
    for folder in ("hypo_agent", "adapters"):
        for file in (root / folder).rglob("*.py"):
            path = file.relative_to(root).as_posix()
            if path in changed or "tests" in file.parts:
                continue
            tree = python_ast(file.read_bytes())
            if tree is not None and modules.intersection(imported_modules(tree, path)):
                result.add(path)
    return result


def assess(files, rules, callers=()):
    def matching(path):
        if ("/tests/" in f"/{path}" or path.endswith((".md", ".css"))
                or path.startswith(("docs/", "eval/", "hypo_agent/eval/"))):
            return ()
        hits = [(pattern, rule) for rule in rules for pattern in rule["paths"] if fnmatchcase(path, pattern)]
        if not hits:
            return ()
        length = max(len(pattern.rstrip("*")) for pattern, _ in hits)
        return [rule for pattern, rule in hits if len(pattern.rstrip("*")) == length]

    level, tags, domains, matches = 0, set(), set(), {}
    for path in sorted(files):
        hits = matching(path)
        if hits:
            matches[path] = sorted({tag for rule in hits for tag in rule.get("tags", [])})
            domains.update(rule["domain"] for rule in hits if rule.get("domain"))
            tags.update(matches[path])
            level = max(level, *(LEVELS.index(rule["level"]) for rule in hits))
    if level:
        for path in callers:
            tags.update(tag for rule in matching(path) for tag in rule.get("tags", []))
    level = max(level, 3 if len(domains) >= 4 else 2 if len(domains) >= 2 else 0)
    return {"level": LEVELS[level], "tags": sorted(tags), "matches": matches, "files": sorted(files)}


def suggest(args):
    root = Path(git(Path.cwd(), "rev-parse", "--show-toplevel").decode().strip())
    rules = read_yaml(resource("eval/l2/impact_rules.yaml", "eval/l2/impact_rules.yaml"))["rules"]
    files = set(changed_files(root, args.base, staged=args.staged))
    result = assess(files, rules, upstream(root, files))
    print(f"变更级别 {result['level'].upper()} · {len(result['files'])} 个文件")
    for path, tags in result["matches"].items():
        print(f"  {path} → {', '.join(tags) or '启动冒烟'}")
    if result["level"] == "large":
        print("建议 · hypo-agent eval run --profile PROFILE --out OUTPUT")
    elif result["tags"]:
        tags = ",".join(result["tags"])
        print(f"建议 · hypo-agent eval run --profile PROFILE --tags {tags} --out OUTPUT")
    else:
        print("建议 · 运行相关单测")
    return 0
