# 模型配置

默认不含供应商. 包内的 `src/ai/providers/models.json` 是空表, 供应商与模型来自用户文件 `~/.tao/models.json`. 环境变量 `TAO_MODELS_FILE` 指向其它文件; 该路径必须存在, 缺文件会报错.

加载时先读内置表, 再按供应商 id 覆盖, 模型按 id 覆盖, 未写的字段沿用旧值. 用户文件里的供应商条目可写 `{"disabled": true}` 隐藏内置供应商, 写 `{"disabled": false}` 时按独立供应商读取, 不继承内置条目.

## 接口协议

网页「设置 → 模型 → 模型配置」中添加或展开供应商，选择「接口协议」，填写 Base URL 和可选的 API Key，再添加模型并保存。同一供应商下的模型共用协议。已保存的 API Key 留空时保持原值。当前使用的供应商需先切换模型才能删除。

| 接口协议 | 供应商的 `api` 字段 | Base URL 示例 | 请求与鉴权 |
| --- | --- | --- | --- |
| OpenAI Chat Completions（默认） | `openai-completions` 或 `openai` | `https://api.example.com/v1` | 追加 `/chat/completions`，使用 Bearer |
| Anthropic Messages | `anthropic-messages` 或 `anthropic` | `https://api.anthropic.com` | 追加 `/v1/messages`，使用 `x-api-key` 和 `anthropic-version: 2023-06-01` |

Anthropic 也接受以 `/v1` 或 `/v1/messages` 结尾的地址，已有路径不会重复拼接。可在 `~/.tao/models.json` 中直接配置，模型 ID 和输出上限按实际端点填写。

```json
{
  "providers": {
    "claude": {
      "api": "anthropic-messages",
      "baseUrl": "https://api.anthropic.com",
      "apiKey": "$ANTHROPIC_API_KEY",
      "models": [{"id": "claude-sonnet-4-6", "maxTokens": 8192, "input": ["text", "image"]}]
    }
  }
}
```

Anthropic 使用独立的思考块，在同一供应商和模型下回放带签名的思考。仅对支持自适应思考的模型启用「推理等级」。档位映射到非空值时，发送 `thinking.type = adaptive` 和 `output_config.effort`。其它端点可关闭推理等级，按端点要求配置额外请求体。

## 额外请求体

模型条目可写 `extraBody`, 值为 JSON 对象或 `null`. 发出 HTTP 请求前, 适配器把该对象递归合并进请求体: 两边都是对象时向下合并, 否则用 `extraBody` 的值覆盖或新增. 可用于 `chat_template_kwargs`、`enable_thinking`、`top_p`、`seed`、`service_tier` 以及代理自定义字段. 合并发生在构造请求之后、真正发送之前, 因此可以覆盖适配器已经写入的同名键.

用户文件覆盖已有模型时:

- 省略 `extraBody`: 沿用已有值
- 写成 `null`: 清空为不追加
- 写成对象: 与已有 `extraBody` 深合并, 用户键扩展或覆盖同名键; 已有值为空时直接使用该对象

网页「设置 → 模型」把该字段显示为可选 JSON 对象. 留空表示不追加. 保存其它模型字段时不会丢掉已有的 `extraBody`.

## 智能对齐与收尾时的工具选择

智能对齐只在新用户输入的首次请求中增加可选工具 `align_request` 和使用说明。它沿用常规的 `StreamRequest.tool_choice`，不强制工具调用。模型未调用时不会增加请求。

- 启用人话模式或收尾开关的执行阶段，使用 OpenAI Chat Completions 协议的 GPT、DeepSeek 等模型在支持工具时会收到 `tool_choice: "required"`，可调用业务工具或发出 `finish` 信号。如果端点在首个响应片段前返回 HTTP 400 或 422 并指出 `tool_choice` 有问题，适配器会保留工具声明，去掉该参数重试一次。同一适配器实例在相同思考档位下会沿用自动选择。其他协议依靠工具描述引导收尾。
- 收尾开关触发的最终答复阶段，循环指定 `none`。适配器从请求体移除 `tools` 和 `tool_choice`，历史工具声明、请求钩子和 `extraBody` 都不能重新开启工具。模型仍能看到历史工具结果。

## 图片输入和历史回放

按实际端点能力设置模型的 `input`。支持图片的端点填写 `["text", "image"]`，纯文本端点填写 `["text"]`。同名模型在不同供应商处的能力可能不同。

纯文本模型不接收新图片。队列里仍有图片时，先处理或取回图片再切换到纯文本模型。两种适配器给纯文本模型回放历史时，会保留文字并用文字标记替代图片。会话文件仍保留原图，切回视觉模型后可以继续使用。

