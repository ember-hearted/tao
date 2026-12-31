# 部署领域 Agent

发布版本只接受 PEP 440 的 `X.Y.Z`（稳定版）、`X.Y.ZrcN`（候选版，默认预发布校验）和 `X.Y.ZaN`（alpha，仅用于功能冻结前的重大或破坏性改动）。`dev`、`beta`、`nightly`、`canary` 以及 `-rc.1`、`-alpha.1` 这类连字符后缀一律拒绝。Git 标签为 `v<version>`，例如 `v0.1.0rc1`、`v0.1.0`。`aN` 或 `rcN` 的 GitHub Release 必须带 `--prerelease`。校验与预演用 `uv run python scripts/release.py --check` 和 `--dry-run`。

发布说明用双语 Markdown：仅允许一个 `## 中文` 在前和一个 `## English` 在后；每个语言区至少一个 `### ` 小节，每个小节至少一条 `- ` 列表项，每条列表项都要含 `#<数字>` 的 PR 引用。语言区内只允许 `### ` 小节和 `- ` 列表项（空行与 `---` 分隔线除外），不接受 `* `、`+ `、有序列表、裸段落以及第一个 `### ` 之前的列表项。任何位置出现 `TODO`、`TBD`、`FIXME`、`#<`、`#PR`、`<!--`、`{{`、`}}`、`待填写`、`待补充`、`请填写`、`在此填写` 等未填占位符都会失败。用 `uv run python scripts/release.py --init-notes` 打印模板（传 `-` 相同），`--init-notes FILE` 创建父目录并写入模板，目标已存在时拒绝覆盖；该命令不需要 pyproject.toml 或版本。用 `--notes-file FILE` 校验说明，合法时输出 `notes: OK` 与 `languages`、`subsections`、`bullets` 计数，可与 `--check` 同用或单独使用，非法时把原因输出到 stderr 并退出 1。与 `--dry-run` 同用时先校验，通过后预演输出含 `notes: OK`，`gh release create` 命令追加 `--notes-file <路径>`；校验失败时不打印命令。

全屏终端（`tao tui`）已正式支持。ACP（`tao acp`）、执行沙箱（`--sandbox` / `sandbox`）和 IM 为开发中 / 实验性。

`tao im` 按来源和聊天隔离会话，群话题也有独立历史。审批与提问只接受发起人在对应聊天中的答复，配置了 `source.users` 时还会检查允许名单。升级后保留旧的共享会话文件，不自动载入其中的历史或执行其中的待投递消息。聊天里可用 `/stop`、`/new`、`/status`、`/compact`；`/compact` 手动压缩当前 IM 会话并把结果回复到聊天，运行中的轮次会提示稍后再试。

启用首次绑定且允许名单为空时，IM 会等绑定完成再恢复队列。重启时，IM 会按入队顺序恢复未开始的消息，并重新核对来源、聊天、发送者和运行配置。核对失败的消息保留在待投递记录中。为避免重复执行写操作，已经出队确认开始的消息和旧版本已标记接收的消息不会自动重试。

把下面的文件放在工作区 .agents/agents/reports.py。用 `tao run --agent reports` 在终端运行，或用 `tao serve --agent reports` 启动本机 Web 服务。插件目录里的 Python 文件通过 `activate(api)` 注册工具、命令、提示段或循环钩子，写法见 [扩展开发手册](extensions.md)。只加载可信的 Python 代码。

~~~python
from pathlib import Path
from agent.profile import AgentProfile

profile = AgentProfile(
    name="reports",
    system="你是报表助手。只依据查询结果回答。",
    tools=(),
    approvals={"lookup": "allow", "publish": "ask"},
    extensions=(Path(__file__).parent / "reports_plugins",),
    skills=(),
    subagents=False,
    team=False,
    im=False,
    schedule=False,
    mcp=False,
)
~~~

### 选择上下文模式

从 `agent.profile` 导入 `ContextMode`。注册时传入枚举成员，旧配置中的字符串 `"sliding"` 和 `"full"` 会触发 `ProfileError`。

~~~python
from agent.profile import AgentProfile, ContextMode

profile = AgentProfile(name="reports", context_mode=ContextMode.SLIDING, window_size=6)
~~~

模型会收到更早的对话摘要和最近 6 轮原文。当前提问算一轮，同轮的工具调用及结果一起保留。摘要在本地生成，不额外调用模型。系统提示与最新项目规则独立保留。

默认的 `ContextMode.FULL` 沿用当前分支的完整上下文，已有压缩检查点仍然生效。这个模式不填 `window_size`。滑窗模式必须填正整数，单位为用户轮数。模型的 `context_window` 以 token 计，仍用于自动压缩。

`--system` 覆盖业务提示。直接构造 GeneralAgent 时默认使用 `ask`。Tao 应用的全局默认值为 `workspace-write`。内置 default 显式允许 read、ls、grep、find 和 skill。REPL 和内置 Web 页面可以逐次确认。外部 API 客户端按[交互协议](internals/ask-user.md)显式启用。print、后台任务和未启用交互的请求会拒绝需确认的调用。按名 deny 始终生效。read-only 禁止写入和执行。不要把未加鉴权的 Web 服务直接暴露到公网。

### 历史压缩

`/compact` 不受自动阈值限制。它和每轮开始时的自动压缩都用当前模型整理较早的对话，保留近期原文。每次生成摘要会额外请求一次模型，可能产生费用。请求不带工具，包含先前摘要、对话正文和限长的工具记录，不包含思考块和图片数据。超长输入会截取首尾，因此摘要可能遗漏细节。滑窗模式的临时摘要仍在本地生成。手动 `/compact` 发出后命令不会滞留在输入框，对话里会显示正在压缩并在完成后保留一条带摘要和折叠条数的压缩记录；Web 和 TUI 都可在底部看到压缩进度。

Web 可以在生成摘要期间点停止。取消或上下文发生变化时，不会写入过期摘要。模型超时、出错或返回无效内容时改用本地摘录。只有历史 token 估算下降才替换旧段，否则保留原文。命令显示的是历史部分的估算值，不含系统提示和工具声明，不等于提供方计费。原始消息仍可在会话历史中查看。

## 工作区领队

在 Web 会话菜单选「升格为领队」。打开领队会话后，可以直接向领队描述目标，也可以点「分派任务」指定已有会话或新建独立会话。点任务节点可查看回报、补充消息、取消或重试。

