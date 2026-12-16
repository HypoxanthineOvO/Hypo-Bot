"""模拟渠道只使用共享文件根，不访问核心数据库。"""
from pathlib import PurePosixPath
from hypo_agent.schema import AgentError


def validate_files(root, request):
    root = root.resolve()
    for part in request.content:
        if part.type != "file":
            continue
        if not all((part.file_id, part.path, part.name, part.mime)) or part.size is None:
            raise AgentError("invalid_request", "附件缺少路径、名称或文件信息")
        relative = PurePosixPath(part.path)
        path = (root / part.path).resolve()
        if (relative.is_absolute() or ".." in relative.parts or "\\" in part.path
                or not path.is_relative_to(root)):
            raise AgentError("invalid_request", "附件路径超出文件目录")
        if not path.is_file():
            raise AgentError("invalid_request", "待发送的附件文件不存在")
        if path.stat().st_size != part.size:
            raise AgentError("invalid_request", "附件大小与登记信息不一致")
