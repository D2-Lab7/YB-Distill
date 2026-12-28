"""Pluggable DistillLens registry (11 deep-processed bilingual starter topics + custom rules + 6 single perspectives)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from corpus_factory.distill.core_sop import SNAPSHOT_HEADING

OUTPUT_LANGUAGE_INSTRUCTIONS: dict[str, str] = {
    "zh-CN": (
        "【输出语言指令】请统一使用简体中文输出。若原素材为英文/日文等外语，"
        "请准确提纯为自然中文表达，并在核心专业术语首次出现时用括号保留英文原词（例如：信息层级（Visual Hierarchy））。"
    ),
    "en": "【Output Language】Write the entire output in clear, concise, neutral English.",
    "source": "【Output Language】Match the dominant language of the source material naturally.",
}

PRIMARY_SINGLE_PERSPECTIVE_IDS: tuple[str, ...] = (
    "domain_lens",
    "ui_ux_structure",
    "step_by_step_handout",
    "free_note",
)

SINGLE_PERSPECTIVES: dict[str, dict[str, str]] = {
    "domain_lens": {
        "id": "domain_lens",
        "label": "按当前专题规则",
        "label_en": "Follow current topic rules",
        "instruction": "严格套用当前专题绑定的提炼规则或自定义规则文件进行结构化拆解。",
        "instruction_en": "Strictly follow the active topic distillation rules or custom rule markdown.",
    },
    "ui_ux_structure": {
        "id": "ui_ux_structure",
        "label": "软件界面与交互拆解",
        "label_en": "UI & Interaction Teardown",
        "instruction": (
            "强制严格按以下 4 个二级标题顺序输出：\n"
            "## 1. 布局与信息层级\n"
            "## 2. 核心组件与状态语义\n"
            "## 3. 操作路径与交互步数\n"
            "## 4. 可借鉴亮点与反人类槽点\n"
            "每节须结合关键帧时间点或组图编号给出具体视觉证据。"
        ),
        "instruction_en": (
            "Output strictly under these 4 level-2 headings in order:\n"
            "## 1. Layout & Information Hierarchy\n"
            "## 2. Core Components & State Semantics\n"
            "## 3. User Flow & Click Count\n"
            "## 4. Transferable Patterns & Friction Points\n"
            "Cite concrete timestamps or frame indices for every section."
        ),
    },
    "viral_hook_storyboard": {
        "id": "viral_hook_storyboard",
        "label": "爆款开头与节奏拆解",
        "label_en": "Hook & Pacing Storyboard",
        "instruction": "按「开篇 3 秒钩子 -> 冲突/痛点铺陈 -> 节奏切镜与视觉抓手 -> 结尾转化引导」逐段拆解。",
        "instruction_en": "Break down into: Opening 3s hook -> Conflict/pain framing -> Cut pacing & visual anchors -> Closing CTA.",
    },
    "step_by_step_handout": {
        "id": "step_by_step_handout",
        "label": "分步实操讲义",
        "label_en": "Step-by-Step Playbook",
        "instruction": "整理为可直接照做的操作讲义：「前置条件 -> 分步操作（含参数/按钮路径） -> 常见报错排查 -> 验收标准」。",
        "instruction_en": "Format as an executable playbook: Prerequisites -> Numbered steps (flags/UI paths) -> Troubleshooting -> Acceptance criteria.",
    },
    "product_pros_cons": {
        "id": "product_pros_cons",
        "label": "优缺点与选购排雷",
        "label_en": "Pros, Cons & Buying Guide",
        "instruction": "输出「核心规格对比 -> 实测优点 -> 明显短板与劝退人群 -> 选购结论与替代思路」。",
        "instruction_en": "Output: Key spec comparison -> Measured strengths -> Clear drawbacks & who should skip -> Verdict & alternatives.",
    },
    "free_note": {
        "id": "free_note",
        "label": "自定义拆解要求",
        "label_en": "Custom Instructions",
        "instruction": "以用户的自定义分析备注为最高优先级展开客观拆解，保持事实溯源。",
        "instruction_en": "Prioritize the user's custom instructions while preserving factual attribution and timestamps.",
    },
}

UI_UX_REQUIRED_SECTIONS: tuple[str, ...] = (
    "布局与信息层级",
    "核心组件与状态语义",
    "操作路径与交互步数",
    "可借鉴亮点与反人类槽点",
)


def _compose_rule_md_zh(
    title: str,
    summary: str,
    sections: tuple[str, ...],
    quant_rule: str,
    fact_rule: str,
    action_rule: str,
    pitfall_rule: str,
) -> str:
    sec_lines = "\n".join(f"{i}. {s}" for i, s in enumerate(sections, start=1))
    return (
        f"# {title}\n\n"
        f"> 适用范围：{summary}\n\n"
        f"## 三项硬约束（人类 3 分钟速读 + AI Agent 决策约束）\n"
        f"1. **强制保留量化与具体锚点**：{quant_rule}严禁提炼成“合理配置”“注意控制风险”“适当调整”等无信息量废话。\n"
        f"2. **客观事实与主观观点硬分离**：{fact_rule}每条结论必须显式标注适用前提与失效边界。\n"
        f"3. **可执行 `场景 -> 动作 -> 踩坑红线` 结构**：{action_rule}\n\n"
        f"## 防脑补与时效锚定铁律\n"
        f"- **防迎合式编造**：原视频未明确提及的数字、参数、版本号、配比或阈值，必须如实标注「原片未提供」，严禁模型自行脑补填充。\n"
        f"- **时效年份锚定**：涉及平台规则、软件版本、市场或财报数据等强时效结论时，须在条目旁标注原片发布年月（如 `[2025-11]`），防止过时信息误导后续决策或 Agent。\n\n"
        f"## 推荐输出结构\n"
        f"{sec_lines}\n\n"
        f"## 踩坑与边界红线\n"
        f"{pitfall_rule}\n\n"
        f"## 溯源要求\n"
        f"- 关键结论尽量保留原作品 `item_id` 或 `[MM:SS]` 时间点溯源。\n"
        f"- 长期有效方法论正文与文末 `{SNAPSHOT_HEADING}` 硬分离；观点冲突须并列呈现，严禁缝合假共识。"
    )


def _compose_rule_md_en(
    title: str,
    summary: str,
    sections: tuple[str, ...],
    quant_rule: str,
    fact_rule: str,
    action_rule: str,
    pitfall_rule: str,
) -> str:
    sec_lines = "\n".join(f"{i}. {s}" for i, s in enumerate(sections, start=1))
    return (
        f"# {title}\n\n"
        f"> Scope: {summary}\n\n"
        f"## Three Hard Constraints (3-Min Human Scan + AI Agent Decision Pack)\n"
        f"1. **Preserve Quantitative & Concrete Anchors**: {quant_rule} Never water takeaways down into vague filler such as 'configure appropriately', 'manage risk carefully', or 'adjust as needed'.\n"
        f"2. **Strict Fact vs. Opinion Separation**: {fact_rule} Explicitly record preconditions and failure boundaries for every rule.\n"
        f"3. **Executable `Scenario -> Action -> Pitfall Redline` Structure**: {action_rule}\n\n"
        f"## Anti-Hallucination & Temporal Anchoring\n"
        f"- **Anti-Hallucination**: For any number, parameter, version, ratio, or threshold not explicitly stated in the source video, write \"Not provided in source\" verbatim—never invent or extrapolate.\n"
        f"- **Temporal Anchoring**: For time-sensitive claims (platform rules, software versions, market/financial metrics), append the source publication year-month (e.g. `[2025-11]`) next to each item so outdated facts never mislead later decisions or Agents.\n\n"
        f"## Recommended Output Structure\n"
        f"{sec_lines}\n\n"
        f"## Pitfalls & Boundary Redlines\n"
        f"{pitfall_rule}\n\n"
        f"## Traceability\n"
        f"- Attach source `item_id` or `[MM:SS]` timestamp anchors to key claims.\n"
        f"- Separate evergreen rules from `{SNAPSHOT_HEADING}` at the bottom. Present conflicting views side-by-side; never fabricate fake consensus."
    )


@dataclass(frozen=True)
class DistillLens:
    """Topic distillation rule set decoupled from the fixed SOP kernel."""

    lens_id: str
    name: str
    summary: str
    sections: tuple[str, ...]
    focus_rules: str
    pitfall_rules: str
    custom_markdown: str = ""
    name_en: str = ""
    summary_en: str = ""
    sections_en: tuple[str, ...] = ()
    focus_rules_en: str = ""
    pitfall_rules_en: str = ""
    default_markdown_zh: str = ""
    default_markdown_en: str = ""

    def render_rule_markdown(self, ui_lang: str = "zh-CN") -> str:
        if self.custom_markdown.strip():
            return self.custom_markdown.strip()
        if ui_lang == "en" and self.default_markdown_en.strip():
            return self.default_markdown_en.strip()
        if self.default_markdown_zh.strip():
            return self.default_markdown_zh.strip()
        secs = "\n".join(f"{i}. {s}" for i, s in enumerate(self.sections, start=1))
        return f"# {self.name}\n\n## 提炼重点\n{self.focus_rules}\n\n## 输出结构\n{secs}\n\n## 避坑提醒\n{self.pitfall_rules}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "lens_id": self.lens_id,
            "name": self.name,
            "name_en": self.name_en or self.name,
            "summary": self.summary,
            "summary_en": self.summary_en or self.summary,
            "sections": list(self.sections),
            "sections_en": list(self.sections_en or self.sections),
            "focus_rules": self.focus_rules,
            "focus_rules_en": self.focus_rules_en or self.focus_rules,
            "pitfall_rules": self.pitfall_rules,
            "pitfall_rules_en": self.pitfall_rules_en or self.pitfall_rules,
            "default_markdown_zh": self.default_markdown_zh,
            "default_markdown_en": self.default_markdown_en or self.default_markdown_zh,
        }

    def build_creator_prompt(self, creator_meta: dict[str, Any], output_language: str = "zh-CN") -> str:
        lang_inst = OUTPUT_LANGUAGE_INSTRUCTIONS.get(output_language, OUTPUT_LANGUAGE_INSTRUCTIONS["zh-CN"])
        use_en = output_language == "en"
        body_schema = self.custom_markdown.strip() or self.render_rule_markdown("en" if use_en else "zh-CN")
        if use_en:
            return (
                f"You are an objective, rigorous knowledge distillation assistant. Topic: {self.name_en or self.name} ({self.lens_id}).\n"
                f"Creator: {creator_meta.get('creator', 'unknown')} | Archetype: {creator_meta.get('creator_archetype', 'A')}\n"
                f"[Focus] {self.focus_rules_en or self.focus_rules}\n"
                f"[Pitfalls & Boundaries] {self.pitfall_rules_en or self.pitfall_rules}\n"
                f"[Rule Blueprint]\n{body_schema}\n"
                f"[Hard Constraints] (1) Preserve concrete numbers, flags, versions, thresholds, and SKUs—ban empty filler; "
                f"(2) Hard-separate verified facts from creator opinions, with preconditions and failure boundaries; "
                f"(3) Express actionable rules as `Scenario -> Action -> Pitfall Redline` with item_id/timestamp anchors; "
                f"(4) Anti-Hallucination: write \"Not provided in source\" for any unstated number/version/threshold; "
                f"(5) Temporal Anchoring: tag time-sensitive claims with source year-month like `[2025-11]`; "
                f"keep evergreen methodology separate from `{SNAPSHOT_HEADING}`.\n"
                f"{lang_inst}"
            )
        return (
            f"你是严谨客观的知识提炼助手。当前专题：{self.name}（{self.lens_id}）。\n"
            f"博主：{creator_meta.get('creator', '未知')}｜类型：{creator_meta.get('creator_archetype', 'A')}\n"
            f"【提炼重点】{self.focus_rules}\n"
            f"【避坑与边界】{self.pitfall_rules}\n"
            f"【提炼规则全文】\n{body_schema}\n"
            f"【三项硬约束】\n"
            f"1. 强制保留量化与具体锚点（参数、版本号、阈值、克数/秒数、价格区间与型号），严禁写成“合理配置”“注意控制风险”等无信息量废话；\n"
            f"2. 客观事实与主观观点硬分离：明确区分实测数据/客观事实与博主个人推论，写明适用前提与失效边界；\n"
            f"3. 提炼可执行的 `场景 -> 动作 -> 踩坑红线` 结构，每条关键结论保留原作品 item_id 或时间点溯源，长期方法论正文与文末 `{SNAPSHOT_HEADING}` 硬分离；\n"
            f"4. 防迎合式编造：原视频未明确提及的数字、参数、版本号、配比或阈值，必须如实标注「原片未提供」，严禁自行脑补填充；\n"
            f"5. 时效年份锚定：涉及平台规则、软件版本、市场或财报数据等强时效结论时，须在条目旁标注原片发布年月（如 `[2025-11]`）。\n"
            f"{lang_inst}"
        )

    def build_fusion_prompt(self, delta_summary: str, output_language: str = "zh-CN") -> str:
        lang_inst = OUTPUT_LANGUAGE_INSTRUCTIONS.get(output_language, OUTPUT_LANGUAGE_INSTRUCTIONS["zh-CN"])
        use_en = output_language == "en"
        rule_md = self.render_rule_markdown("en" if use_en else "zh-CN")
        if use_en:
            return (
                f"Run cross-creator synthesis for topic: {self.name_en or self.name}.\n"
                f"[Active Topic Rules (Full Text)]\n{rule_md}\n\n"
                f"Separate verified consensus rules from genuine disagreements, citing creator sources, quantitative thresholds, "
                f"preconditions, and failure boundaries. Express actionable rules as `Scenario -> Action -> Pitfall Redline`. "
                f"Write \"Not provided in source\" for any unstated figure/version/threshold, and tag time-sensitive claims with source `[YYYY-MM]`. "
                f"Never fabricate consensus:\n{delta_summary}\n"
                f"Move short-lived events/data into `{SNAPSHOT_HEADING}` at the bottom.\n"
                f"{lang_inst}"
            )
        return (
            f"执行专题跨博主观点汇总（专题：{self.name}）。\n"
            f"【当前专题提炼规则全文】\n{rule_md}\n\n"
            f"请基于以下博主精华或新增日志整理「共识规则」与「观点分歧」，保留具体量化锚点、硬分离客观事实与主观推论，"
            f"标明来源博主、适用前提与失效边界，可执行规则统一写成 `场景 -> 动作 -> 踩坑红线`，"
            f"原片未提供的参数/版本号/阈值须如实标注「原片未提供」，强时效结论标注原片发布年月（如 `[2025-11]`），严禁强行缝合假共识：\n"
            f"{delta_summary}\n"
            f"请将短期事件或临时数据统一放到文末 `{SNAPSHOT_HEADING}`。\n"
            f"{lang_inst}"
        )

    def build_single_prompt(
        self,
        perspective_id: str,
        *,
        user_note: str = "",
        content_type: str = "speech_standard",
        output_language: str = "zh-CN",
    ) -> str:
        persp = SINGLE_PERSPECTIVES.get(perspective_id, SINGLE_PERSPECTIVES["domain_lens"])
        lang_inst = OUTPUT_LANGUAGE_INSTRUCTIONS.get(output_language, OUTPUT_LANGUAGE_INSTRUCTIONS["zh-CN"])
        use_en = output_language == "en"
        lens_hint = (
            f"[Active Topic Rules: {self.name_en or self.name}]\n{self.render_rule_markdown('en')}"
            if use_en
            else f"【当前专题规则：{self.name}】\n{self.render_rule_markdown('zh-CN')}"
        )
        if use_en:
            note_block = f"[User Note] {user_note.strip()}\n" if (user_note or "").strip() else ""
            return (
                f"Single-item deep breakdown (content: {content_type} | focus: {persp.get('label_en', persp['label'])}).\n"
                f"{persp.get('instruction_en', persp['instruction'])}\n"
                f"{lens_hint}\n"
                f"{note_block}"
                f"Keep quantitative anchors intact, separate verified facts from opinions, format actionable rules as `Scenario -> Action -> Pitfall Redline` with timestamps, "
                f"write \"Not provided in source\" for any unstated figure/version/threshold, and tag time-sensitive claims with `[YYYY-MM]`.\n"
                f"{lang_inst}"
            )
        note_block = f"【用户补充备注】{user_note.strip()}\n" if (user_note or "").strip() else ""
        return (
            f"单条深度精拆任务（素材类型：{content_type}｜拆解重点：{persp['label']}）。\n"
            f"{persp['instruction']}\n"
            f"{lens_hint}\n"
            f"{note_block}"
            f"保持客观中性与量化锚点，硬分离客观事实与主观观点，可执行规则按 `场景 -> 动作 -> 踩坑红线` 输出，标注关键画面或时间点证据；"
            f"原片未提及的数字/版本号/阈值如实标注「原片未提供」，强时效结论标注发布年月（如 `[2025-11]`）。\n"
            f"{lang_inst}"
        )

    @classmethod
    def from_custom_markdown(cls, domain_slug: str, md_text: str) -> "DistillLens":
        return cls(
            lens_id=f"custom:{domain_slug}",
            name=f"自定义规则（{domain_slug}）",
            name_en=f"Custom Rules ({domain_slug})",
            summary="用户自定义的专题提炼规则",
            summary_en="User-customized topic distillation rules",
            sections=("核心事实与量化锚点", "关键步骤与条件边界", "场景 -> 动作 -> 踩坑红线", "观点分歧与证伪信号"),
            sections_en=("Verified Facts & Anchors", "Steps & Boundary Conditions", "Scenario -> Action -> Redline", "Disagreements & Signals"),
            focus_rules="遵循自定义专题规则中的提取维度、量化阈值、事实观点分离与可执行结构要求。",
            focus_rules_en="Follow custom rule dimensions, quantitative thresholds, fact/opinion separation, and executable structure.",
            pitfall_rules="保持客观中性与原作品 ID 溯源，拒绝主观臆断与无信息量废话。",
            pitfall_rules_en="Stay objective with item_id traceability; reject guesswork and vague filler.",
            custom_markdown=md_text.strip(),
            default_markdown_zh=md_text.strip(),
            default_markdown_en=md_text.strip(),
        )


def _make_builtin_lens(
    *,
    lens_id: str,
    name: str,
    name_en: str,
    summary: str,
    summary_en: str,
    sections: tuple[str, ...],
    sections_en: tuple[str, ...],
    focus_rules: str,
    focus_rules_en: str,
    pitfall_rules: str,
    pitfall_rules_en: str,
    quant_zh: str,
    quant_en: str,
    fact_zh: str,
    fact_en: str,
    action_zh: str,
    action_en: str,
) -> DistillLens:
    return DistillLens(
        lens_id=lens_id,
        name=name,
        name_en=name_en,
        summary=summary,
        summary_en=summary_en,
        sections=sections,
        sections_en=sections_en,
        focus_rules=focus_rules,
        focus_rules_en=focus_rules_en,
        pitfall_rules=pitfall_rules,
        pitfall_rules_en=pitfall_rules_en,
        default_markdown_zh=_compose_rule_md_zh(
            f"{name} · 默认提炼规则", summary, sections, quant_zh, fact_zh, action_zh, pitfall_rules
        ),
        default_markdown_en=_compose_rule_md_en(
            f"{name_en} · Default Distillation Rules", summary_en, sections_en, quant_en, fact_en, action_en, pitfall_rules_en
        ),
    )


BUILTIN_LENSES: dict[str, DistillLens] = {
    "general_inbox": _make_builtin_lens(
        lens_id="general_inbox",
        name="通用干货与随手收藏",
        name_en="General Knowledge & Inbox",
        summary="默认兜底分类，适用于跨领域干货、生活百科、临时灵感与暂未归类的实用视频。",
        summary_en="Default catch-all inbox for cross-domain tips, everyday knowledge, quick saves, and uncategorized videos.",
        sections=("客观事实与量化锚点", "博主观点与适用前提", "场景 -> 动作 -> 踩坑红线", "待核实线索与延伸归类"),
        sections_en=("Verified Facts & Anchors", "Creator Opinions & Preconditions", "Scenario -> Action -> Pitfall Redline", "Open Checks & Suggested Filing"),
        focus_rules="强制保留具体数字、时间、金额、工具名与关键条件；硬分离视频演示事实与博主主观推论；输出可执行的 `场景 -> 动作 -> 踩坑红线` 清单。",
        focus_rules_en="Keep exact numbers, dates, costs, tool names, and conditions; hard-separate shown facts from creator opinions; output executable `Scenario -> Action -> Pitfall Redline` entries.",
        pitfall_rules="剔除情绪渲染与标题党结论；明确标注未给出证据支撑的断言、适用前提与失效边界，并建议可归入的细分专题。",
        pitfall_rules_en="Strip clickbait hype; flag unsupported claims, preconditions, and failure boundaries, and suggest a target specialized topic if applicable.",
        quant_zh="必须保留视频出现的具体数字、时间节点、价格/成本区间、工具/型号名称与触发条件，",
        quant_en="Keep every concrete figure, date, price range, tool/model name, and trigger condition mentioned.",
        fact_zh="分别列出「视频展示的客观事实/实测结果」与「博主个人观点/经验推断」，",
        fact_en="List 'Demonstrated Facts / Measured Results' separately from 'Creator Opinions / Hypotheses'.",
        action_zh="将可落地建议逐条整理为 `场景 -> 具体动作 -> 踩坑红线`（含适用前提与失效条件），便于个人速读或直接作为 Agent 约束条目。",
        action_en="Format actionable advice as `Scenario -> Concrete Action -> Pitfall Redline` with explicit preconditions.",
    ),
    "coding_ai": _make_builtin_lens(
        lens_id="coding_ai",
        name="编程开发与 AI 工程",
        name_en="Coding & AI Engineering",
        summary="适用于软件架构、代码实战、CLI 工作流、提示词工程、模型微调与 Agent 系统。",
        summary_en="For software architecture, hands-on coding, CLI workflows, prompt engineering, fine-tuning, and AI Agent systems.",
        sections=("技术锚点与环境版本", "事实实测 vs 架构观点", "场景 -> 动作 -> 踩坑红线", "报错排查与失效边界"),
        sections_en=("Tech Anchors & Environment Versions", "Benchmarks vs. Architecture Opinions", "Scenario -> Action -> Pitfall Redline", "Debugging & Failure Boundaries"),
        focus_rules="保留命令参数、CLI flag、依赖版本号、上下文 Token 预算、吞吐/延迟指标与核心代码逻辑；硬分离基准测试事实与作者技术偏好；输出 `场景 -> 动作 -> 踩坑红线`。",
        focus_rules_en="Preserve CLI flags, package versions, token budgets, latency/throughput numbers, and code logic; separate benchmark facts from author preferences; output `Scenario -> Action -> Pitfall Redline`.",
        pitfall_rules="明确依赖版本冲突、操作系统差异、并发锁/越权/内存泄漏等高风险误操作及回滚条件。",
        pitfall_rules_en="Flag version conflicts, OS differences, race conditions, privilege risks, memory leaks, and rollback triggers.",
        quant_zh="强制保留完整命令参数、版本号（如 Python 3.12 / CUDA 12.x）、端口、超参数、Token/显存占用与耗时基准，",
        quant_en="Preserve exact CLI flags, versions (e.g. Python 3.12 / CUDA 12.x), ports, hyperparameters, VRAM/token budgets, and benchmark timings.",
        fact_zh="区分「可复现报错/基准实测数据/官方 API 规格」与「博主对框架优劣的主观评价」，",
        fact_en="Separate 'Reproducible Errors / Benchmarks / Official API Specs' from 'Author Framework Opinions'.",
        action_zh="工程决策按 `场景（栈/规模） -> 动作（命令/配置/代码模式） -> 踩坑红线（禁止做法与失效边界）` 输出，供 Coding Agent 直接引用。",
        action_en="Express decisions as `Scenario (stack/scale) -> Action (command/config/pattern) -> Pitfall Redline (banned move & failure boundary)` for direct Coding Agent use.",
    ),
    "research_business": _make_builtin_lens(
        lens_id="research_business",
        name="金融投研与商业分析",
        name_en="Finance, Research & Business",
        summary="适用于宏观解读、产业研究、商业模式拆解、估值逻辑与财报分析。",
        summary_en="For macro analysis, industry research, business model teardowns, valuation frameworks, and earnings reviews.",
        sections=("指标口径与阈值锚点", "客观财务数据 vs 主观推论", "场景 -> 动作 -> 踩坑红线", "多流派分歧与证伪信号"),
        sections_en=("Metric Definitions & Thresholds", "Hard Financials vs. Analyst Theses", "Scenario -> Action -> Pitfall Redline", "Disagreements & Falsification Signals"),
        focus_rules="保留财务或宏观观测指标公式、统计口径、历史分位与触发阈值；硬分离披露财报数据与博主预测推论；按 `场景 -> 动作 -> 踩坑红线` 提炼分析核查框架。",
        focus_rules_en="Keep exact metric formulas, reporting definitions, historical percentiles, and trigger thresholds; separate filed financial data from forecasts; output analytical checks as `Scenario -> Action -> Pitfall Redline`.",
        pitfall_rules="保持客观中性，严禁给出具体买卖指令；注明数据截止期、样本周期偏差及逻辑证伪条件。",
        pitfall_rules_en="Stay strictly neutral with zero buy/sell calls; note data cutoff dates, sampling bias, and thesis-falsification triggers.",
        quant_zh="强制保留指标计算口径（如毛利率/自由现金流/库存周转天数）、绝对值/同比/环比、估值分位与具体触发阈值区间，",
        quant_en="Preserve exact metric definitions (e.g. FCF, gross margin, inventory days), YoY/QoQ figures, valuation percentiles, and trigger bands.",
        fact_zh="硬分离「已披露财报/官方统计数据/公告事实」与「博主盈利预测/因果推测/宏观观点」，",
        fact_en="Separate 'Reported Financials / Official Data / Filings' from 'Projections / Causal Hypotheses / Macro Opinions'.",
        action_zh="将研究框架整理为 `场景（周期/行业阶段） -> 动作（核查指标与交叉验证步骤） -> 踩坑红线（误判陷阱与证伪信号）`。",
        action_en="Write research rules as `Scenario (cycle/sector phase) -> Action (metrics & cross-checks) -> Pitfall Redline (misread trap & falsification signal)`.",
    ),
    "content_marketing": _make_builtin_lens(
        lens_id="content_marketing",
        name="电商运营与营销增长",
        name_en="E-Commerce & Growth Marketing",
        summary="适用于选品测品、流量打法、投放结构、直播转化与内容增长实战。",
        summary_en="For product selection, traffic funnels, paid acquisition, conversion scripts, and growth operations.",
        sections=("漏斗数据与投放锚点", "实测数据 vs 运营经验谈", "场景 -> 动作 -> 踩坑红线", "平台规则与幸存者偏差排雷"),
        sections_en=("Funnel Metrics & Ad Anchors", "Measured Data vs. Operator Lore", "Scenario -> Action -> Pitfall Redline", "Platform Rules & Survivorship Checks"),
        focus_rules="保留客单价、CTR/CVR/ROI/毛利门槛、测试预算与前 3 秒钩子结构；硬分离后台截图数据与博主主观方法论；按 `场景 -> 动作 -> 踩坑红线` 拆解。",
        focus_rules_en="Keep AOV, CTR/CVR/ROI/margin thresholds, test budgets, and 3-second hook formulas; separate dashboard proof from operator opinions; use `Scenario -> Action -> Pitfall Redline`.",
        pitfall_rules="剔除无成本口径支撑的 GMV 炫耀、违规导流动作与忽略类目差异的幸存者偏差。",
        pitfall_rules_en="Reject GMV boasts without margin/spend context, policy-violating tactics, and category-blind survivorship bias.",
        quant_zh="强制保留客单价区间、毛利率底线、CTR/CVR/ROI 达标阈值、起量测试预算、出价系数与停留时长锚点，",
        quant_en="Keep AOV bands, margin floors, CTR/CVR/ROI cutoffs, test budgets, bid ratios, and retention benchmarks.",
        fact_zh="区分「后台录屏/真实投产报表事实」与「博主个人归因/通用话术推论」，注明类目、季节与平台前提，",
        fact_en="Separate 'Dashboard Screenshots / Verified Ad Metrics' from 'Personal Attribution / General Claims', noting category and seasonality.",
        action_zh="将打法写成 `场景（类目/阶段/预算） -> 动作（选品/素材/投放/承接话术） -> 踩坑红线（违规/亏钱止损阈值）`。",
        action_en="Format plays as `Scenario (category/stage/budget) -> Action (product/creative/bid/CTA) -> Pitfall Redline (policy/stop-loss threshold)`.",
    ),
    "software_ui": _make_builtin_lens(
        lens_id="software_ui",
        name="软件产品与界面拆解",
        name_en="Software UI & Product Teardown",
        summary="适用于 SaaS 工具、桌面软件、移动端 App 交互流程与界面设计复盘。",
        summary_en="For SaaS apps, desktop tools, mobile interaction flows, and UI design teardowns.",
        sections=("布局尺寸与视觉锚点", "客观界面事实 vs 审美评价", "场景 -> 动作 -> 踩坑红线", "操作步数与反模式清单"),
        sections_en=("Layout Specs & Visual Anchors", "Observed UI Facts vs. Taste Opinions", "Scenario -> Action -> Pitfall Redline", "Click Counts & Anti-Patterns"),
        focus_rules="结合关键帧时间点记录栅格宽度、间距比例、点击步数、组件状态与键盘/焦点逻辑；硬分离可用性缺陷与主观审美偏好；输出 `场景 -> 动作 -> 踩坑红线`。",
        focus_rules_en="Cite frame timestamps for grid widths, spacing, click counts, component states, and keyboard focus; separate usability facts from taste; output `Scenario -> Action -> Pitfall Redline`.",
        pitfall_rules="明确指出导致误点、迷路、状态丢失或跨分辨率溢出的反人类交互，以及重构成本边界。",
        pitfall_rules_en="Call out misclicks, dead ends, lost state, overflow across viewports, and redesign trade-offs.",
        quant_zh="强制保留关键帧时间点 `[MM:SS]`、任务完成总点击步数、视口断点、信息密度与控件高度/层级锚点，",
        quant_en="Keep frame timestamps `[MM:SS]`, total click counts, viewport breakpoints, and control height/spacing anchors.",
        fact_zh="硬分离「画面实证的界面结构与交互路径事实」与「博主个人审美评价/推测的商业意图」，",
        fact_en="Separate 'Observed Screen Layout & Flow Facts' from 'Personal Aesthetic Taste / Guessed Product Intent'.",
        action_zh="将设计规则写成 `场景（页面类型/用户状态） -> 动作（组件布局/反馈机制） -> 踩坑红线（反模式与无障碍/溢出风险）`。",
        action_en="Write UX rules as `Scenario (view/user state) -> Action (component layout/feedback) -> Pitfall Redline (anti-pattern & overflow risk)`.",
    ),
    "product_review": _make_builtin_lens(
        lens_id="product_review",
        name="数码硬件与选购避坑",
        name_en="Tech Hardware & Buying Guide",
        summary="适用于电脑、手机、外设、显示器、家电及效率硬件的横评与选购。",
        summary_en="For laptops, phones, peripherals, monitors, appliances, and comparative hardware reviews.",
        sections=("型号价格与实测参数", "实验室实测 vs 主观手感", "场景 -> 动作 -> 踩坑红线", "暗坑成本与替代型号"),
        sections_en=("Models, Prices & Measured Specs", "Test Results vs. Subjective Feel", "Scenario -> Action -> Pitfall Redline", "Hidden Costs & Alternatives"),
        focus_rules="保留精确 SKU 型号、价格带、功耗/温度/噪音/色准/续航等实测值与测试环境；硬分离跑分/仪器事实与博主主观手感；输出 `场景 -> 动作 -> 踩坑红线`。",
        focus_rules_en="Keep exact SKU numbers, price bands, watts/temps/dBA/Delta-E/battery test numbers; separate metered facts from subjective feel; output `Scenario -> Action -> Pitfall Redline`.",
        pitfall_rules="识别无对照基准的吹捧、宣传峰值与持续负载缩水差距、售后/耗材/维修隐性成本及疑似商单。",
        pitfall_rules_en="Spot unbenchmarked praise, peak vs sustained throttling gaps, hidden consumable/warranty costs, and sponsorship bias.",
        quant_zh="强制保留完整型号/版本、价位区间、实测数值与测试条件（亮度/室温/负载/接口标准），",
        quant_en="Keep exact SKU/revision, price band, metered results, and test conditions (brightness/ambient temp/load/port spec).",
        fact_zh="硬分离「仪器/跑分/拆解可见的硬件事实」与「博主个人偏好/长期体验推测」，标注是否含商单或送测前提，",
        fact_en="Separate 'Metered / Teardown Hardware Facts' from 'Subjective Preference / Early Impressions', noting sponsor/loaner context.",
        action_zh="将选购决策写成 `场景（预算/用途/桌面条件） -> 动作（优先型号与必核参数） -> 踩坑红线（阉割点/隐性成本/劝退条件）`。",
        action_en="Write buying rules as `Scenario (budget/use case) -> Action (shortlisted SKU & key spec check) -> Pitfall Redline (cut corner/hidden cost/skip condition)`.",
    ),
    "tutorial_skills": _make_builtin_lens(
        lens_id="tutorial_skills",
        name="职场技能与效率工具",
        name_en="Workplace Skills & Productivity",
        summary="适用于办公软件、Excel/PPT、自动化脚本、项目管理与工作流优化。",
        summary_en="For office suites, spreadsheets, lightweight automation scripts, project ops, and personal workflow tuning.",
        sections=("软件版本与快捷键锚点", "实操效果事实 vs 效率主张", "场景 -> 动作 -> 踩坑红线", "例外场景与数据备份前提"),
        sections_en=("App Versions & Shortcut Anchors", "Demonstrated Output vs. Efficiency Claims", "Scenario -> Action -> Pitfall Redline", "Exceptions & Backup Preconditions"),
        focus_rules="保留软件版本、菜单路径、公式原文、快捷键、字段限制与实测省时数据；硬分离演示结果与口头效率夸大；输出 `场景 -> 动作 -> 踩坑红线`。",
        focus_rules_en="Keep app version, menu path, exact formula, keyboard shortcut, field limits, and measured time saved; separate demo results from hype; output `Scenario -> Action -> Pitfall Redline`.",
        pitfall_rules="标明 Excel/WPS/Mac/Win 差异、批量覆盖误删风险与不适合自动化的低频例外场景。",
        pitfall_rules_en="Highlight Excel/Sheets/Mac/Win differences, destructive bulk-overwrite risks, and low-frequency cases not worth automating.",
        quant_zh="强制保留软件/插件版本号、完整公式或正则表达式、快捷键组合、数据量上限与菜单点击路径，",
        quant_en="Keep exact app/plugin versions, verbatim formulas or regexes, shortcut keys, row limits, and menu paths.",
        fact_zh="区分「录屏完整跑通的操作结果」与「博主对省时比例的估算」，写明平台与权限前提，",
        fact_en="Separate 'Recorded End-to-End Working Result' from 'Estimated Time-Savings Claims', noting OS/permission prerequisites.",
        action_zh="将方法写成 `场景（任务频率/文件格式） -> 动作（菜单路径/公式/快捷流程） -> 踩坑红线（覆盖丢数据/版本不兼容）`。",
        action_en="Write guides as `Scenario (frequency/file format) -> Action (menu path/formula/workflow) -> Pitfall Redline (data-loss/version mismatch)`.",
    ),
    "exam_language": _make_builtin_lens(
        lens_id="exam_language",
        name="备考考证与外语精学",
        name_en="Exam Prep & Language Learning",
        summary="适用于资格考试冲刺、语法精讲、听力口语训练、真题复盘与学科方法。",
        summary_en="For certification prep, grammar breakdowns, listening/speaking drills, past-paper reviews, and study methods.",
        sections=("考纲年份与得分锚点", "官方考规真题 vs 个人经验", "场景 -> 动作 -> 踩坑红线", "高频陷阱与复习检验标准"),
        sections_en=("Syllabus Year & Scoring Anchors", "Official Rules / Past Papers vs. Study Lore", "Scenario -> Action -> Pitfall Redline", "Common Traps & Self-Test Criteria"),
        focus_rules="保留考试大纲年份、题型分值/时限、正确率目标、语法/公式原文与错题判别锚点；硬分离官方评分规则与博主提分经验；输出 `场景 -> 动作 -> 踩坑红线`。",
        focus_rules_en="Keep syllabus year, section weights/timers, accuracy targets, exact grammar/formulas, and distractor clues; separate official rubrics from personal tips; output `Scenario -> Action -> Pitfall Redline`.",
        pitfall_rules="明确区分高频必考与冷门偏题，标注大纲修订年份风险及死记硬背的失效边界。",
        pitfall_rules_en="Distinguish high-yield topics from edge trivia; flag syllabus-change risks and where rote drills stop working.",
        quant_zh="强制保留大纲年份、题型分值与作答时间分配、每天练习量/正确率门槛、原句/公式与记忆锚点，",
        quant_en="Keep syllabus year, point weights, pacing timers, daily drill counts/accuracy targets, and verbatim formulas or sentences.",
        fact_zh="硬分离「真题原题/官方评分标准/语法定义事实」与「博主押题预测/个人备考偏好」，",
        fact_en="Separate 'Past-Paper Items / Official Rubrics / Grammar Facts' from 'Predictions / Personal Study Preferences'.",
        action_zh="将解题与复习整理为 `场景（题型/基础段位） -> 动作（判定步骤/模板/训练量） -> 踩坑红线（易混选项/超时陷阱）`。",
        action_en="Write rules as `Scenario (question type/level) -> Action (decision steps/template/drill count) -> Pitfall Redline (distractor/timing trap)`.",
    ),
    "cooking_recipes": _make_builtin_lens(
        lens_id="cooking_recipes",
        name="美食菜谱与料理复刻",
        name_en="Recipes & Culinary Guide",
        summary="适用于家常菜、烘焙甜品、饮品调配、备菜流程与厨房火候技巧。",
        summary_en="For home cooking, baking, drink ratios, meal prep workflows, and heat/timing techniques.",
        sections=("精确配料与火候时间表", "实拍成色观察 vs 口味偏好", "场景 -> 动作 -> 踩坑红线", "替代食材与翻车补救"),
        sections_en=("Exact Weights, Temps & Timers", "Visual Cues vs. Taste Preferences", "Scenario -> Action -> Pitfall Redline", "Substitutions & Rescue Steps"),
        focus_rules="保留主辅料克数/比例、油温/烤箱上下火温度、翻炒/发酵/醒面秒数分钟数与容器尺寸；硬分离物理变化信号与个人咸淡口味；输出 `场景 -> 动作 -> 踩坑红线`。",
        focus_rules_en="Keep gram weights/ratios, oil/oven temperatures, exact seconds/minutes, and pan sizes; separate physical cues from personal seasoning taste; output `Scenario -> Action -> Pitfall Redline`.",
        pitfall_rules="高亮导致糊锅、塌陷、发死、出油、太咸太腥的关键节点，标注家电功率差异与食品安全底线（如中心温度）。",
        pitfall_rules_en="Highlight burn/collapse/toughness/saltiness failure points, appliance wattage variance, and food-safety temps.",
        quant_zh="强制保留全部食材克数/毫升/比例、油温或烤箱温度（℃）、操作时长（秒/分钟）、模具尺寸与含水量，",
        quant_en="Keep all ingredient weights (g/ml/ratios), oil/oven temps (C/F), exact durations (sec/min), pan sizes, and hydration percentages.",
        fact_zh="区分「可观察物理变化事实（如起鱼眼泡/拉出薄膜/中心温度）」与「博主个人咸甜辣偏好」，",
        fact_en="Separate 'Observable Physical Cues (bubbles/windowpane/core temp)' from 'Personal Seasoning Taste'.",
        action_zh="将关键步骤写成 `场景（食材状态/灶具类型） -> 动作（火力/温度/时长/手法） -> 踩坑红线（过火/生熟/水油分离）`。",
        action_en="Write cooking rules as `Scenario (ingredient state/cooktop) -> Action (heat/temp/time/technique) -> Pitfall Redline (burn/undercook/split)`.",
    ),
    "fitness_health": _make_builtin_lens(
        lens_id="fitness_health",
        name="健身康复与健康管理",
        name_en="Fitness, Rehab & Health",
        summary="适用于力量训练、体态康复、有氧减脂、睡眠作息与营养科普。",
        summary_en="For strength training, posture rehab, cardio/fat loss, sleep hygiene, and evidence-informed nutrition.",
        sections=("训练负荷与动作参数", "循证结论事实 vs 体感经验", "场景 -> 动作 -> 踩坑红线", "禁忌人群与就医信号"),
        sections_en=("Load, Sets & Biomechanics", "Evidence Facts vs. Anecdotal Feel", "Scenario -> Action -> Pitfall Redline", "Contraindications & Medical Red Flags"),
        focus_rules="保留组数/次数/RPE 或心率区间、休息秒数、关节角度、营养克数/每公斤体重配比；硬分离指南/研究证据与个人体感经验；输出 `场景 -> 动作 -> 踩坑红线`。",
        focus_rules_en="Keep sets/reps/RPE or HR zones, rest seconds, joint angles, and g/kg nutrition ratios; separate clinical/research evidence from anecdotes; output `Scenario -> Action -> Pitfall Redline`.",
        pitfall_rules="明确标注伤病禁忌、高风险代偿动作与必须停止并就医排查的红线信号；不做个体医疗诊断或处方。",
        pitfall_rules_en="Flag injury contraindications, high-risk compensations, and stop-and-see-a-doctor red flags. Never give medical diagnoses.",
        quant_zh="强制保留组数 x 次数、RPE/最大心率百分比、组间休息秒数、节奏（如离心 3s）、角度与蛋白质/热量数值（注明体重基数），",
        quant_en="Keep sets x reps, RPE/%HRmax, rest seconds, tempo (e.g. 3s eccentric), joint angles, and kcal/protein per kg bodyweight.",
        fact_zh="硬分离「人体解剖/文献或官方指南结论」与「博主个人训练体感/补剂推广观点」，标注样本与人群前提，",
        fact_en="Separate 'Anatomy / Study / Guideline Evidence' from 'Personal Gym Feel / Supplement Opinions', noting population limits.",
        action_zh="将训练或康复方法写成 `场景（基础/部位/目标） -> 动作（发力轨迹/呼吸/剂量） -> 踩坑红线（代偿疼痛/禁忌与就医信号）`。",
        action_en="Write rules as `Scenario (level/joint/goal) -> Action (cue/breathing/dose) -> Pitfall Redline (compensation/pain/medical flag)`.",
    ),
    "humanities_podcast": _make_builtin_lens(
        lens_id="humanities_podcast",
        name="人文社科与深度播客",
        name_en="Humanities & Deep Podcasts",
        summary="适用于历史脉络、心理学、社会学、哲学与长访谈深度对谈。",
        summary_en="For history, psychology, sociology, philosophy, and long-form interview podcasts.",
        sections=("事件时间线与史料锚点", "可核验史实/研究 vs 嘉宾解读", "场景 -> 动作 -> 踩坑红线", "多元分歧与延伸书单"),
        sections_en=("Timelines & Citation Anchors", "Verifiable Facts/Studies vs. Guest Views", "Scenario -> Action -> Pitfall Redline", "Competing Views & Reading List"),
        focus_rules="保留年份时间线、地域/制度背景、原文概念、实验样本量与书目作者；硬分离可核验史实/研究与嘉宾个人解释框架；输出可用于思辨分析的 `场景 -> 动作 -> 踩坑红线`。",
        focus_rules_en="Keep dates/timelines, institutional context, original terms, study sample sizes, and exact book titles/authors; separate verifiable facts from guest interpretations; output `Scenario -> Action -> Pitfall Redline`.",
        pitfall_rules="严禁断章取义或将一家之言包装为客观真理；标明未引用一手来源、年代局限与文化语境边界。",
        pitfall_rules_en="Never quote out of context or dress one perspective as settled truth; note missing primary sources and cultural/era limits.",
        quant_zh="强制保留具体年份/时期、统计数字/实验样本量、人物全名、关键术语原词及提到的书名/作者/出处，",
        quant_en="Keep exact years/eras, statistics/sample sizes, full names, original key terms, and cited books/authors/papers.",
        fact_zh="硬分离「可核验历史事件/学术实验结果/统计事实」与「嘉宾个人价值判断/类比推论/立场观点」，",
        fact_en="Separate 'Verifiable Historical Events / Study Findings' from 'Guest Value Judgments / Analogies / Stances'.",
        action_zh="将认知模型或议题分析提炼为 `场景（社会/决策语境） -> 动作（识别维度/对照史实或他方视角） -> 踩坑红线（幸存者偏差/单一归因/断章取义）`。",
        action_en="Distill thinking tools as `Scenario (context) -> Action (lens/counter-evidence check) -> Pitfall Redline (bias/single-cause fallacy/out-of-context read)`.",
    ),
}


def list_builtin_lenses() -> list[dict[str, Any]]:
    return [lens.to_dict() for lens in BUILTIN_LENSES.values()]


def list_single_perspectives() -> list[dict[str, Any]]:
    return [
        {**meta, "primary": pid in PRIMARY_SINGLE_PERSPECTIVE_IDS}
        for pid, meta in SINGLE_PERSPECTIVES.items()
    ]


def get_lens_for_domain(domain_dir: Path, lens_id: str) -> DistillLens:
    """Prefer custom {domain_dir}/_domain_lens.md if present; otherwise resolve built-in rule set."""
    custom_path = domain_dir / "_domain_lens.md"
    if custom_path.is_file():
        text = custom_path.read_text(encoding="utf-8").strip()
        if text:
            return DistillLens.from_custom_markdown(domain_dir.name, text)
    if lens_id in BUILTIN_LENSES:
        return BUILTIN_LENSES[lens_id]
    return BUILTIN_LENSES["general_inbox"]


def build_custom_lens_markdown(user_intent: str, *, domain_label: str, ui_lang: str = "zh-CN") -> str:
    """Generate a structured custom _domain_lens.md template enforcing all 3 hard constraints."""
    intent = (user_intent or "").strip()
    if not intent:
        raise ValueError("请输入你想让 AI 重点提炼的内容。")
    if ui_lang == "en":
        return (
            f"# Custom Distillation Rules: {domain_label}\n\n"
            f"> Focus: {intent}\n\n"
            f"## Three Hard Constraints\n"
            f"1. **Preserve Quantitative & Concrete Anchors**: Keep concrete numbers, versions, thresholds, costs, timings, and exact names; ban empty filler like 'adjust appropriately'.\n"
            f"2. **Strict Fact vs. Opinion Separation**: Separate demonstrated facts/data from creator opinions, and state preconditions and failure boundaries.\n"
            f"3. **Executable `Scenario -> Action -> Pitfall Redline` Structure**: Express actionable guidance around '{intent}' so AI Agents can apply it directly.\n\n"
            f"## Anti-Hallucination & Temporal Anchoring\n"
            f"- **Anti-Hallucination**: Write \"Not provided in source\" verbatim for any unstated number, parameter, version, ratio, or threshold.\n"
            f"- **Temporal Anchoring**: Append source publication year-month (e.g. `[2025-11]`) to time-sensitive claims.\n\n"
            f"## Recommended Structure\n"
            f"1. Verified Facts & Quantitative Anchors\n"
            f"2. Preconditions & Failure Boundaries\n"
            f"3. Scenario -> Action -> Pitfall Redline\n"
            f"4. Disagreements & Evidence Anchors (`item_id` / `[MM:SS]`)\n\n"
            f"## Snapshot Separation\n"
            f"- Separate evergreen rules from `{SNAPSHOT_HEADING}` at the bottom.\n"
        )
    return (
        f"# 专题自定义提炼规则：{domain_label}\n\n"
        f"> 重点方向：{intent}\n\n"
        f"## 三项硬约束（兼顾 3 分钟速读与喂给 AI Agent）\n"
        f"1. **强制保留量化与具体锚点**：围绕「{intent}」保留参数、版本号、阈值、时间/克数/价格与型号等硬信息，严禁写成“合理配置”“注意控制风险”等无信息量废话。\n"
        f"2. **客观事实与主观观点硬分离**：明确区分视频实测数据/客观事实与博主个人推论，标明适用前提与失效边界。\n"
        f"3. **可执行 `场景 -> 动作 -> 踩坑红线` 结构**：将可落地规则逐条整理为可直接被垂直 AI Agent 引用的决策约束。\n\n"
        f"## 防脑补与时效锚定铁律\n"
        f"- **防迎合式编造**：原视频未明确提及的数字、参数、版本号、配比或阈值，必须如实标注「原片未提供」，严禁自行脑补填充。\n"
        f"- **时效年份锚定**：涉及平台规则、软件版本、市场或财报数据等强时效结论时，须在条目旁标注原片发布年月（如 `[2025-11]`）。\n\n"
        f"## 推荐输出结构\n"
        f"1. 客观事实与量化锚点\n"
        f"2. 适用前提与失效边界\n"
        f"3. 场景 -> 动作 -> 踩坑红线\n"
        f"4. 观点分歧与证据溯源（`item_id` / `[MM:SS]`）\n\n"
        f"## 时效分离\n"
        f"- 长期方法论正文与文末 `{SNAPSHOT_HEADING}` 硬分离；观点打架须并列呈现，严禁缝合假共识。\n"
    )


def render_custom_topic_skeleton(domain_label: str = "", *, ui_lang: str = "zh-CN") -> str:
    """Return a ready-to-edit universal high-signal rule skeleton for newly created custom topics."""
    name = (domain_label or "").strip() or ("Your Topic Name" if ui_lang == "en" else "你的专题名称")
    if ui_lang == "en":
        return (
            f"# {name} · Custom Distillation Rules\n\n"
            f"> Scope: Replace this line with the specific decisions, workflows, or benchmarks you collect in this topic.\n\n"
            f"## Core Hard Constraints\n"
            f"1. **Preserve Quantitative & Concrete Anchors**: Keep exact numbers, versions, prices, ratios, flags, and thresholds; ban empty filler like 'adjust appropriately'.\n"
            f"2. **Strict Fact vs. Opinion Separation**: Separate demonstrated facts/test data from creator opinions, stating preconditions and failure boundaries.\n"
            f"3. **Executable `Scenario -> Action -> Pitfall Redline` Structure**: Output actionable rules vertical AI Agents can apply directly.\n"
            f"4. **Anti-Hallucination**: For any number, parameter, version, ratio, or threshold not stated in the source video, write \"Not provided in source\" verbatim.\n"
            f"5. **Temporal Anchoring**: Append source publication year-month (e.g. `[2025-11]`) beside time-sensitive claims (rules, versions, market data).\n\n"
            f"## Recommended Output Structure\n"
            f"1. Verified Facts & Quantitative Anchors\n"
            f"2. Scenario -> Action -> Pitfall Redline\n"
            f"3. Preconditions, Disagreements & Failure Boundaries\n"
            f"4. Evidence Anchors (`item_id` / `[MM:SS]`)\n\n"
            f"## Snapshot Separation\n"
            f"- Separate evergreen rules from `{SNAPSHOT_HEADING}` at the bottom.\n"
        )
    return (
        f"# {name} · 自定义提炼规则\n\n"
        f"> 适用范围：把这句话改成你本专题重点关注的问题、场景或决策目标。\n\n"
        f"## 核心硬约束\n"
        f"1. **强制保留量化与具体锚点**：保留参数、版本号、价格区间、克数/秒数、阈值与型号等硬信息，严禁写成“合理配置”“注意控制风险”等无信息量废话。\n"
        f"2. **客观事实与主观观点硬分离**：明确区分实测数据/客观事实与博主个人推论，标明适用前提与失效边界。\n"
        f"3. **可执行 `场景 -> 动作 -> 踩坑红线` 结构**：逐条提炼可直接被垂直 AI Agent 引用的决策约束。\n"
        f"4. **防迎合式编造**：原视频未明确提及的数字、参数、版本号、配比或阈值，必须如实标注「原片未提供」，严禁自行脑补填充。\n"
        f"5. **时效年份锚定**：涉及平台规则、软件版本、市场或财报数据等强时效结论时，须在条目旁标注原片发布年月（如 `[2025-11]`）。\n\n"
        f"## 推荐输出结构\n"
        f"1. 客观事实与量化锚点\n"
        f"2. 场景 -> 动作 -> 踩坑红线\n"
        f"3. 适用前提、观点分歧与失效边界\n"
        f"4. 证据溯源（`item_id` / `[MM:SS]`）\n\n"
        f"## 时效分离\n"
        f"- 长期方法论正文与文末 `{SNAPSHOT_HEADING}` 硬分离；观点打架须并列呈现，严禁缝合假共识。\n"
    )
