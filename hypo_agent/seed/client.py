"""先找匹配数据目录的本机核心，连接拒绝后才尝试离线独占锁。"""
from pathlib import Path
import httpx
from hypo_agent.config.loader import load
from hypo_agent.schema import AgentError
from hypo_agent.schema.seed import SeedDiffResponse, SeedApplyResponse, SeedExportResponse
from hypo_agent.store import Store
from .service import SeedService

MODELS = {"diff": SeedDiffResponse, "apply": SeedApplyResponse, "export": SeedExportResponse}


def execute(action, config_dir, data_dir, seed_dir=None, take_file=(), *, fill_only=False, interview_overrides=False):
    config = load(config_dir)
    host = config.runtime.host
    host = f"[{host}]" if ":" in host else host
    base = f"http://{host}:{config.runtime.port}/v1/admin/seed"
    expected = Path(data_dir).resolve()
    source = str(Path(seed_dir or config.runtime.seed_dir).resolve())
    token = config.runtime.console_token.strip()
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    with httpx.Client(headers=headers, timeout=30, trust_env=False) as http:
        try:
            response = http.get(base + "/status")
        except httpx.ConnectError:
            response = None
        except httpx.HTTPError as exc:
            raise AgentError("unavailable", "无法确认核心状态，不会绕过核心写库，请稍后再试", True) from exc
        if response is not None:
            if not token and response.status_code in (401, 403):
                raise AgentError("unauthorized", "在线建档需要 runtime.console_token，请在配置包设置后让核心加载")
            check_response(response)
            try:
                actual = Path(response.json()["data_dir"]).resolve()
            except (KeyError, ValueError, TypeError) as exc:
                raise AgentError("unavailable", "该地址未返回可确认的数据目录，不会改为直接写库") from exc
            if actual != expected:
                raise AgentError("forbidden", "该地址的核心使用另一个数据目录；请核对 config-dir 和 data-dir")
            if action == "export":
                result = http.get(base + "/export", params={"data_dir": str(expected)})
            else:
                result = http.post(base + "/" + action, json={"seed_dir": source, "data_dir": str(expected), "take_file": list(take_file), "fill_only": fill_only, "interview_overrides": interview_overrides})
            check_response(result)
            return MODELS[action].model_validate(result.json()), "核心接口"
    # 即便端口不可达，核心可能正在启动；Store 的进程锁会拒绝第二个写者。
    store = Store(expected)
    try:
        row = store.db.execute("SELECT COALESCE(MAX(version),1) FROM config_versions").fetchone()
        service = SeedService(store, config_version=row[0], info_class_names=config.gate.info_class_names)
        result = service.export() if action == "export" else (
            service.diff(source, fill_only=fill_only, interview_overrides=interview_overrides) if action == "diff" else service.apply(source, take_file, fill_only=fill_only, interview_overrides=interview_overrides))
        return result, "离线独占"
    finally:
        store.close()


def check_response(response):
    if response.is_success:
        return
    try:
        error = response.json()
    except ValueError:
        error = {}
    raise AgentError("unavailable", error.get("message", "核心管理接口不可用；不会改为直接写库"))
