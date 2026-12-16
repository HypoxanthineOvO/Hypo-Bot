"""Delegate live mail operations and share policy helpers with archive consumers."""

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess

POLICY_PATH = str(Path(os.environ.get("HYPO_AGENT_CONFIG_DIR") or "~/.config/hypo-agent") / "mail_policy.yaml")
OTP_MARKER = re.compile(
    r"验证码|校验码|验证代码|安全码|动态码|一次性(?:密码|代码)|"
    r"\b(?:verification\s*code|verify\s*code|security\s*code|"
    r"one[- ]?time\s*(?:password|passcode|code)|OTP)\b", re.I,
)


@dataclass(frozen=True)
class Policy:
    principles: str
    account_labels: dict
    otp_passthrough: bool
    important_threshold: float
    urgent_threshold: float


def _account_label(policy, account_id):
    if label := policy.account_labels.get(account_id, "").strip():
        return label
    labels = {key.casefold(): value.strip() for key, value in policy.account_labels.items()
              if isinstance(key, str) and key and value.strip()}
    folded = account_id.casefold()
    if label := labels.get(folded) or labels.get(folded.removesuffix("-mail")):
        return label
    if prefix := max((key for key in labels if folded.startswith(key)), key=len, default=""):
        return labels[prefix]
    return account_id


def _run_cli(command, *, archive_path, policy_path, options=()):
    executable = shutil.which(os.path.expanduser(os.environ.get("HYPO_MAIL_CLI") or "hypo-mail"))
    if executable is None:
        return None
    try:
        result = subprocess.run(
            [executable, "--archive-db", str(archive_path), "--policy",
             str(Path(policy_path).expanduser()), command, *options],
            capture_output=True, text=True, encoding="utf-8", timeout=300, check=True,
        )
        payload = json.loads(result.stdout)
        if not isinstance(payload, dict) or "error" in payload:
            raise ValueError
    except (OSError, subprocess.SubprocessError, ValueError):
        # The plugin response can contain mailbox details.
        raise ValueError("Hypo-Mail 执行失败，请检查插件及其本地配置") from None
    return payload


def list_accounts(*, archive_path, policy_path):
    origin = os.environ.get("HYPO_MAIL_ORIGIN")
    result = (mail_request(origin, "/v1/accounts") if origin else
              _run_cli("accounts", archive_path=archive_path, policy_path=policy_path))
    if result is None:
        return {"accounts": [], "available": False}
    fields = ("account_id", "label", "host", "port", "folder", "use_ssl")
    accounts = result.get("accounts")
    if not isinstance(accounts, list) or any(
        not isinstance(item, dict) or any(
            type(item.get(key)) is not value_type for key, value_type in
            zip(fields, (str, str, str, int, str, bool), strict=True)
        ) for item in accounts
    ):
        raise ValueError("Hypo-Mail 返回的账号列表无效")
    return {"accounts": [{key: item[key] for key in fields} for item in accounts]}


def sync_accounts(*, archive_path, policy_path, account, days):
    options = ["--days", str(days)]
    if account:
        options.append(f"--account={account}")
    origin = os.environ.get("HYPO_MAIL_ORIGIN")
    result = (mail_request(origin, "/v1/sync", method="POST", body={"account": account, "days": days}, slow=True)
              if origin else _run_cli("sync", archive_path=archive_path, policy_path=policy_path, options=options))
    counts = ("archived", "accounts", "failed_accounts")
    if result is None:
        return {**dict.fromkeys(counts, 0), "available": False}
    if any(type(result.get(key)) is not int or result[key] < 0 for key in counts):
        raise ValueError("Hypo-Mail 返回的同步统计无效")
    return {key: result[key] for key in counts}


class MailHTTPError(ValueError):
    def __init__(self, status, code=None):
        self.code = code
        self.status = status
        super().__init__(f"Hypo-Mail 请求失败（HTTP {status}）")


def mail_request(origin, path, *, method="GET", params=None, body=None, slow=False):
    import httpx

    if not re.fullmatch(r"http://(?:127\.0\.0\.1|localhost|\[::1\])(?::[0-9]{1,5})?/?", origin):
        raise ValueError("Hypo-Mail 仅支持本机回环地址")
    try:
        with httpx.Client(base_url=origin, trust_env=False, follow_redirects=False,
                          timeout=httpx.Timeout(1200 if slow else 15, connect=5)) as client:
            response = client.request(method, path, params=params, json=body)
            response.raise_for_status()
            result = response.json()
    except httpx.HTTPStatusError as exc:
        code = None
        if exc.response.status_code == 404:
            try:
                payload = exc.response.json()
            except ValueError:
                payload = None
            if isinstance(payload, dict):
                error = payload.get("error", payload.get("detail", payload.get("code")))
                if isinstance(error, dict):
                    error = error.get("code")
                if error in ("account_not_found", "mail_not_found", "attachment_not_found"):
                    code = error
        raise MailHTTPError(exc.response.status_code, code) from None
    except (httpx.HTTPError, httpx.InvalidURL, ValueError):
        raise MailHTTPError(502) from None
    if not isinstance(result, dict) or "error" in result:
        raise MailHTTPError(502)
    return result
