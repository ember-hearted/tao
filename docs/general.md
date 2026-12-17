# 扩展通用 Agent

`GeneralAgent` 继承 `Runtime`，后者使用 `Agent` 循环。直接构造 `Runtime` 可以只注册领域工具，默认不装载工具裁剪。通用门面默认注册旧工具结果裁剪，指定工作区后发现技能和项目上下文。文件、执行、协作和后台宿主均可单独开启。

## 声明领域配置

`--agent reviewer` 优先查找工作区的 `.agents/profiles/reviewer.json`，再查找 `~/.tao/agents/reviewer.json`。默认名称 general。以下示例用 `uv run tao --agent reviewer --files --approval read-only` 启动。

```json
{
  "name": "reviewer",
  "prompt": "你是代码审查助手，报告可复现的问题。",
  "tools": ["read", "ls", "find", "grep", "load_skill"],
  "skills": ["review"],
  "rules": "引用文件位置和复现步骤。",
  "approvals": {"bash": "read-only"}
}
```

工具白名单只限制已启用的能力。配置文件不能通过声明名称获得 Shell 权限。宿主也可以直接传 `AgentProfile`，并用 `GeneralAgent(provider, profile=profile, tools=[...])` 添加业务工具。CLI 只应从可信工作区启动。

## 审批与工具

| 模式 | read | write、exec |
| --- | --- | --- |
| read-only | 允许 | 拒绝 |
| ask | 允许 | 每次确认，无确认入口则拒绝 |
| allow | 允许 | 自动允许 |

`Permissions.overrides` 供可信宿主按工具名配置。领域配置中的 approvals 只能进一步收紧。Web 逐次批准有 120 秒有效期，重复提交返回 409。任务板与子代理工具都按 exec 审批。模型没有删除工具，Web 的完成整树会保留历史。普通 `--team` 子代理使用独立的 Runtime 和会话，默认不继承工具。

`--files` 按顺序启用 read、ls、find、grep，之后按配置添加 write、edit、bash、宿主、协作、领域和技能工具。搜索工具读取嵌套 .gitignore，拒绝跨工作区及符号链接，返回 items、count、truncated，默认分别限制 500、1000、100 条。搜索使用 POSIX 文件描述符。忽略规则只控制搜索，文件访问权限需独立配置。

## 超级管理模式

通过 `tao.runtime.Supervisor(factory(session), factory)` 装配主代理。工厂返回共享同一 SessionStore 的独立 Runtime，使用宿主授予的权限。主代理仅注册 `subagent`，每批接收 1 至 4 个 `{name, stage, task}`，独立任务并行，有依赖的任务分批执行。子代理由同一工厂创建，移除再次派单的能力。派单及子代理工具分别审批，同一主管下的写入与执行工具串行运行。

同一主会话按去掉首尾空白的名称复用子会话。主会话内的 worker 事件保存阶段与结果状态，子会话独立保存消息。主代理收到派单结果，直接向子代理追问的对话只写入对应子会话。切换视图不会中断运行，停止主运行会取消本批执行。

Web 提交运行时传 `{"text":"校验交付结果","supervisor":true}`。原生 SSE 的 `worker_status` 提供名称、阶段、状态和动作，`worker_delta` 按子会话 ID 路由文本，AG-UI 通过 CUSTOM 转发。对子会话发起运行或压缩需传 `parent_id`。共享主会话的运行互斥，冲突返回 409。Web 的 `[data-slot="quick-modes"]` 容纳快捷开关，添加带 `data-mode` 的按钮可复用状态和请求映射，后端需在 Prompt 中声明对应布尔字段。

## 提示与上下文

系统提示按 preamble、tools、rules、docs、addendum、project_context、skills、cwd 顺序生成同名标签，跳过空段。工具按注册顺序显示 prompt_snippet 或描述。技能目录位于 `.agents/skills/<name>/SKILL.md`，先公开描述，调用 load_skill 时加载正文。工作区 AGENTS.md 读取前 32000 个字符，以 SHA-256 指纹刷新单条用户上下文，不写入会话历史。

`Extension.register_section("policy", "规则", order=1150)` 在 rules 与 docs 间插入段落。同一个扩展内重名报错，不同扩展后者覆盖前者。最多一个有效的 complete 段替换整份提示，force_system_prompt 优先级更高。扩展代码拥有本地进程权限，只加载可信来源。

## 模型

内置声明见 src/tao/ai/models.json。用户配置默认写入 ~/.tao/models.json，可用 --models-file 更改。Web 与 JSON 共用 id、model、provider、base_url、window、input 和 input_limits 字段。删除内置配置时记录 deleted 标记，重新保存可恢复。图片输入支持 PNG、JPEG、WebP，按 max_images、max_bytes、max_edge 校验和缩放，旧图在请求中卸载，原消息保留。图片处理不依赖裁剪插件。

Web 只能运行与启动时受信任的地址和协议相同的模型。自定义地址需通过 TAO_URL 明确指定。TAO_KEY 只从运行环境读取。echo 模式仅用于离线文本测试。自定义 Provider 可通过 Chunk.images 返回图片数据 URL，内置适配器支持向模型发送图片和接收文本。

## 宿主与接口

`Runtime.session_id` 暴露当前 ID。切换时使用 `set_session_id`，运行期间拒绝切换，切换成功后清空旧会话排队输入。定时器默认不读取该 ID。IM 仍按渠道和联系人路由。

`tao.app.Relay` 定义 open、publish、read、finish、discard 和 close。每个运行的原生事件和 AG-UI 事件分别计数。内存与 Redis 共享同一组重放测试，超过保留窗口时请求返回 409。Redis 消费者可以通过运行 ID 回放，生产者仍需负责运行生命周期。
