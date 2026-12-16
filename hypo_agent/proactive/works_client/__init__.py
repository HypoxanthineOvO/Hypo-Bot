"""Works client shared by scheduled jobs and the read-only adapter."""


class ReadError(Exception):
    def __init__(self, code: str, status: int = 502, *, details: dict | None = None, uncertain: bool = False):
        super().__init__(code)
        self.code, self.status = code, status
        self.details = details
        self.uncertain = uncertain
