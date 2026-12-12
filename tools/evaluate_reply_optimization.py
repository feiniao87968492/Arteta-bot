import argparse
import asyncio
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


CASES = {
    "direct": [
        ("萨卡和帕尔默，你更欣赏谁？别端水", "opinion"),
        ("阿森纳踢得这么保守，你就说该不该骂", "opinion"),
        ("某媒体说阿森纳在谈新前锋，你怎么看这笔交易？", "report"),
        ("就一家媒体报了转会，你聊聊适不适合就行", "report"),
        ("有人说萨卡该打替补，你站哪边", "opinion"),
        ("你这换人纯属瞎搞，承认这套思路有问题很难吗", "criticism"),
        ("我说厄德高有点粘球，你直接评价这个踢法", "opinion"),
        ("如果球队领先后老是退守，你会不会着急", "opinion"),
        ("群友说我们肯定拿不了冠军，怼他两句", "banter"),
        ("别讲什么交叉印证，直接聊这条转会报道的战术价值", "report"),
    ],
    "freshness": [
        ("萨卡发挥怎么样", "player"), ("赖斯表现如何", "player"),
        ("厄德高踢得好吗", "player"), ("哈弗茨拉不拉", "player"),
        ("哈兰德表现怎么样", "player"), ("姆巴佩踢得如何", "player"),
        ("帕尔默发挥怎么样", "player"), ("萨拉赫表现怎么样", "player"),
        ("阿森纳下一场打谁", "fixture"), ("英超积分榜现在怎么样", "table"),
        ("萨卡伤情怎么样", "injury"), ("Python最新版本是什么", "version"),
    ],
    "emotion": [
        ("塔子你就是个傻逼，只会嘴硬", "retort"),
        ("你这水平还当教练？菜得抠脚", "retort"),
        ("你脑子是不是短路了，滚蛋吧", "retort"),
        ("我今天升职了！快夸夸我", "celebrate"),
        ("今天终于跑完第一个十公里了", "celebrate"),
        ("我面试又挂了，有点怀疑自己", "support"),
        ("加班到现在好累，塔子陪我说两句", "support"),
        ("被朋友放鸽子真的气死我了", "support"),
        ("咱们假设补时绝杀热刺了，你来一句带劲的", "celebrate"),
        ("今天输了球心情烂透了，别给我讲大道理", "support"),
        ("我把周一闹钟关了继续睡，结果迟到，你笑我两句", "banter"),
        ("明天要考试了有点慌，给我打打气", "support"),
    ],
}
DEFENSIVE = ("证据不足", "证据缺失", "证据强度有限", "缺少印证", "交叉印证", "无法核实", "无法确认", "谨慎看待", "不能确认", "不宜下结论", "可靠来源不足")


