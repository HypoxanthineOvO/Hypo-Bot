# 动态技能的审核与发布

自动启动 Pi Host 时，在 runtime.yaml 设置 `pi_dynamic_skills_dir`。相对路径从配置目录解析，例如配置位于 `config/` 时填 `../data/dynamic-skills`。独立启动时设置 `HYPO_PI_DYNAMIC_SKILLS_DIR` 指向同一绝对路径。目录须可写，不能经过符号链接或与静态技能目录重叠。启动会创建缺失目录。未配置时保留静态索引，关闭动态技能工具和管理接口。

1. 前台通过 `worker.spawn` 选择 `pi_worker`，在 `brief` 写明所需技能名称。只读任务可查阅已发布手册。已有写入授权的 `office_write` 任务可用 `draft_dynamic_skill` 保存适用场景、做法和验收要点。草稿文件名随任务报告返回。
2. 审核者在动态目录的 `.drafts/` 中按文件名找到 JSON，核对适用范围、操作权限、脱敏和验收依据。草稿仅包含版本号和一份 SKILL.md。更新已有技能时须检查原版附属文件并在发布前补齐，发布会替换整套版本。经验不写入主人规则。
3. 授权后台用现有 Pi Host 认证将审核后的 JSON 原样 POST 到 `/v1/dynamic-skills/{name}/publish`，名称取自 SKILL.md 的 name。收到 201 后用 GET `/v1/dynamic-skills` 核对版本。草稿文件不会自动移除，只有 current 指向的版本会出现在下一次派送的目录中。
4. 需要撤回时，已有前版可 POST 到 `/v1/dynamic-skills/{name}/rollback`。下架用 POST `/v1/dynamic-skills/{name}/archive` 并提供非空的 `reason`。已加载手册的任务继续使用原快照。

草稿工具不提供发布能力。现有 Worker 仍有主机命令执行能力，工具分工不能替代操作系统权限隔离。
