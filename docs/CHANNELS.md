# 接入聊天渠道

| 公开零门槛体验（无需仓库邀请） | 受邀协作者私仓渠道 |
| --- | --- |
| [Sim 模拟器](../README.md) 随基础安装提供，无需账号 | [Hypo-WeChat](https://github.com/HypoxanthineOvO/Hypo-WeChat) 通过[微信适配器](../adapters/wechat/README.md) 收发消息和附件 |
| [Telegram](../adapters/telegram/README.md) 配置机器人后独立启动，支持双向收发 | [Hypo-QQ](https://github.com/HypoxanthineOvO/Hypo-QQ) 通过[只读适配器](../adapters/qq/README.md) 读取本地 QQ 消息和附件 |
| [官方 QQ Bot v2](../adapters/qqbot/README.md) 使用独立应用，按 OpenID 白名单收发 | |

Hypo-WeChat 和 Hypo-QQ 目前是私有仓库，未受邀访客打开仓库链接会看到 404。可以直接使用左栏的公开渠道体验，官方 QQ Bot 可独立接入。

## Apple Silicon Mac 单机接入微信（助手号）

1. 受邀用户先按 [Hypo-WeChat agent-wechat 接入指南](https://github.com/HypoxanthineOvO/Hypo-WeChat/blob/main/docs/AGENT_WECHAT.md) 在本机完成 `agent-wechat` 登录和 `Hypo-WeChat` 启动（无需关 SIP 或解包本地库，从接入起积累消息），记下服务地址（默认 `http://127.0.0.1:6180`）、`Hypo-WeChat` 里的账号名（如 `wechat`）和只读令牌文件路径。
2. 将 [微信示例](../adapters/wechat/wechat.example.yaml) 复制到个人配置包的 `wechat.yaml`。填好 `url`、`token_file` 和 `channels[].account`：
   - **单助手号（Mac 单机常见）**：只保留 `wechat` 绑定，删除 `wechat_owner` 绑定；初次接入先保持 `allow_send: false`。
   - **双号（本人只读 + 助手号）**：同时保留 `wechat_owner`（只读）和 `wechat` 两条绑定。
   相对令牌路径从配置包根目录算起。
3. 按[采访指南](../onboarding/AI_INTERVIEW_GUIDE.md)在 `hypo-bot.yaml` 登记对应渠道与适配器，并在 `seed/persons.yaml` 的主人记录下绑定**该渠道里代表你本人的发送者 ID**（单助手号时切勿把助手自己的 wxid 填成主人）。经本人同意后用 `--profile` 扫描、选群并填好 `include_places` 再启动——**`include_places` 留空会采集全部会话**。
4. 运行 `doctor` 与 `status`（见[使用与运维](OPERATIONS.md)），确认目标上游账号在线、适配器健康，再发一条测试消息核对控制台流水账。确认无误后再按需放开白名单发言。

## 个人 QQ 与官方机器人

`Hypo-QQ` 目前的自动提 key 流程仅在 Windows 验证过（原生 Windows 跑 `Hypo-Bot` 本体需用 WSL，但 `Hypo-QQ` 读取节点可直接跑在 Windows 宿主）。Mac 用户建议先用微信，或直接用无需本地数据库的官方 QQ Bot（`adapters.qqbot`，按 OpenID 白名单收发）。个人 QQ 对应 `adapters.qq` 和 [qq.yaml 示例](../adapters/qq/qq.example.yaml)，只收不发。

## 如何选择

仅试用选 Sim。需要公开的双向渠道时，可用独立启动的 Telegram 或由 `hypo-bot up` 托管的官方 QQ Bot。上游服务需单独管理。邮件归档、同步和发信见[使用与运维](OPERATIONS.md)。
