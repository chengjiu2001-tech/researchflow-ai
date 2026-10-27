from dataclasses import dataclass

from researchflow.llm.gateway import JsonGateway, LLMResult
from researchflow.models import Watch
from researchflow.services.compiler import PlanDraft

PLAN_SYSTEM = (
    "你是 ResearchFlow 的计划编译器。"
    "你的任务是把用户的研究问题转换为可执行的文献检索计划。\n"
    "只使用 OpenAlex 和 arXiv；查询必须是纯检索表达式，不得包含 URL、SQL 或工具调用。\n"
    "arXiv 查询必须包含 all:、ti: 或 abs: 等字段前缀；"
    "OpenAlex 查询使用 OpenAlex 搜索语法，不要写 arXiv 字段前缀。\n"
    "每个允许来源必须且只能有一条 source_queries 查询；不要为同一来源输出多条查询，"
    "也不要遗漏任何来源。\n"
    "字段必须能从摘要优先抽取；如果字段需要全文，source_scope 写 FULL_TEXT。\n"
    "输出必须是 JSON，严格符合用户提供的 Schema。不要编造论文、数量或来源。\n"
)

PLAN_PROMPT_VERSION = "plan.v2"


@dataclass(frozen=True)
class DraftedPlan:
    draft: PlanDraft
    llm_result: LLMResult


class PlanAgent:
    def __init__(
        self,
        gateway: JsonGateway,
        *,
        model: str = "deepseek-v4-pro",
        prompt_version: str = PLAN_PROMPT_VERSION,
    ) -> None:
        self.gateway = gateway
        self.model = model
        self.prompt_version = prompt_version

    async def draft(self, watch: Watch, feedback: str | None = None) -> DraftedPlan:
        user = (
            f"研究主题：{watch.name}\n"
            f"研究问题：{watch.question}\n"
            f"描述：{watch.description}\n"
            f"允许来源：{', '.join(watch.sources)}\n"
            f"研究时间范围：{watch.time_range.get('from')} 至 {watch.time_range.get('to')}；"
            "计划中的 time_range 应与用户范围一致，除非问题本身要求调整。\n"
            "请生成概念、逐源查询、纳入/排除规则、字段 Schema 和产出估计。"
        )
        if feedback:
            user += f"\n用户反馈/修订要求：{feedback}"
        result = await self.gateway.complete_json(
            model=self.model,
            system=PLAN_SYSTEM,
            user=user,
            response_model=PlanDraft,
            thinking=True,
            temperature=0.2,
            max_tokens=3000,
        )
        if not isinstance(result.content, PlanDraft):
            raise TypeError("plan gateway returned an unexpected content type")
        return DraftedPlan(draft=result.content, llm_result=result)
