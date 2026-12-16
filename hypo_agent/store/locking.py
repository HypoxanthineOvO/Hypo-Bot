"""同一个数据目录的核心和离线管理命令只能有一个写入者。"""
import fcntl
from pathlib import Path
from hypo_agent.schema import AgentError


class WriterLock:
    def __init__(self, directory, *, filename=".writer.lock"):
        self.path = Path(directory).resolve() / filename
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.file = self.path.open("a+")
        try:
            fcntl.flock(self.file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            self.file.close()
            raise AgentError("unavailable", "数据目录已有写入者；请检查核心地址，稍后再试，不能直接写库", True) from exc
        except BaseException:
            self.file.close()
            raise

    def close(self):
        self.file.close()
