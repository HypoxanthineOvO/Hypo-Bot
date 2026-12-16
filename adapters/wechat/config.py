"""微信适配器自己的配置。令牌只引用，不写进配置。

Hypo-WeChat 的地址和令牌沿用它自己的客户端约定，优先级是：
本配置里显式给出的 url / token_file，环境变量 HYPO_WECHAT_URL、
HYPO_WECHAT_TOKEN_FILE、HYPO_WECHAT_TOKEN，最后是客户端配置文件
（HYPO_WECHAT_CLIENT_CONFIG，默认 ~/.config/hypo-wechat/client.toml）里的 url、token_file。
"""
import os
import tomllib
from pathlib import Path
import yaml

from hypo_agent.config.wechat import ChannelBinding, Strict, WechatConfig

DEFAULT_URL = "http://127.0.0.1:6180"
DEFAULT_CLIENT_CONFIG = "~/.config/hypo-wechat/client.toml"


def load_config(path) -> WechatConfig:
    return WechatConfig.model_validate(yaml.safe_load(Path(path).read_text()))


def _client_toml(config: WechatConfig, env) -> dict:
    path = Path(os.path.expanduser(config.client_config or env.get("HYPO_WECHAT_CLIENT_CONFIG")
                                   or DEFAULT_CLIENT_CONFIG))
    if not path.is_file():
        return {}
    return tomllib.loads(path.read_text())


def resolve_url(config: WechatConfig, env=None) -> str:
    env = os.environ if env is None else env
    return (config.url or env.get("HYPO_WECHAT_URL") or _client_toml(config, env).get("url")
            or DEFAULT_URL).rstrip("/")


def resolve_token(config: WechatConfig, env=None) -> str | None:
    """按 Hypo-WeChat 原有方式取令牌；只在内存里使用，不记日志。"""
    env = os.environ if env is None else env

    def read(path):
        try:
            return Path(os.path.expanduser(path)).read_text().strip() or None
        except OSError:
            return None

    # 与 Hypo-WeChat 客户端相同：显式文件 > HYPO_WECHAT_TOKEN_FILE > HYPO_WECHAT_TOKEN > 客户端配置的文件。
    for candidate in (config.token_file, env.get("HYPO_WECHAT_TOKEN_FILE")):
        if candidate and (token := read(candidate)):
            return token
    if env.get("HYPO_WECHAT_TOKEN", "").strip():
        return env["HYPO_WECHAT_TOKEN"].strip()
    configured = _client_toml(config, env).get("token_file")
    return read(configured) if configured else None


def resolve_send_token(binding: ChannelBinding) -> str | None:
    """只读取 ChannelBinding 指定的独立发送令牌文件，绝不回退到只读令牌。"""
    if not binding.send_token_file:
        return None
    try:
        return Path(os.path.expanduser(binding.send_token_file)).read_text().strip() or None
    except OSError:
        return None
