"""重新导出公共合同：uv run python -m scripts.schema_export。"""
import argparse
import json
import shutil
import tempfile
from pathlib import Path
import yaml
from pydantic import BaseModel
from pydantic.json_schema import models_json_schema
from hypo_agent import schema
from hypo_agent.config.runtime import Snapshot
from hypo_agent.tools.mcp_schema import archive_write_input


def documents():
    models = {value for value in vars(schema).values()
              if isinstance(value, type) and issubclass(value, BaseModel)
              and value.__module__.startswith("hypo_agent.schema")}
    models.add(Snapshot)
    _, bundle = models_json_schema([(model, "validation") for model in sorted(models, key=lambda m: m.__name__)],
                                   title="Hypo-Agent 公共合同")
    tools = {name: {"input": args.model_json_schema(), "output": result.model_json_schema()}
             for name, (args, result) in schema.TOOL_MODELS.items()}
    tools["archive.write"]["input"] = archive_write_input(schema.TOOL_MODELS["archive.write"][0])
    from hypo_agent.core import create_app
    from adapters.sim import create_app as sim_app
    root = Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory(prefix="hypo-schema-") as directory:
        config = Path(directory) / "config"
        shutil.copytree(root / "config", config)
        runtime = config / "runtime.yaml"
        data = yaml.safe_load(runtime.read_text())
        data["seed_dir"] = str(root / "fixtures" / "seed-demo")
        runtime.write_text(yaml.safe_dump(data))
        app = create_app(config, Path(directory) / "core")
        core_openapi = app.openapi()
        app.state.ctx.store.close()
        import asyncio
        asyncio.run(app.state.ctx.close_http())
        sim = sim_app(data_dir=Path(directory) / "sim")
        sim_openapi = sim.openapi()
        sim.state.simulator.store.close()
        asyncio.run(sim.state.simulator.http.aclose())
    return {"models.json": bundle, "tools.json": tools,
            "core.openapi.json": core_openapi, "sim.openapi.json": sim_openapi}


def render(data):
    return json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def main():
    parser = argparse.ArgumentParser(description="导出公共模型与 HTTP 合同")
    parser.add_argument("--output", default="docs/contracts")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=True)
    for name, document in documents().items():
        path, expected = output / name, render(document)
        if args.check:
            if not path.exists() or path.read_text() != expected:
                raise SystemExit(f"合同导出已过期：{path}")
        else:
            path.write_text(expected)
    print("Schema/OpenAPI 与模型一致" if args.check else "已导出 4 份合同文件")


if __name__ == "__main__":
    main()