点领队工作台右侧的箭头可收起或展开会话区。空间不足时，会话区自动收起，点箭头可切到全屏会话，点「领队」返回工作台。空间恢复后，自动收起的会话区会重新展开，手动收起的会话区会保持收起。收起会话区会保留输入草稿。

流转图上方单独显示工作区内生效中和已暂停的定时任务。点「定时任务」可查看全部任务和投递记录。

流转图默认开启「归纳已结束」。左上角汇总失败任务，点「失败 · 数量」可在任务列表查看原因、重试或取消。右侧工作区显示执行中、排队和等待决定的任务。重试后，任务会回到工作区。

流转图左下角和任务列表的「已完成」分组都按完成先后倒排。流转图中，任务多时卡片分两列排列，窄屏保留单列。向下滚动可查看更早完成的任务，点卡片可查看回报或发送补充消息。

工作区按依赖层级从左到右排列。同一列中，状态相同的任务放在一起，标题显示该组的任务数。各组和组内的任务按前置任务的位置排序，跨列连线从画布边缘绕过中间的卡片。

连线默认淡显。鼠标悬停在任务上时，流转图会高亮它的所有前置任务、依赖它的后续任务和相应连线。移开鼠标即可恢复全图。点击任务仍会打开详情，不会锁定高亮。

归纳设置按工作区保存。关闭归纳后可查看所有任务和原有依赖连线，包括已取消的任务。任务列表始终显示所有状态。

取消失败任务会保留失败回报，并取消它仍在排队、执行或等待的子任务。依赖它的后续任务仍需等它成功完成才会启动。需要恢复时，打开任务列表的「已取消」分组，点任务后选「重试原任务」。

左侧会话栏按本轮派工关系展开成员会话。切换会话时保留原有层级，包括旧版本创建的子任务。领队降格后所有会话恢复按日期平铺。换领队后，旧成员只有在新一轮收到派工或继续执行任务时才会挂到新领队下。

在领队对话中说明目标、约束或需要更正的进展。领队工作台只读显示工作区状态和便签首行。便签为空时隐藏摘要。

默认配置会提示领队在阶段完成、遇到阻塞或交付评审时维护便签。领队先用 `workspace_note_read` 读取最新版本，再用 `workspace_note_update` 更新。执行成员在派工期间可读取便签，向领队回报进度。普通会话没有便签工具。便签保存在工作区会话目录的 `.workspace-note.sqlite3`，更换领队后，新领队仍能读取之前的便签。

一个工作区最多有一个领队。升格沿用会话 ID、模型和历史，无需预先启动一批代理。Web 和 TUI 中正在回复的会话会在本轮结束后切换身份。领队不能归档或清理。降格后恢复普通工具和归档能力，保留历史和团队任务。旧版超管开关不再生效，已有会话需手动升格。

| TUI 和行式终端 | 用途 |
| --- | --- |
| `/lead promote` | 升格当前会话 |
| `/lead` | 进入当前工作区的领队会话 |
| `/lead mail` | 查看本轮发给当前会话的最近 20 条消息，不改变已读状态 |
| `/lead status` | 查看领队、调度状态、归纳设置和任务 |
| `/lead group`、`/lead ungroup` | 在流转图中归纳已结束任务或取消归纳 |
| `/lead pause`、`/lead resume` | 暂停或恢复派工 |
| `/lead demote` | 将当前领队降格为普通会话 |

领队负责协调任务、传话、答复问题和审核成员请求。代码修改、评审、合并和发布交由执行会话处理。执行会话遵循宿主的审批与沙箱设置。后台投递不会把领队的指令或其他会话的回报当作用户授权。需要人工确认的操作，请在对应会话中处理。

- 追问、改动和同一目标的下一步优先沿用原任务。领队用 `lead_message` 发送新增要求。成员忙时，补充内容排到本轮之后。已完成的任务也可以在原会话继续。工作台上点任务节点，选「发送补充」即可。
- `lead_status` 默认列出任务摘要和最近事件，传入 `task_id` 可查原始要求。已有未归档任务时，模型另开会话做独立工作需在 `lead_assign` 的 `new_reason` 中说明理由。手动派工不受影响。
- 原会话的上下文占用超过 50% 时，领队可以用 `lead_assign` 的 `continue_from` 指定原任务编号。新节点等原任务完成后接收回报，使用新会话继续。后续补充发给 `continued_by` 指向的接续节点，避免重复开会话。占用按最近一次有效请求的输入量计算，包含缓存，不累计历史用量。正好 50% 或缺少可靠读数时，仍沿用原会话。
- 同一任务重试沿用原会话。前置任务全部完成后才能接单。最多同时执行三个任务。修改同一文件等有冲突的工作应显式设置前置关系。
- 执行会话最后一批工具都返回成功，紧接着的模型请求因连接中断耗尽重试时，任务会进入「待核验」。打开执行会话核对结果。已完成就选「核验完成」，填写依据并确认，系统会把核验结果作为回报，不重跑任务。仍有工作就写明剩余步骤，选「让成员继续」。等待期间收到新消息时，需先让成员处理。
- 暂停只阻止新派工，正在执行的任务可继续并回报。降格会暂停派工。还有未归档任务时，新领队接手后先核对任务，再恢复派工。上一批执行会话全部归档后，新领队升格即可派工。取消不会撤销已经完成的操作。
- 归档执行会话后，工作台隐藏对应任务和回报，成员不再接收团队消息。新任务可以复用该编号。复用时，旧任务获得独立的历史编号，原有依赖和回报仍指向旧任务。恢复会话后可再次查看旧任务。
- 同一台机器上，共用会话目录的宿主通过文件锁选出一个调度者。角色、队列和最近的流转记录存入该目录的 `.lead.sqlite3`。会话正文仍使用配置的会话后端。即使配置了 PostgreSQL，领队调度也只在共享这个本地目录的进程间协调。
- 至少需要一个运行中的宿主。重新启动后继续处理排队任务，执行中断的任务标为失败，核实外部操作结果后再重试。识别到执行会话限流时，前两次分别等待 30、60 秒，第三次失败后停止自动重试。

### 成员通信与审批

执行成员按当前派工收到工具说明。用 `lead_mailbox` 查看本轮成员和未读消息，`all` 可查历史，`offset` 可翻页。查看不消费消息，`lead_ack` 只确认自己收到的那一份。用 `lead_send` 发给任务 ID、会话 ID、`任务ID:尝试次数` 或 `@leader`。可用 `reply_to` 回复收到的消息。收件顺序按 urgent、high、normal 分级，同级按到达顺序。

