# 回复风格与本轮实时信息

## 本轮范围与发散检查

覆盖 QQ Registry 主链路、旧 Function Calling 和 Dashboard 对话入口；不改好感度、群消息发送权限、管理员权限、数据库结构或用户保存的 prompt。目标是减少自我辩护、改善即时信息获取和情绪互动，而不是让模型把未知说成已知。

- 人设、动态写作约束和最终输出都检查防御性说明；有来源的报道自然归属，不要求用户看证据审计清单。
- 每轮重新判断时效，近期事实必须先取得本轮工具观察值；旧群记忆不是当前新闻。闲聊、情绪支持、稳定知识和群内回忆不硬塞无关搜索。
- 球员评价默认比较当前俱乐部及国家队的最新完赛，读取出场和统计；未出场与缺失出场记录分开处理。明确指定日期或对阵的提问仍查指定比赛，不以最新比赛替换。
- 同时考虑搜索超时、空结果、跑题结果、源字段丢失、国家队比俱乐部更晚、未来赛程、未出场和姓名重音。没有取得数据时保持简短，不用旧印象补造事实。
- 情绪交互允许机智回怼直接辱骂，支持庆祝、安慰和吐槽；不攻击家人或身份群体，不威胁、不泄露隐私，明确要求停止回复时尊重结束。
- 行为扩展使用现有 Behavior Policy：`reply.temperature` 支持按群持久化和 TTL。权限和跨群边界不受温度或 prompt 影响。暂不增加供应商、付费搜索或数据库迁移。

## 实现入口

- `plugins/arteta_agent/response/contract.py`：共同写作约束、温度校验和群策略温度；保留最后一条真实用户问题。
- `plugins/arteta_agent/response/quality.py`：检测防御性套话并最多要求一次保留事实的重写，不靠正则删除事实或改写比分。
- `plugins/arteta_agent/tools/player_match.py`：只读 ESPN 球员解析、俱乐部/国家队赛程、比赛详情；上游瞬态错误有限重试，固定公网 API，不接受任意抓取地址。
- `planning/plan_builder.py`：球员评价先执行实时比赛工具，成功后省去重复搜索；缺数据回退现有搜索，禁用策略仍生效。
- `runtime/runner.py`：多球员比较须完成各球员查询后才跳过搜索；跳过项补齐明确标为未执行的协议响应，不伪造工具成功，避免模型网关因悬空 tool call 返回 400。Registry 和旧循环的最后一轮均允许一次有界风格重写，不回显内部重写指令。
- `service.py` / `executor.py`：Dashboard/旧 Function Calling 的兼容实时入口只暴露并执行公开足球/Web 只读工具，不获得群记忆、跨群、写入或管理权限。
- `tools/web/`：保留搜索正文和发布时间；空结果不是成功，有已识别球员/球队的查询过滤明显跑题结果，并继续后端回退。
- `current_source_leads` 为积分榜、阿森纳赛程、球员新闻和 Python 官方版本提供可访问的一手数据/媒体入口；其他问题继续使用现有搜索链。

## 配置与回滚

`DEEPSEEK_TEMPERATURE` 默认由 `0.9` 提高为 `1.15`，范围 `0..2`，显式配置仍优先；非法值、NaN、无穷值使用默认。`reply.temperature` 群策略可以临时覆盖，过期恢复配置值。激活判断仍为 `0`、画像分析仍为 `0.3`，不会随聊天温度升高。

增量部署必须备份覆盖的源文件和 `.env.prod`，仅更新温度项，不覆盖 Dashboard 保存的 `config/prompts.json`、行为策略、数据库或 Chroma 数据。回滚恢复备份源码与温度项后重启 Bot 和 Dashboard。

## 验证

确定性覆盖：

```bash
python -m pytest tests/test_arteta_reply_optimization.py tests/test_arteta_player_match.py tests/test_arteta_agent_football_freshness.py tests/test_arteta_prompt_style.py -q
```

在线评测使用生产网关和真实只读工具，无 QQ 消息发送：

```bash
python tools/evaluate_reply_optimization.py --env-file .env.prod --output artifacts/reply-optimization/live.json --concurrency 2
```

内置三组：直接表达 10 条、实时信息 12 条、情绪互动 12 条。保存真实回答、工具 trace、原始公开观察值、耗时和语义评审；评审必须按本轮来源检查，不允许用评审模型的旧记忆否认现场数据。程序退出非零代表仍有失败，不能只凭搜索工具 `ok` 就宣布通过。模型评审是辅助证据，仍需人工阅读回答和源数据；网络错误与内容失败分开记录。

逐项问题、回答要点、自动评审和源文复核结论见 [本轮验收记录](reply-optimization-acceptance.md)。原始记录保留失败轮次，不覆盖或删除历史失败来制造全绿。