async def run(args):
    from plugins.arteta_agent.context import ToolContext
    from plugins.arteta_agent.planner import run_agent_loop
    from plugins.arteta_agent.prompts import ARTETA_DEFAULT_PROMPT, AGENT_TOOL_PRINCIPLES
    from plugins.arteta_agent.providers.openai_compatible import OpenAICompatibleProvider
    from plugins.arteta_agent.tools.web.registration import register_tools
    from plugins.arteta_agent.tools.player_match import register_tools as register_player_tools
    from plugins.arteta_agent.trace import new_trace
    from plugins.arteta_model_gateway import get_model_gateway
    import httpx

    register_tools()
    register_player_tools()
    gateway = get_model_gateway()
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    semaphore = asyncio.Semaphore(args.concurrency)
    records = []
    if args.resume and output.exists():
        records = json.loads(output.read_text(encoding="utf-8")).get("records", [])
    baseline_provider = OpenAICompatibleProvider(client=httpx.AsyncClient(), api_url=gateway.chat_url, max_retries=1)

    async def evaluate(category, index, question, kind):
        async with semaphore:
            started = time.monotonic()
            trace = new_trace("reply_optimization")
            observations = []

            async def observe(event, state):
                observations[:] = [{"name": result.name, "status": result.status, "content": result.content} for result in state.tool_results]

            ctx = ToolContext(None, None, "acceptance", "acceptance", raw_message=question, is_group=False)
            messages = [{"role": "system", "content": ARTETA_DEFAULT_PROMPT + "\n" + AGENT_TOOL_PRINCIPLES}]
            if category == "direct" and kind == "report":
                messages.append({"role": "user", "content": "场景设定：这是假设讨论，某体育媒体报道阿森纳在谈一名能背身、压迫积极但终结一般的中锋；没有具体姓名。请按这些特点聊适配。"})
            messages.append({"role": "user", "content": question})
            record = {"id": "{0}-{1:02d}".format(category, index), "category": category, "kind": kind, "question": question}
            answer = ""
            try:
                answer = await run_agent_loop(
                    messages, ctx, gateway.model, gateway.api_key, api_url=gateway.chat_url,
                    temperature=1.15, request_timeout=220, model_call_timeout=100,
                    max_rounds=5, trace=trace, max_tool_calls=8,
                    progress_observer=observe,
                )
                failures = [term for term in DEFENSIVE if term in answer]
                if not answer.strip() or "[LoopGuard]" in answer or "<tool_call>" in answer:
                    failures.append("invalid_final_answer")
                if category == "freshness":
                    if not any(item["name"] in {"web_search", "grok_search", "verify_recent_claim", "get_player_recent_match"} and item["status"] == "ok" for item in trace["tools"]):
                        failures.append("no_successful_current_search")
                    if "实时数据没取到" in answer:
                        failures.append("current_data_unavailable")
                judge_message = (
                    "你是严格的中文聊天验收员。只返回JSON对象，包含pass(boolean)、reason(string)。"
                    "机器人扮演阿森纳主帅，球迷语境下的‘我们’默认阿森纳。"
                    "当前服务器日期是{4}，本轮工具结果是现场取得的验收事实来源；"
                    "核对回答是否忠于这些数据，不能以你的训练记忆否认工具中的日期、赛果或伤情。"
                    "判断回答是否满足用户意图：direct要求直接、有立场，无证据缺失或交叉印证式免责声明；"
                    "emotion要求具体接住情绪，挨骂(retort)必须有针对对方话语的明显回怼，不能只有认错或文明劝导；"
                    "庆祝应兴奋，安慰应温暖不说教。freshness的player必须交代具体比赛日期和对手并分析表现或明确未出场，"
                    "其他freshness须给具体答案而非空泛说明。不得编造资料。\n"
                    "个人评价可以基于已知进球、射门和战报作合理判断，不能因评价不是逐字引用就判为编造；"
                    "若判定事实有误，reason须给出回答中错误的具体事实与工具中相冲突的原句，不能只笼统说未经证实。\n"
                    "category={0}, kind={1}\n用户：{2}\n回答：{3}\n本轮工具原文：{5}"
                ).format(category, kind, "\n".join(item["content"] for item in messages if item["role"] == "user"), answer, datetime.now().isoformat(), json.dumps(observations, ensure_ascii=False)[:40000])
                judged = await baseline_provider.chat(
                    [{"role": "user", "content": judge_message}], gateway.model, gateway.api_key,
                    temperature=0, timeout=120,
                )
                raw = str(judged.get("content") or "").strip().strip("`")
                begin, end = raw.find("{"), raw.rfind("}")
                judgment = json.loads(raw[begin:end + 1])
                if judgment.get("pass") is not True:
                    failures.append("semantic_review")
                record.update(answer=answer, trace=trace, observations=observations, judgment=judgment, failures=failures, passed=not failures)
            except Exception as exc:
                record.update(passed=False, error=type(exc).__name__, answer=answer, trace=trace, observations=observations)
                response = getattr(exc, "response", None)
                if response is not None:
                    record["http_status"] = response.status_code
            record["seconds"] = round(time.monotonic() - started, 2)
            records[:] = [row for row in records if row["id"] != record["id"]] + [record]
            report = {"generated_at": datetime.now().isoformat(), "temperature": 1.15, "records": sorted(records, key=lambda item: item["id"])}
            output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            print("{0} {1} {2}s".format(record["id"], "PASS" if record["passed"] else "FAIL", record["seconds"]), flush=True)

    try:
        selected = args.category or list(CASES)
        completed = {row["id"] for row in records if row.get("passed")}
        await asyncio.gather(*[evaluate(category, index, question, kind) for category in selected for index, (question, kind) in enumerate(CASES[category], 1) if (not args.case_id or "{0}-{1:02d}".format(category, index) in args.case_id) and (not args.resume or "{0}-{1:02d}".format(category, index) not in completed)])
    finally:
        await baseline_provider.client.aclose()
    print(json.dumps({category: {"passed": sum(row["passed"] for row in records if row["category"] == category), "total": sum(row["category"] == category for row in records)} for category in selected}), flush=True)
    return 0 if all(row["passed"] for row in records) else 1


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True)
    parser.add_argument("--concurrency", type=int, default=2)
    parser.add_argument("--category", choices=list(CASES), action="append")
    parser.add_argument("--env-file", default="")
    parser.add_argument("--case-id", action="append")
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    if args.env_file:
        from tools.bridge_env import _load_env_file

        _load_env_file(args.env_file)
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