## 思考回放字段（仅 OpenAI Chat Completions）

在「设置 → 模型」中找到目标模型的「思考回放字段」。若端点支持在历史助手消息中接收独立思考，填入 `reasoning_content`。保存后，模型条目的对应配置为 `"compat": {"reasoningField": "reasoning_content"}`。正文保留在 `content`。该字段独立于思考档位和流式响应字段。

旧配置中的 `tai-test/deepseek-v4.1-flash-1017` 条目缺省使用 `reasoning_content`。显式配置优先。清空并保存会写入 `null`，恢复将思考合入正文的兼容行为。不要把该字段设为 `role`、`content` 或 `tool_calls`。

## 密钥

例如在用户文件中配置一个供应商 (替换示例值, 不要加 `Bearer ` 前缀):

```json
{
  "providers": {
    "my-provider": {
      "baseUrl": "https://api.example.com/v1",
      "api": "openai-completions",
      "apiKey": "$MY_PROVIDER_API_KEY",
      "models": [{"id": "my-model"}]
    }
  }
}
```

- `apiKey` 是供应商字段, 也可以直接写明文密钥. 写 `"$MY_PROVIDER_API_KEY"` 或 `"${MY_PROVIDER_API_KEY}"` 时引用环境变量.
- 不需要鉴权时用 `null` 或省略. 嵌入时显式传入的 `api_key` 优先于文件配置.
- 明文密钥只放在当前用户可读的配置文件中, 不要提交到仓库. Web 模型列表不会返回该字段, 只返回 `api_key_env` 与 `has_api_key`, 保存模型列表时保留原值.

## 运行时切换

在 `tao run`、TUI 或网页输入 `/settings model 供应商/模型` 和 `/settings thinking high`。TUI 可按 Ctrl+L 或 Shift+Tab，网页可点右上角模型标签。切换只改变当前会话，已发出的请求及其工具批保持原配置。同一轮内，工具结果返回后的下一次请求就会使用新模型和思考档位。目标无效或流工厂失败时保留原选择。

`run`、独立 TUI 和 `serve` 每次实际请求都重读模型表与凭据文件。网页保存当前模型的参数时也会刷新自动推断的上下文窗口。切换不重新加载扩展、MCP、存储后端或进程环境。

## 请求失败与重试

两种协议发生连接中断、超时、空响应或返回 HTTP 408、429、5xx 时，tao 默认最多重试 3 次。首次等待约半秒，随后按指数退避并加入随机偏移。服务端指定等待时间时优先使用，超过 60 秒则直接报错。`--timeout` 控制单次网络操作的超时，默认 60 秒，不是整轮的时间上限。

重试只重发当前模型请求，不重新执行已完成的工具。上游可能已经处理过这次请求，重试可能产生额外用量。收到正文、思考或工具调用片段后照样重试：tao 丢弃这条消息已经流出的内容，从头重新生成，不执行残缺的工具调用。流中途上游返回的错误分片算服务端错误，同样重试，错误里的 `error.message` 压成一行接在原因后面。鉴权失败、配置错误、响应格式不合法时直接报告原因。HTTP 失败时把错误体里的 `error.message` 压成一行接在原因后面，没有 JSON 结构时用正文开头那段。

网络异常记录会注明出错阶段和异常类型。系统提供错误码时会显示 `errno`，遇到 `IncompleteRead` 时还会显示已读字节数和已知的剩余字节数。为避免泄露凭据，记录中省略网络异常原文和未读完的响应内容。

发送请求前给没有结果的工具调用补一条占位工具消息。进程在工具执行中途退出会留下这样的历史，缺少配对的工具结果可能导致端点拒绝后续请求。

Web 和 TUI 在当前会话中显示重试进度，`run` 和 `print` 写入标准错误。停止本轮会取消后续重试。失败后可查看历史中的原因，修正设置或切换模型后发送“继续”。

## 加载时机

`serve` 不需要先配密钥. 启动后可在网页编辑模型列表或切换模型. 凭据文件使用 `~/.dsh/.credentials.yaml` 的 `refs` (`DSH_CREDENTIALS` 可改路径). `print`、`run` 和 `serve` 都不要求凭据文件存在. 使用环境变量引用时, `refs` 同名值优先于进程环境. 在服务启动后修改另一个终端的环境变量不会改变现有进程, 可改凭据文件后直接重试.

`print`、`run`、`serve` 的 `--provider` 与 `--model` 缺省时优先默认供应商和默认模型, 否则用表里的第一个可用项.
