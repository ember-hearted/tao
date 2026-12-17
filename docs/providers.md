# 模型配置

内置表是 `src/ai/providers/models.json`. 用户文件默认 `~/.tao/models.json`. 环境变量 `TAO_MODELS_FILE` 指向其它文件; 该路径必须存在, 缺文件会报错. 默认路径不存在时只使用内置表.

加载时先读内置表, 再按供应商 id 覆盖, 模型按 id 覆盖, 未写的字段沿用旧值. 密钥只记环境变量名, 不记值.

`serve` 不需要先配密钥. 启动后可在网页编辑模型列表或切换模型. 每次请求重新读取 `models.json` 和 `~/.dsh/.credentials.yaml` 的 `refs` (`DSH_CREDENTIALS` 可改路径). 凭据文件可以不存在, 此时使用进程环境. 在服务启动后修改另一个终端的环境变量不会改变现有进程, 可改凭据文件后直接重试.

`print`、`run`、`serve` 的 `--provider` 与 `--model` 缺省时优先默认供应商和默认模型, 否则用表里的第一个可用项.
