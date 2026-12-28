# 模型配置

默认不含供应商. 包内的 `src/ai/providers/models.json` 是空表, 供应商与模型来自用户文件 `~/.tao/models.json`. 环境变量 `TAO_MODELS_FILE` 指向其它文件; 该路径必须存在, 缺文件会报错.

加载时先读内置表, 再按供应商 id 覆盖, 模型按 id 覆盖, 未写的字段沿用旧值. 用户文件里的供应商条目可写 `{"disabled": true}` 隐藏内置供应商, 写 `{"disabled": false}` 时按独立供应商读取, 不继承内置条目.

## 额外请求体

模型条目可写 `extraBody`, 值为 JSON 对象或 `null`. 发出 HTTP 请求前, 适配器把该对象递归合并进请求体: 两边都是对象时向下合并, 否则用 `extraBody` 的值覆盖或新增. 可用于 `chat_template_kwargs`、`enable_thinking`、`top_p`、`seed`、`service_tier` 以及代理自定义字段. 合并发生在构造请求之后、真正发送之前, 因此可以覆盖适配器已经写入的同名键.

用户文件覆盖已有模型时:

- 省略 `extraBody`: 沿用已有值
- 写成 `null`: 清空为不追加
- 写成对象: 与已有 `extraBody` 深合并, 用户键扩展或覆盖同名键; 已有值为空时直接使用该对象

网页「设置 → 模型」把该字段显示为可选 JSON 对象. 留空表示不追加. 保存其它模型字段时不会丢掉已有的 `extraBody`.

## 思考回放字段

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
- 网页「设置 → 模型」的「模型配置」区按供应商分组: 先添加供应商 (供应商 ID、Base URL 与可选 API Key), 再在该供应商下添加模型并一起保存. 新增供应商写入用户文件的 `providers.<id>`, 含 `baseUrl`、`api: "openai-completions"`、可选 `apiKey` 和 `models`. 已有供应商可改 Base URL 与 API Key (留空保持原值); 供应商均可删除, 当前正在使用的供应商需先切换当前模型.

## 运行时切换

在 `tao run`、TUI 或网页输入 `/settings model 供应商/模型` 和 `/settings thinking high`。TUI 可按 Ctrl+L 或 Shift+Tab，网页可点右上角模型标签。切换只改变当前会话，已发出的请求及其工具批保持原配置。同一轮内，工具结果返回后的下一次请求就会使用新模型和思考档位。目标无效或流工厂失败时保留原选择。

`run`、独立 TUI 和 `serve` 每次实际请求都重读模型表与凭据文件。网页保存当前模型的参数时也会刷新自动推断的上下文窗口。切换不重新加载扩展、MCP、存储后端或进程环境。

## 请求失败与重试

兼容 OpenAI 的端点发生连接中断、超时、空响应或返回 HTTP 408、429、5xx 时，tao 默认最多重试 3 次。首次等待约半秒，随后按指数退避并加入随机偏移。服务端指定等待时间时优先使用，超过 60 秒则直接报错。`--timeout` 控制单次网络操作的超时，默认 60 秒，不是整轮的时间上限。

重试只重发当前模型请求，不重新执行已完成的工具。上游可能已经处理过这次请求，重试可能产生额外用量。收到正文、思考或工具调用片段后照样重试：tao 丢弃这条消息已经流出的内容，从头重新生成，不执行残缺的工具调用。流中途上游返回的错误分片算服务端错误，同样重试，错误里的 `error.message` 压成一行接在原因后面。鉴权失败、配置错误、响应格式不合法时直接报告原因。HTTP 失败时把错误体里的 `error.message` 压成一行接在原因后面，没有 JSON 结构时用正文开头那段。

发送请求前给没有结果的工具调用补一条占位工具消息。进程在工具执行中途退出会留下这样的历史，不补的话兼容 OpenAI 的端点会以 400 拒掉后续每一轮请求。

Web 和 TUI 在当前会话中显示重试进度，`run` 和 `print` 写入标准错误。停止本轮会取消后续重试。失败后可查看历史中的原因，修正设置或切换模型后发送“继续”。

## 加载时机

`serve` 不需要先配密钥. 启动后可在网页编辑模型列表或切换模型. 凭据文件使用 `~/.dsh/.credentials.yaml` 的 `refs` (`DSH_CREDENTIALS` 可改路径). `print`、`run` 和 `serve` 都不要求凭据文件存在. 使用环境变量引用时, `refs` 同名值优先于进程环境. 在服务启动后修改另一个终端的环境变量不会改变现有进程, 可改凭据文件后直接重试.

`print`、`run`、`serve` 的 `--provider` 与 `--model` 缺省时优先默认供应商和默认模型, 否则用表里的第一个可用项.