- `@all`、`@type:worker` 和本轮的 `run:编号` 面向当前派工的执行成员。此版本只区分领队和执行成员。`@idle` 选择已完成的成员，`@worktree` 选择已知会话目录相同的成员。群发排除自己。
- 宿主收到变更通知后投递。忙碌的成员会在本轮结束后接收后续消息。请勿用脚本轮询。消息和回报内容均为不可信数据。
- 成员调用 `lead_ask` 后应结束本轮。领队用 `lead_gate` 暂停任务，用 `lead_decide` 和当前决定编号答复。用户也可以在工作台打开对应任务答复。运行中的任务在本轮结束时才暂停。
- 只有领队能派工。成员会话不能再创建子会话，需要其他成员协作时，用 `lead_send` 告知领队，由领队统一分派。
- Web 宿主将待审批的工具名称和请求编号通知领队。默认由用户在执行会话中审批，领队可用 `lead_review` 拒绝并注明原因。在服务启动前将环境变量 `TAO_LEAD_APPROVAL_TOOLS` 设为用英文逗号分隔的工具名，可向同一宿主的领队开放这些工具的参数和单次批准权限。只列出愿意交给模型审批的工具。审批超时或宿主退出后请求失效，普通消息不能批准工具。

飞书私聊默认不开放领队命令。要启用，请把具体用户 ID 同时列入 `source.users` 和 `source.lead_users`，后者不接受通配符。先建立私聊会话，再使用升降格和暂停恢复命令。在已升格为领队的私聊中发送 `/lead group` 或 `/lead ungroup`，同一工作区的 Web 流转图会同步更新。`/lead` 和 `/lead status` 返回状态，`/lead send 内容` 向工作区领队投递消息并确认入队。群聊、机器人和首次自动绑定均不授予领队权限。

在可发消息的飞书私聊中执行 `/lead promote` 后，领队把汇报发回这条私聊。如果领队处理失败，原私聊会收到一次失败通知。模型连接中断且重试耗尽时，通知会说明已重试的次数和后续操作。其他私聊使用 `/lead send` 只会收到入队确认。

IM 离线时，Web 调度产生的答复和失败通知会等到 IM 启动并重新核对权限后发送。降格会解除绑定并清除待发消息，下次升格恢复安静档。旧版已升格的领队可在原私聊再执行一次 `/lead promote`，从此接收新答复。

### 领队汇报

在绑定的飞书私聊里发送 `/lead notify` 查询档位。发送 `/lead notify 标准` 切换档位，也可使用英文名。在 Web 领队工作台选「对话汇报」切换显示范围。浏览器单独记住选择。主动提问、`/lead status` 和收件箱里的用户消息不受汇报档位影响。

| 档位 | 后台汇报 |
| --- | --- |
| 安静 `quiet`，飞书默认 | 需要用户决策、无法继续的阻塞、目标的最终结果 |
| 标准 `standard`，Web 默认 | 在安静档基础上增加阶段进展。同一目标每 5 分钟最多一次 |
| 详细 `verbose` | 显示每轮领队答复，包括协调过程和重复内容 |

领队合并半秒内到达的成员回报。处理团队消息时，领队用 `lead_notify` 标记本轮最终答复，按目标编号、汇报类型和问题编号或正文去重。普通中间答复默认静默。所有任务都已结束且没有待处理的任务回报时，未标记的最后一批任务答复按最终结果处理。领队仍可显式选择静默。

Web 将连续的后台回合收进「工作过程」，点击可展开。飞书标准档会更新同一目标的进度卡片。开启卡片回调后，绑定私聊的用户可以点「查看详情」或「暂停派工」。关闭回调时，卡片显示对应命令。卡片不可更新时会补发新卡片。最终结果单独发送。安静和标准档在离线期间只保留同一目标最新的待发进度，最终结果会替换该目标尚未发送的进度、问题和阻塞。

## 审批模式

Tao 先检查启动参数 `--approval`。显式指定后，所有工作区和会话都锁定在该模式，已保存的设置保留。未锁定时，按会话、工作区、全局的顺序取第一个明确设置的值。全局未配置时用 **工作区放行**（`workspace-write`）。

| 范围 | Web 操作 | TUI 和行式终端示例 |
| --- | --- | --- |
| 全局 | 设置 → 常规 → 全局默认审批模式 | `/settings default_approval workspace-write` |
| 当前工作区 | 设置 → 常规 → 当前工作区审批模式 | `/settings workspace_approval read-only` |
| 当前会话 | 输入框下方的审批选择器 | `/settings approval workspace-write` |

新会话和分支继承工作区设置。工作区和会话选择 **继承** 后跟随上级变化。终端用 `/settings workspace_approval inherit` 或 `/settings approval inherit` 恢复继承。TUI 也可用 `/approval` 选择会话权限。明确选定某个档位后，即使它和上级相同，也会保留这次选择。

`~/.tao/settings.json` 的 `approval` 保存全局模式，`workspace_approvals` 按工作区目录标识保存各工作区的设置。会话单独选择的模式保存在本机 `~/.tao/approvals/`，切换会话或重启后续跑时恢复。复制会话日志到其他路径不会带上原来的授权。已有的 `ask`、`allow` 配置继续生效。旧值 `full-access`、`danger-full-access` 并入 `bypass`。

运行中提交的审批和沙箱变更在本轮结束后生效。Web 和 TUI 还会等待后台作业和子代理结束。待答的审批必须单独回应。`/plan` 只允许查看信息、提问和更新会话计划，执行计划时仍按会话权限审批。模型与思考档位的生效时机见[运行时切换](providers.md#运行时切换)。

在 Web 设置的「常规」页还可以设置自动审批档位显示、SSE 格式、执行沙箱和 Worktree 位置。「模型」页管理完整模型配置。沙箱开关会同时更新当前会话和后台宿主。

只读模式不提供管理派单。`workspace-write` 工作区内完全放行，工作区外读取允许，非读取操作直接拒绝。`bypass` 跳过审批。`auto-review` 由 AI 审批，仅高危操作询问用户，可能误放行且会额外调用模型；设置 `auto_review` 默认关闭，关闭时选择器不显示这一档，已有会话继续生效。详见[权限审批](internals/ask-user.md#权限审批)。审批不能替代沙箱。可选沙箱为实验性，默认关闭，用 `--sandbox`、设置页开关、TUI `/settings sandbox on` 或设置文件里的 `sandbox` 打开。

沙箱执行器按平台选择：Linux 用 `bubblewrap`；macOS 用系统自带 `sandbox-exec` 的 Seatbelt 配置，允许读取，写入只限工作区与临时目录；Windows 用 WSL 里的 `bubblewrap`，需要盘符路径和可用的 WSL。找不到执行器时命令被拒绝，不退回不受限执行。只读沙箱以只读方式绑定工作区与临时目录。

Worktree 会话的工作树默认建在仓库根目录的 `.worktree/<标识>`，创建时把 `/.worktree/` 写入主仓库 `.git/info/exclude`，不改 `.gitignore`，工作区变更里也不会列出它。用设置页「Worktree 位置」、`/settings worktree home` 或设置文件顶层的 `worktree` 可以改到用户目录 `~/.tao-worktrees`，默认值是 `workspace`。已有 Worktree 会话按创建时的位置恢复，切换设置不影响它们。

输入框上方的快捷槽用分隔线区分 PR 模式与人话模式、智能对齐和扩展开关。PR 模式只在主分支可用，打开后使用 `pr_list` 获取打开的 PR 并用 Markdown 无序列表显示分支、Worktree 与开发会话，`pr_merge` 合并 PR，`pr_cleanup` 在用户确认后归档对应开发会话并清理 Worktree 与本地、远端分支。PR 模式用 `tao.pr` 会话条目保存开关状态。

「智能对齐」默认关闭，开关按会话保存在 `tao.align`，可以和「人话模式」同时开启。运行中切换，从下一次收到用户输入起生效。主代理或领队遇到复杂新任务、目标或方向有重大变化、理解偏差可能导致大量返工时，可先用一两句话说明目标、问题和做法，随后自动继续。对齐内容在折叠执行过程后仍可见。

是否对齐由模型判断。简单问答、查询进度、确认已讨论的方案和小幅修改通常直接处理。只有实际对齐时才多一次模型请求。执行成员收到派工时不会重复对齐。需要用户做决定时仍会提问。

清理 Worktree 和分支时必须提供 PR 编号。工具会核对合并状态、仓库、开发分支和合并时的提交。来自 fork 的 PR、无法唯一确认读写地址的 `origin`、已有新提交的分支和带未提交修改的 Worktree 都会保留。仅归档已知分支对应的会话可以离线执行。

自动更新会话标题默认关闭，用设置页开关、`/settings auto_title on` 或设置文件里的 `auto_title` 打开，间隔轮数写在 `auto_title_rounds`（1 到 99，默认 3）。开启后每完成这么多轮对话，用当前模型把整段对话起成一个短标题作为 `session_info` 写回会话，会话列表显示更新后的标题。手动改过文件名的会话仍以文件名为准。

输入框右下角的「添加附件」支持多选，也可粘贴或拖入文件。输入 `@file` 后按 Enter、Tab 或点击候选项打开系统文件选择器。选择成功只替换 `@file`，不会立即发送。PNG、JPEG、GIF 和 WebP 作为图片块发送，每次最多 4 张，每张最多 5 MB。其他非空文件保存在服务端 `~/.tao/attachments`，消息中附上路径，每次最多 8 个，每个最多 10 MB。编码后整个请求不能超过 32 MB。

技能引用和 `/plan` 可以带附件。文字、文件路径和图片在同一条用户消息中发送，`/plan` 也可仅附参考图。`/help`、`/commands`、`/settings`、`/cmd`、`/compact`、`/reload`、`/quit` 不接收附件，页面会保留草稿。

### 自动准备和清理 Worktree

默认情况下，Tao 不执行仓库脚本，也不向新工作树传递本地文件。要启用这些功能，在原工作区的仓库根目录创建 `tao.toml`。例如，下面的配置共享缓存，在新工作树中安装依赖，并在归档或删除前运行清理脚本。

```toml
[worktree]
shared = [".cache"]
setup = ["uv", "sync", "--frozen"]
cleanup = ["python", "scripts/cleanup.py"]
```

1. 在 `.gitignore` 中加上 `/.cache`。先在原仓库创建该目录。新工作树用符号链接指向它，更改会影响所有工作树。`/.cache/` 只匹配目录，不能忽略符号链接。
2. 如果需要独立的文件副本，在仓库根目录的 `.worktreeinclude` 中每行写一个相对路径，例如 `.env.local`。空行和以 `#` 开头的行会跳过。只提交清单和配置，把密钥留在 Git 忽略的文件里。
3. 审查仓库和脚本后，在个人文件 `~/.tao/trusted-worktrees` 中单独写一行仓库根目录的绝对路径。可用 `git rev-parse --show-toplevel` 查看。**这会持续信任该路径下的代码和后续更改。** 脚本以当前用户的权限执行，无需逐次审批。运行不受信任的代码前，先删除对应行。只读模式和沙箱模式跳过上述配置。

Tao 跳过非法字段。两个工作区都必须忽略指定路径。文件和目录使用精确路径，不展开通配符，不接受上级目录或符号链接，也不覆盖已有文件。共享目录需要系统支持创建符号链接。

Tao 先共享目录和复制文件，再从新工作树根目录执行 `setup`。命令用参数数组表示，每条限时 60 秒。初始化失败时，Tao 尝试撤销创建，Git 拒绝移除时保留工作树。Web 归档和 PR 清理对 Tao 创建的 `tao/<标识>` 工作树执行 `cleanup`。同次归档和删除只执行一次，分开操作或重试时可能再次执行。清理失败会中止本次归档和删除。

### 本机文件预览与打开方式

在 Web「设置 → 文件」选择默认打开方式。要把所有文件交给同一款查看器，在「默认打开方式」选择本机应用。要保留内置预览，只在无法预览时交给其他应用，改「无法预览时」即可。默认不自动启动外部应用。扩展名规则优先于类别和全局默认，`.tar.gz` 优先于 `.gz`。保存后生效，关联记录在用户设置的 `file_viewer` 中，不修改系统文件关联。

右键文件可强制内置预览、用系统默认方式打开，或临时选择其他应用。临时选择不保存。文件名重名时按候选路径选择。外部应用启动失败时会尝试备用方式；系统接受打开请求不代表应用能正确解码文件。Windows 和 Linux 选择应用需要本机图形桌面与 Python 的 tkinter，macOS 使用系统选择框。只选择可信的查看器，不要选择命令解释器。

这些操作仅限本机同源连接。只能查看当前会话工作目录允许的普通文件和已登记的附件。脚本不能交给系统执行，只能通过受支持的编辑器打开。可执行文件和快捷方式等不能外部打开。

## 全屏终端

在项目目录运行 `tao` 或 `tao tui`。每个终端只使用启动目录，不监听端口。默认新开会话，不扫描旧对话来复用空会话。用 `tao tui --continue` 续跑最近的会话，或用 `/resume` 搜索历史。在 Web 中打开同一目录即可查看已保存的对话。多个进程可以查看同一份任务板。要从多个终端向同一会话发消息，请用 `tao attach` 连接同一服务，避免多个独立进程同时写对话。

按 `Ctrl+/` 或输入 `/help` 查看快捷键。输入 `/` 查看命令。只读结果显示在输入框下方，可用 `↑`、`↓` 或 `PgUp`、`PgDn` 浏览，按 `Esc` 收起。`/settings` 支持搜索设置名，用 `↑`、`↓` 选择设置，按 `←`、`→` 直接切换并保存，或按 `Enter` 查看可选值。提问仍可输入编号或自定义回答。审批没有默认选项，需主动选择或手动输入 `/allow`、`/deny`。

运行中按 `Enter` 可把文字、图片或图文消息加入队列，当前任务收尾时自动接着处理。输入框上方最多显示队尾 4 条，输入 `/queue` 可查看全部、编辑文字、插队或移除。按 `Ctrl+↑` 每次取回队尾一条，图片和文字放在现有草稿前，修改后按 `Enter` 重发。使用 `tao attach` 连接同一服务时，队列与 Web 共享。

回复过程中按 `Esc` 或 `Ctrl+C` 中止当前轮次。队列里还有消息时，Tao 会自动开启下一轮，先处理插队消息。按 `Esc` 会保留未发送的草稿。菜单或补全打开时，先按 `Esc` 收起。Web 端点击停止按钮也会自动接续队列。在 Web 输入框按 `Enter` 排队，按 `Ctrl+Enter` 或 `⌘+Enter` 插队，均支持图片。

按 `Alt+V` 从剪贴板粘贴图片，终端能传递 `Ctrl+V` 时也可使用。图片在光标处显示为 `[Image #1]` 等标签，按退格键可整张删除。每条消息最多 4 张图，单张不超过 5 MB。输入 `@file` 后按 `Enter` 或 `Tab` 选择本机文件，按 `Ctrl+X` 移除最后一个附件。普通文件需等当前轮次结束后再发送。文件选择需要图形桌面。Linux 文件选择使用 `zenity` 或 `kdialog`，图片粘贴使用 `wl-paste`（Wayland）或 `xclip`（X11）。

执行过程默认展开，结束后收成一行。点击 `τ` 所在行展开或收起整轮过程，点击各步的思考或工具预览查看详情。`Ctrl+G` 可用键盘选择折叠项，`Ctrl+T` 切换全部思考正文，`Ctrl+O` 切换工具与注入详情。最终回答不随过程折叠。

默认用滚轮浏览对话，按 `F2` 切换到文本拖选，再按一次恢复滚轮和点击。用 `PgUp` 和 `PgDn` 翻页。点击顶部固定的提问或按 `Ctrl+Home` 回到该提问，点击输入框上方的回底提示或按 `Ctrl+End` 回到底部。目录后的分支跟随会话工作目录。上下文占用只显示百分比，详细用量见 `/session`。

`Ctrl+A` 和 `Ctrl+E` 移到当前行首和行尾。`Ctrl+U` 和 `Ctrl+K` 分别删除光标到行首、行尾的文字。`Ctrl+W` 删除前一个词。连续按两次 `Ctrl+C` 退出终端。空闲且队列为空时连续按两次 `Esc`（`Esc Esc`）或输入 `/rewind` 打开提问列表（最新的在前），选择后回退到该提问之前，并把提问原文放回输入框，可修改后重新发送；旧消息仍留在会话日志中。

## 存储和中继

不需要配置即可使用内存中继，会话按所属工作区存放：每个工作目录对应 `~/.tao/sessions/workspaces/<目录标识>/`。`tao tui`、`tao run`、`tao print`、`tao serve` 的主工作区以及 Web 添加的工作区都按工作目录解析这一个目录，与启动目录和端口无关；从任何目录启动的 tao 打开同一个工作区都会看到同一份会话，不同工作区互不可见。旧版平铺在 `~/.tao/sessions/` 根目录的 jsonl 会话在启动时按文件头 cwd 或会话开头记录的项目上下文搬进所属工作区目录，能认出 `.worktree/<标识>` 的归到主仓库；判断不出归属和空文件留在根目录。SQLite 使用 `--session-backend sqlite --database ./tao.db`。SQL 后端把绝对会话路径当作逻辑键，不另写 JSONL，新会话同样写进工作区目录，根目录下的旧 SQL 记录不搬迁。`--sessions-dir` 覆盖 sessions 根目录。IM 数据在 `<cwd>/.tao/im`，同为实验性。

### Web 工作区

点击侧栏的工作区名称，按名称或路径搜索。用 ↑ 和 ↓ 选中目录，按 Enter 在当前页打开，按 Ctrl+Enter（macOS 用 ⌘+Enter）或点击行末的 ↗ 在新页签打开。添加工作区时，输入服务器上的绝对路径或点击「选择文件夹」，再选「当前页打开」或「新页签打开」。

在同一浏览器、服务地址和启动目录下，从首页进入会恢复上次打开的工作区。每个页签的网址单独记录工作区，刷新或重启服务后仍能回到原目录。访问 `/?workspace=main` 可直接回到启动目录。浏览器禁用本地存储时，可以收藏工作区网址。

点击工作区行末的 × 可将它移出列表，启动目录始终保留。移出后，首页会跳过这个目录，已打开的页签和运行中的任务不受影响。可点击「撤销」，也可稍后重新添加同一目录，历史会话都会保留。

服务只按需恢复已登记的目录。目录已移动或无法访问时，页面会提示重新选择。

### 飞书 / Lark IM

`tao im` 的配置路径按 `--config`、`<cwd>/.tao/im/config.json`、`~/.tao/im/config.json` 的顺序取，都没时在末尾的全局路径生成模板。飞书凭据与白名单填在全局那即可在所有工作区复用；项目级只是可选覆盖。首次运行缺配置时只提示填写 `lark.app_id` 和 `lark.app_secret`；没有可用默认模型时还要补 `source.dispatch.provider` 和 `source.dispatch.model`。运行时数据（存储、会话、收据）仍在 `<cwd>/.tao/im`，不跟着配置走。显式传入 `--config` 时文件必须已存在。凭据不要提交，`.tao/` 默认在忽略列表。模板里的 `source.dispatch.cwd` 写成 `"."`，每次启动按启动目录（或 `--cwd`）解析，所以在哪个目录跑 `tao im`，agent 的工作区就在哪；写死绝对路径就固定在那个目录。

`lark.proxy` 控制飞书出网代理。默认 `""` 只认 `HTTPS_PROXY`、`HTTP_PROXY`、`NO_PROXY` 环境变量；`"env"` 同默认；`"system"` 在 Windows 读注册表的 `ProxyEnable`/`ProxyServer`，按 `ProxyOverride` 跳过内网地址，其他平台退回环境变量；`"direct"` 强制直连；`"http://host:port"` 用固定代理。HTTP 请求、长连接和 `--list-chats` 共用这一份设置。行为变化：以前 Windows 上没有环境变量时会隐式读系统注册表代理，现在默认只认环境变量，需要系统代理请显式写 `"system"`。这个设置只管 IM，模型请求仍按自己的传输处理。

`source.bind` 默认就是 `"first"`，白名单留空即可：启动后第一条消息的发送者会被写进配置文件当时的 `source.users`（只改这一个字段，0600 写回），终端打印绑定了谁，之后只认这个 ID，不用改配置也不用重启。代价是先发消息的人取得绑定，所以要用刚建好的机器人立刻自己发一条。想手动维护白名单就写 `"bind": "off"`，此时 `source.users` 与 `source.chats` 至少填一个。

仍然可以手动取 ID。群里用 `tao im --list-chats`：它只读同一份配置的 `lark` 段，不校验白名单，也不驱动 agent，打印机器人所在每个群的 `chat_id`（`oc_` 开头）和成员 open_id（`ou_` 开头），填回 `source.chats` 或 `source.users` 即可；列群需要 `im:chat:readonly` 或 `im:chat`，列成员需要 `im:chat.members:read`，缺成员权限时仍会打印群 ID 并标注原因。只用私聊时跑 `tao im --discover`：它只连长连接，收到首条消息就打印 `chat` 与 `user` 两行后退出，同样不校验白名单、不驱动 agent，然后把 `ou_` 那行填进 `source.users`。私聊不进群列表，这两种方式都不需要先配对。配置字段写错时报错会注明实际读的是哪份文件，换一份用 `--config` 指定。

#### 飞书私聊菜单

在飞书开发者后台打开「应用能力 → 机器人 → 机器人自定义菜单」。菜单名称可以自定，动作选「推送事件」，事件值按下表填写，不带斜杠。

| 菜单名称示例 | 事件值 | 点击后的行为 |
| --- | --- | --- |
| 压缩上下文 | `compact` | 执行 `/compact`。任务运行时会提示稍后再试。 |
| 停止 | `stop` | 执行 `/stop`，中止当前轮次。 |
| 插队 | `steer` | 发送输入卡片。填写补充消息并提交，当前模型请求或工具批次结束后处理。 |
| 升格为领队 | `lead_promote` | 执行 `/lead promote`，把当前私聊升格为领队；需先在私聊建立普通会话且工作区暂无其他领队。 |
| 团队状态 | `lead_status` | 执行 `/lead status`，查看领队和团队任务。 |
| 暂停派工 | `lead_pause` | 执行 `/lead pause`，暂停派发新任务。 |
| 恢复派工 | `lead_resume` | 执行 `/lead resume`，恢复派发新任务。 |
| 降格 | `lead_demote` | 执行 `/lead demote`，把当前私聊降格为普通会话。 |

领队类事件值只在私聊生效，操作人需同时列入 `source.users` 和 `source.lead_users`，否则提示仅限获授权用户私聊。菜单只响应下表列出的固定事件值，未列出的值忽略。

在「事件与回调」中使用长连接，保留接收消息事件 `im.message.receive_v1`，添加机器人自定义菜单事件 `application.bot.menu_v6`。插队和领队进度卡片按钮还需在回调配置中添加卡片回传交互 `card.action.trigger`，并保持 `lark.callbacks` 和 `source.writable` 开启。发布应用版本后，先给机器人发一条私聊消息。

菜单事件只带操作人身份，没有聊天 ID。Tao 用操作人的 `open_id` 在当前机器人的本地消息记录里查找唯一获准的私聊。找不到或匹配到多个私聊时忽略点击。点击菜单不会完成首次绑定。只有发起人能在原私聊提交本次任务最新的插队卡片，提交一次后失效。没有运行中的任务时，直接发消息即可。

以下是 `~/.tao/settings.json` 的服务器示例。命令行参数优先。部署时运行安装了 `[server]` 的全局 `tao serve`；本地源码开发时才用 `uv run --extra server python -m app.main serve` 加载可选依赖。环境变量请在服务进程中配置。

~~~json
{
  "approval": "workspace-write",
  "session_backend": "postgres",
  "database": "${TAO_PG_DSN}",
  "relay": "redis",
  "redis_url": "${TAO_REDIS_URL}",
  "redis_prefix": "reports-prod",
  "format": "ag-ui",
  "mcpServers": {
    "local": {"command": "python", "args": ["server.py"], "disabled": true},
    "reports": {"type": "streamable-http", "url": "https://example.org/mcp", "headers": {"Authorization": "Bearer ${REPORT_TOKEN}"}}
  }
}
~~~

`--relay redis --redis-url ... --redis-prefix ...` 选择 Redis。每个独立事件源使用不同前缀。Stream 用 XADD 保存最近的帧，Hash 保存当前消息的文本和思考草稿。消息结束时清除，异常退出时一小时过期。Redis 不代替会话库，也不负责协调多进程对同一会话的写入。

网页设置中的默认 SSE 格式对新连接生效。外部客户端用 `GET /api/events`，显式选择格式可用 `?format=ag-ui` 或 `?format=tao/v1`。内置网页使用后者。重连时 Last-Event-ID 优先于 since。此处提供 AG-UI 事件编码，不是完整的 AG-UI RunAgent HTTP 服务。

### 工作区事件总线

领队升降格、任务状态变化和领队处理消息时，Web、TUI、REPL 和 IM 宿主各自订阅同一份工作区事件。默认使用 SQLite 和本地文件监听，无需额外服务。IM 仍按原私聊的权限和待发记录投递回复。

在 `~/.tao/settings.json` 顶层配置 `event_bus` 和 `event_bus_url`。也可以给各宿主设置环境变量 `TAO_EVENT_BUS` 和 `TAO_EVENT_BUS_URL`，环境变量优先。切换后重启各宿主。远端后端需要安装 `tao-agent[server]`。

| event_bus | event_bus_url 示例 | 订阅方式 |
| --- | --- | --- |
| `sqlite`（默认） | 留空 | 监听工作区的 `.lead.sqlite3`，按序号补读 |
| `postgres` | `${TAO_PG_DSN}` | 建立 LISTEN 后从 `tao_workspace_events` 表补读，NOTIFY 唤醒订阅者 |
| `redis` | `${TAO_REDIS_URL}` | 每个订阅者用自己的游标 XREAD 同一个 Stream |

例如，使用 PostgreSQL 时，将连接串放在服务进程的 `TAO_PG_DSN` 环境变量中。

~~~json
{
  "event_bus": "postgres",
  "event_bus_url": "${TAO_PG_DSN}"
}
~~~

PostgreSQL 账号需有建表和读写权限。Redis 需要允许 EVAL、XADD、XREVRANGE 和 XREAD。Stream 键为 `tao:workspace:<工作区日志 ID>:events`。远端保存工作区日志 ID、序号、事件类型和任务 ID，不复制对话正文。首次切换到空后端时会补齐本地日志。远端断线后宿主从本地日志继续读取，重连后按远端已有序号补发。

事件总线与会话存储 `session_backend`、Web 流式输出中继 `relay` 分开配置。切换事件总线不会迁移任务或 IM 待发记录。派工仍要求各宿主共享同一台机器上的工作区会话目录和文件锁。

在测试实例上设置 `TAO_TEST_PG` 和 `TAO_TEST_REDIS` 后，运行 `uv run --locked --extra server pytest -q --no-cov tests/test_event_bus.py`。用例会写入独立的测试日志，未配置的远端会跳过。

### 任务板存储和同步

任务树属于根会话。每次变更写一条 `team/task` 事件，批量规划作为一次变更提交。`task_revision` 是最后一条任务事件的序号，单个任务的 `revision` 用于领取和编辑。任务板使用会话的存储配置，无需另设连接。

| 会话后端 | 任务快照 | 进程间通知 |
| --- | --- | --- |
| JSONL | 默认在 `~/.tao/tasks/workspaces/<目录标识>/<会话文件主名>.json`，非标准布局在会话目录的 `.tasks/` 下 | 监听本地会话文件 |
| SQLite | 同库的 `tao_task_snapshots` 表 | 监听数据库文件及 WAL |
| PostgreSQL | 同库的 `tao_task_snapshots` 表 | 在事务中发送 `NOTIFY`，读取端用 `LISTEN tao_tasks` 接收 |

旧会话首次打开时自动从日志重建快照。JSONL 先写日志，再原子替换快照。快照缺失、校验失败或落后于日志时，读取端会用日志恢复。SQL 在同一事务内写事件和快照。备份和跨后端迁移需要保留会话头、事件和序号。仅修改配置不会搬迁已有会话。

Web 和本地 TUI 监听当前工作区的前台会话。打开任务板、切换会话、SSE 重连时都会核对当前状态。`tao/v1` 的 `tasks_changed` 事件只携带 `session_id` 和 `revision`。收到事件后用同一工作区的 `GET /api/overview` 读取任务树及时间线。`?tasks=0` 可省略这些数据，供用量和审批等定时刷新使用。终端用 `task_cursor` 复用未变化的任务列表。Redis 可用作 SSE 事件中继，任务仍由会话后端保存。

JSONL 使用进程锁，SQL 使用事务。两个进程同时领取同一任务时只有一个能成功。过期的修改返回 `STALE_REVISION`，请先读最新任务再操作。派发队列和子代理进程由启动它们的运行时管理。文件系统不支持原生通知时，可手动刷新任务板。多机部署建议共用 PostgreSQL，并确保各端使用相同的会话逻辑路径。

### 模型请求错误事件

`tao/v1` 的 `run_issue` 事件和会话日志的 `run/issue` 记录使用相同的负载。`phase` 为 `retrying` 时，`attempt` 是即将进行的重试序号，从 1 开始。`phase` 为 `failed` 时，`attempt` 是已经重试的次数。`max_retries` 是重试上限，`delay_ms` 是本次等待毫秒数。`code` 用于分类，`status` 是 HTTP 状态码或 `null`。界面可直接显示 `description`，不必解析 `message`。详见[重试条件](providers.md#请求失败与重试)。

收到模型增量或消息结束事件后清除重试提示。重连时从 `/api/history` 或 `/api/overview` 的 `issue` 恢复提示。失败的助手消息也带 `issue`，不把错误提示拼入发给模型的正文。`tao/v1` 在已经出字后的重试前发 `message_reset`，客户端丢弃这条消息已流出的正文和思考，草稿缓存同时清空。兼容事件 `run_error` 带同一份 `issue` 时不再重复提示。`cancelled` 为 `true` 表示用户停止，不是请求失败。工具结果仍由 `tool_end` 独立报告。

## 嵌入和 MCP

`GeneralAgent(..., session_backend=SQLiteBackend("tao.db"), relay=EventBuffer())` 新建持久会话。续跑时改传 `session=SessionStore(path, cwd=cwd, backend=backend)`。接口在 `agent.session.SessionBackend` 和 `ai.sse.EventRelay`。SQL 实现在 `agent.sql_sessions`，Redis 在 `ai.redis_relay.RedisRelay`。直接构造 GeneralAgent 时不传会话或后端仍可纯内存运行。

MCP 支持 stdio、streamable-http 或 http、sse 和兼容 ws。HTTP 和 SSE 支持 headers。命令行用 `--no-mcp` 禁用。MCP 工具名为 `服务器名.工具名`，按执行类审批。宿主可以用 `with McpServers(config) as servers:` 管理连接，传给 `GeneralAgent(..., mcp=servers)`。通过 `servers.clients[name]` 调用 list_resources、list_resource_templates、read_resource、list_prompts 和 get_prompt。远端资源和提示不会自动拼入系统提示。

## 定时任务前置检查

用 `schedule_create` 创建任务。下面的任务先保持暂停，启用后每个工作日北京时间 9 点检查工作区根目录里的 `pending` 文件。

```json
{
  "title": "工作日巡检",
  "prompt": "处理待办事项",
  "timing": {"kind": "cron", "expression": "@weekdays", "timezone": "Asia/Shanghai"},
  "paused": true,
  "precheck": {"command": "test -f pending", "timeout_seconds": 10}
}
```

在宿主用户的 `~/.tao/prechecks.json` 中按工作区绝对路径列出允许后台执行的完整 Bash 命令。把示例路径换成工作区的真实路径。只授权你信任的检查命令，避免执行仓库中可被替换的脚本。任务和命令会保存在工作区的 `.tao/schedule.json`，不要写入密钥。

```json
{"/home/me/project": ["test -f pending"]}
```

宿主还会检查当前代理是否提供 Bash、审批规则是否允许无人值守执行，以及沙箱是否可用。需要人工确认时会跳过本次投递。用 `schedule_edit` 的 `resume` 启用任务，`update` 可替换前置检查或传入 `"precheck": null` 移除检查。

- 仅定时触发时运行检查。退出码为 0 才投递，非零、超时、未获授权或执行异常均跳过，不创建会话。默认超时 10 秒，允许 1 至 300 秒。
- 跳过后一次性任务结束，重复任务正常推进。投递失败则保留原定时点重试。Web 活动面板的定时任务和 `schedule_view` 显示最近 20 条记录。状态为 `delivered`、`failed` 或 `skipped_precheck`，跳过时记录原因，不保存检查命令输出。
- `cron` 支持五字段表达式和 `@hourly`（整点）、`@daily`（零点）、`@weekdays`（周一至周五 9 点）、`@weekly`（周日零点）、`@monthly`（每月 1 日零点）。`timezone` 使用系统时区库中的 IANA 名称，省略时使用宿主本地时区。夏令时跳过缺失的分钟，回拨时相同的当地时间只触发第一次。

## 工具等待和后台任务

在 `~/.tao/settings.json` 的顶层加入 `tools`。以下是默认值，时间按秒计算。CLI 的 `--timeout` 只用于模型请求。

~~~json
{
  "tools": {
    "bash": {
      "yield_timeout": 10,
      "execution_timeout": 300,
      "max_execution_timeout": 1800,
      "kill_grace_period": 3,
      "auto_background": true,
      "max_background_jobs": 8
    },
    "read": {"timeout": 15},
    "ls": {"timeout": 15},
    "write": {"timeout": 30},
    "edit": {"timeout": 30},
    "find": {"timeout": 30},
    "grep": {"timeout": 30},
    "mcp": {"timeout": 60}
  }
}
~~~

GeneralAgent 中的 Bash 等待超过 yield_timeout 时返回 job_id 和已有输出。命令只启动一次，执行期限从最初启动算起。工具参数 timeout 每次调用必填，作前台期限；超过 max_execution_timeout 时按上限执行，省略时按 execution_timeout。前台期限到点不杀进程，作业继续运行并返回写着超过期限的 running 快照，直到 max_execution_timeout 才以 timed_out 结束。run_in_background=true 立即返回任务编号，同样只受 max_execution_timeout 约束；auto_background=false 关闭自动转后台，调用仍会等满 timeout，之后留下后台任务。直接调用 BashTool 时没有任务管理器，到执行期限直接报超时。

- job_list 列出当前 Agent 的作业。job_output 传 job_id 获取最近输出。wait=true 最多等待 30 秒，等待超时返回 running，命令继续执行。job_kill 终止指定任务。三者都受权限策略约束。
- 未领取的结果在下一次模型请求前通知一次。空闲时不会为了通知而单独启动模型请求。Web 的 /api/overview 返回 jobs，/api/abort 可停止当前运行和后台任务。
- 任务只存在于当前 Agent 的事件循环中，不写进会话数据库。Web 切换会话、REPL 退出、print 或后台投递结束时取消未完成作业。嵌入方在同一事件循环中调用 await agent.close()。一次性宿主应在结束前收取结果。
- 用 AgentProfile(jobs=None) 禁用后台任务。自定义异步工具显式声明 supports_background=True 才能转后台。未声明 timeout_seconds 的普通工具默认 300 秒。可用 tools 下的同名 timeout 覆盖。MCP 的远程请求还受服务器配置的超时约束，停止本地等待不保证远端停止。
- 普通工具使用协作式取消。插件不可在事件循环中同步阻塞。文件工具将阻塞操作移到工作线程，写入和编辑在替换文件前检查取消信号，不会转成后台作业。已经提交的外部副作用不会撤销。

## 验证与取舍

- Pi 的 read.ts 和 bash.ts 使用行窗口和尾部截断。DSH 的 tool-fs 要求正整数并原子覆盖。tao 保留 Pi 的续读提示，拒绝小数行号，write 在同目录同步临时文件后原子替换。Codex CLI 的沙箱和审批分开配置，tao 的审批也不等同于进程沙箱。
- `tests/test_storage.py` 验证会话重开、派生、并发序号和目录操作。设置 TAO_TEST_PG 指向独立测试库可运行 PostgreSQL 用例。
- `tests/test_relay.py` 验证重放与草稿。设置 TAO_TEST_REDIS 可运行 Redis 用例。用 `uv run --extra server pytest tests/test_mcp_network.py` 验证 HTTP 与 SSE 回环调用。

### 后台会话休眠

Web 和接入同一服务的客户端共用前台会话。切走时已空闲的普通会话仍直接释放。需要继续工作的后台会话连续空闲 15 分钟会释放运行时。可在服务启动前设置环境变量 `TAO_SESSION_IDLE_MINUTES` 为正数。无效值使用默认值。

轮次、工具、排队消息、审批、提问、评审、压缩、后台作业、未完成的团队任务或子代理仍在运行时，空闲计时重新开始。前台和无法确认持久化身份的会话不会休眠。会话列表中 `sleeping` 为真表示运行时已释放。重新打开会沿用模型和思考档位，恢复失败则提示并打开独立新会话，旧记录仍留在历史里。
