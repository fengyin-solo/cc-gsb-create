#!/usr/bin/env python3
"""题面难度闸门：平台 G16「困难」下限与 G17「地狱」上限（2026-09-29 起）。

## 为什么要有这一层

平台 2026-09-29 收紧了难度质检，本期只收 `困难` / `地狱`：

- G16「题目难度达不到『困难』」→ 直接废弃、不可返修。平台判词原话：
  「难度是题目本身的属性，改写措辞或调高难度字段都无效」。
- G17「难度标『地狱』实为『困难』」→ 可返修（改标 `困难` 重提）。

本地原来只看产物规模（单侧/两侧改了多少文件、工具调用多少次）来建议难度，那套信号
测的是「这次改动有多大」，不是「这道题设计得有多难」。cc10016 就是被这里坑的：
机器信号把它推成地狱，题面本身却是平台眼里的中等题。

## 真实判例（校准依据，全部来自 cc10016 平台回执）

同一批、同一条新规则（平台 id >= 19004）下 8 条的真实验收结果：

| 编号 | 任务类型 | 平台结论 | 判词要点 |
|---|---|---|---|
| 29 | 缺陷修复 | 通过 | — |
| 1 | 代码生成 | 通过 | — |
| 13 | 功能迭代 | 通过 | — |
| 30 | 缺陷修复 | 通过 | — |
| 3 | 代码生成 | 废弃 G16 | 新增实体的常规登记、筛选排序、校验与状态保持…无架构级设计 |
| 2 | 代码生成 | 废弃 G16 | 业务功能明确，涉及状态同步与批量部分失败等边界，但无需架构级整合或关键取舍 |
| 31 | 代码重构 | 废弃 G16 | 定位三处重复校验、合并为同一判定并保持历史行为不变，属跨调用点重构，无架构级取舍 |
| 5 | 代码生成 | 待返修 G17 | 题面判定的真实难度为困难…没有体现地狱级特征 |

判据：普通任务类型要在「多模块整合 / 关键设计取舍 / 复杂技术关注点」三项里成立两项；
缺陷修复必须三项全部成立。4 条通过的普通类型都成立两项，3 条废弃的都只有一项或零项——
这条规则在这 8 条上 8/8 吻合。

两条被平台明确否定、不算困难特征的写法：

- 「新增一个实体 + 登记 + 列表 + 基础校验 + 批量部分失败 + 状态保持」——批量部分失败不算。
- 「把散落在几处的同一段判断收拢成一份、行为保持不变」——跨调用点重构不算关键设计取舍。

## 这个模块做什么

1. `evaluate_prompt()`：题面词面兜底，给出三项特征各自的命中证据、是否落入中等模板。
2. `floor_problems()`：G16 下限。普通类型词面特征不足两项、缺陷修复不足三项时拦下来；
   出题方可以在
   `round-1.meta.json` 的 `难度特征` 里按「特征名: 题面原句」申诉，原句必须在题面里
   逐字出现且带上该特征的关键词，申诉达到对应类型要求的项数才放行。
3. `hell_problems()`：G17 上限。写 `地狱` 必须给两项 `地狱特征`（同样要题面原句），
   给不出就按 `困难` 收——`困难` 平台照收，比被打回划算。

词面闸门只是兜底，不代表平台一定怎么判；但它是本地唯一能挡住「白跑一轮」的东西，
所以按「命中即拦、可申诉」的口径用，不要用 `--allow-thin-difficulty` 图省事。
"""

from __future__ import annotations

import re

FEATURE_KEYS = ("多模块整合", "关键设计取舍", "复杂技术关注点")
HELL_KEYS = (
    "需求高度开放或约束隐蔽",
    "需要架构级判断",
    "多步复杂的调试验证",
    "正确性依赖大量边界场景",
)
MIN_FEATURES = 2
BUGFIX_MIN_FEATURES = 3
MIN_HELL_FEATURES = 2
MIN_PROOF_CHARS = 8

CJK_RE = re.compile(r"[\u4e00-\u9fff]")

INTEGRATION_PATTERNS = [
    r"(另一个|其它|其他|别的|其余)[^。；]{0,4}(业务)?(模块|入口|页面|链路)"
    r"[^。；]{0,18}(同步|一致|对齐|一并|跟着|联动|同源|取到同一份|反映|重算)",
    r"(跨|打通|串联)[^。；]{0,4}(模块|系统|链路|入口|页面|业务)",
    r"(看板|概览|首页|总览|统计|报表|仪表盘|大屏|工作台|待办|待处理|提醒|通知|审批|运营页|汇总|导航)"
    r"[^。；]{0,18}(跟着|随之|同步|一并|一起|同时|联动|重算|更新|回写|刷新|落|变|一致|对齐|同源|对得上)",
    r"[^。；]{0,14}(看板|概览|首页|总览|统计|报表|告警|待办|提醒|审批|汇总|导航)"
    r"[^。；]{0,10}(对得上|一致|同源|同一个数|同一份|跟着变|同步)",
    r"(状态|结论|结果|动作|批复)[^。；]{0,10}(回写|同步到|反映到|落到|驱动)"
    r"[^。；]{0,10}(列表|详情|看板|概览|统计|待办|清单|台账|外部)",
    r"(导出|另存|打包|下发|上报)[^。；]{0,16}(与|和|跟)[^。；]{0,12}"
    r"(列表|页面|详情|台账|明细)[^。；]{0,10}(一致|对得上|同一份|一样)",
    r"(示例数据|初始化|种子数据|基础数据)[^。；]{0,16}(接口|列表|页面|概览|统计)"
    r"[^。；]{0,10}(一致|对得上|同一份|对齐)",
    r"(导出|另存|打包|下载)[^。；]{0,20}(失效|不生效|对不上|拿不到|没有反应|报错)",
    r"(同一个根因|同一处|共同导致)[^。；]{0,30}(失效|对不上|不一致|两样|报错|点不动)",
    r"(列表页|详情页|详情面板|导出入口|动作入口|工作台)[^。；]{0,20}"
    r"(与|和|跟)[^。；]{0,14}(列表|详情|导出|看板|概览|统计|汇总|台账)"
    r"[^。；]{0,12}(对不上|不一致|两样|两套|冲突)",
]

DESIGN_PATTERNS = [
    r"(优先级|优先处理|谁说了算|冲突)[^。；]{0,12}(判定|仲裁|为准|按|处理)",
    r"(按|以)[^。；]{0,12}(为准|口径)[^。；]{0,10}(重算|判定|统一|保留)",
    r"(兼容|沿用|保持|不被改写|不受影响)[^。；]{0,10}(既有|已有|历史|原有|老数据|现有)",
    r"(历史|既有|原有)[^。；]{0,10}(按当时的|按原|保持|仍)[^。；]{0,8}(不变|保留|等级|结论|取值|口径)",
    r"(幂等|只生效一次|只扣一次|只算一次|只留一条|只认第一次|只记一次|去重后只)",
    r"(覆盖而不是|按采集时间覆盖|只留最新一版|以最后一版为准|只保留最新)",
    r"(迁移|回填|补数|存量数据)[^。；]{0,10}(历史|既有|旧|存量)?(数据|记录|取值)",
    r"(灰度|回滚|降级策略|开关控制|策略可配)",
]

COMPLEX_PATTERNS = [
    r"(状态|环节|步骤)[^。；]{0,16}(流转|推进|逐段|一段一段|按顺序走)",
    r"(只能|不许|不允许|不可以)[^。；]{0,10}(跳|越|跨|倒)[^。；]{0,6}(级|步|着|序)",
    r"(单向|只能顺着|按顺序流转|回不到|不能再回到|不允许回到)",
    r"(越权|跨(班组|单位|分队|测区|科室|工序|场地))[^。；]{0,12}(提交|改动|打回|退回|挡下|拒绝)",
    r"(只读|只能查看|不能改动)[^。；]{0,12}(权限|归属|别的|其他)",
    r"(归属|权限)[^。；]{0,14}(调整|变更|换人|调班|合并)[^。；]{0,12}(历史|仍然|归原|一致)",
    r"(事务|回滚|原子|落库|持久化|缓存)[^。；]{0,12}(一致|失败|落地|同步|退回|对不上)",
    r"(并发|同时提交|同时操作|竞态|重复提交|重复登记|重复导入)[^。；]{0,14}"
    r"(只|不会|不能|拒绝|拦截|去重)",
    r"(中断|断线|失败|报错)[^。；]{0,12}(续|接着走|重试|重新加载|重新取|保留|兜底|恢复|断在第)",
    r"(分页|翻页)[^。；]{0,16}(总数|条数|对得上|一致|去重|不重复)",
    r"(性能|大数据量|超时|队列|异步|限流)[^。；]{0,12}(处理|方案|保证|要求)",
    r"(落库|持久化|缓存|事务)[^。；]{0,24}(不一致|对不上|不是同一份|丢失|没变|退回|回显|残留)",
    r"(回写|写回|落库)[^。；]{0,16}(没有|未|不|忘)[^。；]{0,8}(生效|回写|落|写)",
    r"(字段|数据|值)[^。；]{0,14}(没落库|没有落库|存不全|丢了|丢失|只剩占位)",
]

MEDIUM_NEW_PATTERNS = [
    r"(新增|新建|补一个|加一个|增加一个)[^。；]{0,10}(模块|台账|清单|视图|页面|功能)",
    r"(登记|录入|新增|维护)[^。；]{0,12}(信息|记录|数据|台账)",
]
MEDIUM_LIST_PATTERNS = [
    r"(列表|表格|视图|面板|页面|卡片)[^。；]{0,14}(展示|呈现|显示|排列|罗列)",
    r"(筛选|排序|分组|搜索|过滤|倒序)",
]
MEDIUM_RULE_PATTERNS = [
    r"(校验|必填|为空|缺失|格式|阈值|范围|重复)",
    r"(拦下|拒绝保存|不允许保存|提示|说明原因)",
]
MEDIUM_PERSIST_PATTERNS = [
    r"(刷新|重新进入|再次进入|重开|关掉(页面)?重开)[^。；]{0,8}(仍在|还在|保留|一致|对得上)",
]
BATCH_PATTERNS = [
    r"(批量|一次选中多条|多选|勾选多条|逐条给出|逐行校验|只跳过那一条|其余照常)",
]
REFACTOR_MERGE_PATTERNS = [
    r"(收拢|合并|抽取|并成|统一写法|聚合)[^。；]{0,12}(一份|一处|一个|同一)",
    r"(各写了一遍|写了三份|散在|各算各的|各按各的)",
]

FEATURE_PATTERNS = {
    "多模块整合": INTEGRATION_PATTERNS,
    "关键设计取舍": DESIGN_PATTERNS,
    "复杂技术关注点": COMPLEX_PATTERNS,
}

FEATURE_KEYWORDS = {
    "多模块整合": ("另一个", "其它", "其他", "概览", "看板", "首页", "总览", "统计", "汇总",
                   "报表", "运营页", "待办", "提醒", "审批", "导航", "导出", "另存",
                   "示例数据", "初始化", "同源", "跟着", "联动", "跨"),
    "关键设计取舍": ("优先级", "冲突", "为准", "口径", "兼容", "既有", "历史", "幂等",
                     "只留", "只认", "只生效", "覆盖", "迁移", "回填", "灰度", "回滚", "降级"),
    "复杂技术关注点": ("并发", "幂等", "越权", "权限", "归属", "只读", "事务", "回滚",
                       "落库", "缓存", "一致性", "跳级", "单向", "断点", "中断", "重试",
                       "恢复", "分页", "性能", "超时", "队列", "重复提交", "重复登记"),
}
HELL_KEYWORDS = {
    "需求高度开放或约束隐蔽": ("自行决定", "自行设计", "自行取舍", "未明确", "由你决定", "开放", "隐含"),
    "需要架构级判断": ("架构", "分层", "抽象", "通用化", "可扩展", "插件", "协议", "统一入口",
                       "跨模块", "领域模型", "接口契约"),
    "多步复杂的调试验证": ("复现", "根因", "排查", "逐级", "回归", "多次", "逐步定位"),
    "正确性依赖大量边界场景": ("边界", "极值", "空值", "缺省", "缺失", "并发", "超时",
                               "异常", "兼容", "越界", "回退"),
}


def _find(patterns: list[str], text: str) -> list[str]:
    evidence: list[str] = []
    for pattern in patterns:
        for match in re.finditer(pattern, text):
            token = match.group(0).strip()
            if token and token not in evidence:
                evidence.append(token)
    return evidence


def _normalize_task_type(task_type: str) -> str:
    return re.sub(r"\s+", "", str(task_type or "")).lower()


def required_feature_count(task_type: str) -> int:
    """普通类型至少两项；缺陷修复（含 Bug 修复 / bugfix 别名）强制三项全备。"""
    normalized = _normalize_task_type(task_type)
    if normalized in {"缺陷修复", "bug修复", "bugfix"}:
        return BUGFIX_MIN_FEATURES
    return MIN_FEATURES


def evaluate_prompt(text: str, task_type: str = "") -> dict:
    """题面词面兜底：三项特征的命中证据 + 是否落入平台点名过的中等模板。"""
    text = str(text or "")
    task_type = _normalize_task_type(task_type)
    features = {
        "多模块整合": _find(INTEGRATION_PATTERNS, text),
        "关键设计取舍": _find(DESIGN_PATTERNS, text),
        "复杂技术关注点": _find(COMPLEX_PATTERNS, text),
    }
    medium = {
        "新增实体": _find(MEDIUM_NEW_PATTERNS, text),
        "列表呈现": _find(MEDIUM_LIST_PATTERNS, text),
        "基础校验": _find(MEDIUM_RULE_PATTERNS, text),
        "刷新保持": _find(MEDIUM_PERSIST_PATTERNS, text),
        "跨调用点收拢": _find(REFACTOR_MERGE_PATTERNS, text),
    }
    medium_hits = sum(1 for value in medium.values() if value)
    medium_template = medium_hits >= 3
    positions = {"多模块整合": 0, "关键设计取舍": 1, "复杂技术关注点": 2}
    ranked = sorted((name for name, ev in features.items() if ev),
                    key=lambda name: positions[name])
    required = required_feature_count(task_type)
    return {
        "特征": {name: ev for name, ev in features.items() if ev},
        "特征数": len(ranked),
        "要求特征数": required,
        "中等模板": medium_template,
        "中等证据": {name: ev for name, ev in medium.items() if ev},
        "建议档位": "困难" if len(ranked) >= required else "不达困难",
    }


def _quote_in_prompt(quote: str, prompt: str) -> bool:
    quote = str(quote or "").strip().strip("「」『』\"'")
    if len(CJK_RE.findall(quote)) < MIN_PROOF_CHARS:
        return False
    return bool(prompt) and quote in prompt


def _collect_proofs(raw, prompt: str, keywords: dict, allowed: tuple,
                    patterns: dict | None = None) -> tuple[list[str], list[str], list[str]]:
    """把「特征名: 题面原句」这类申诉拆开核对。

    返回 (成立的特征, 其中证据够硬的, 不成立的原因)。原句必须逐字出现在题面里；
    对应项数里至少要有一项能对上该特征的句式或带上两个关键词，避免随手抄两句空话就过。
    """
    patterns = patterns or {}
    if not raw:
        return [], [], []
    items = list(raw.items()) if isinstance(raw, dict) else []
    if isinstance(raw, str):
        items = []
        for part in re.split(r"[；;\n]", raw):
            if not part.strip():
                continue
            head, sep, tail = part.partition(":")
            if not sep:
                head, _, tail = part.partition("：")
            items.append((head.strip(), tail.strip()))
    ok: list[str] = []
    strong: list[str] = []
    bad: list[str] = []
    for name, proof in items:
        name = str(name or "").strip()
        proof = str(proof or "").strip()
        if not name:
            continue
        if name not in allowed:
            bad.append(f"{name} 不是 {' / '.join(allowed)} 里的特征名")
            continue
        if not _quote_in_prompt(proof, prompt):
            bad.append(f"{name} 的题面原句在题面里找不到（要逐字引用、至少 {MIN_PROOF_CHARS} 个汉字）：{proof[:40]}")
            continue
        keys = keywords.get(name, ())
        matched_pattern = bool(_find(patterns.get(name, []), proof))
        matched_keyword = sum(1 for key in keys if key in proof)
        ok.append(name)
        if matched_pattern or matched_keyword >= 2:
            strong.append(name)
    return ok, strong, bad


def floor_problems(prompt: str, task_type: str = "", meta: dict | None = None) -> list[str]:
    """G16 下限：普通类型至少两项，缺陷修复三项全备，否则这一条跑完也会被判废。"""
    meta = meta or {}
    prompt = str(prompt or "")
    verdict = evaluate_prompt(prompt, task_type)
    required = required_feature_count(task_type)
    proofs, strong, bad = _collect_proofs(
        meta.get("难度特征"), prompt, FEATURE_KEYWORDS, FEATURE_KEYS, FEATURE_PATTERNS)
    if proofs:
        if len(set(proofs)) >= required and strong:
            return []
        detail = "；".join(bad[:2])
        return [f"G16 难度下限：难度特征申诉不成立（写到 {len(set(proofs))} 项"
                f"{'、'.join(proofs) or '无'}，够硬的 {len(strong)} 项）。"
                f"要 {required} 项逐字来自题面的原句、且至少一项能对上该特征的句式或两个关键词"
                f"{'：' + detail if detail else ''}"]
    if verdict["特征数"] >= required:
        return []
    shape = medium_shape_reasons(prompt, task_type)
    found = "、".join(verdict["特征"]) or "无"
    shape_note = f"（还落在平台判词点名过的中等形状上：{'；'.join(shape)}）" if shape else ""
    if required == MIN_FEATURES:
        first = f"G16 难度下限：题面只读出 {found} 这一档困难特征，凑不满两项{shape_note}。"
    else:
        first = (
            "G16 难度下限：缺陷修复必须同时成立多模块整合、关键设计取舍、复杂技术关注点三项，"
            f"题面只读出 {found}{shape_note}。"
        )
    return [
        first,
        "平台 2026-09-29 的新口径下，这一档跑完会按「题目难度达不到困难」直接废弃且不可返修"
        "（cc10016 在 11:00 之后提交的 5 条全部出问题：4 条废弃 + 1 条返修）。"
        "换切入点在题面里补进真正的多模块后果或关键设计取舍；确判困难，就在 "
        f"verify/round-1.meta.json 的「难度特征」里按「特征名: 题面原句」申诉{required}项"
    ]


def medium_shape_reasons(prompt: str, task_type: str = "") -> list[str]:
    """平台判词点名过的中等形状（这三种才硬拦，其余只进 watch 清单）。

    1. `新增实体 + 列表/筛选/排序 + 校验 + 状态保持`，没有任何跨模块后果或设计取舍
       ——cc10016 #3 的判词。
    2. `新增实体 + 批量部分失败 + 状态同步`，同样没有跨模块后果或设计取舍
       ——cc10016 #2 的判词明确说「批量部分失败等边界」不算困难特征。
    3. `把散落在几处的同一段判断收拢成一份、行为保持不变`——跨调用点重构，
       cc10016 #31 的判词明确说这不算关键设计取舍。
    """
    prompt = str(prompt or "")
    verdict = evaluate_prompt(prompt, task_type)
    reasons: list[str] = []
    cross = bool(verdict["特征"]["多模块整合"]) if "多模块整合" in verdict["特征"] else False
    design = bool(verdict["特征"]["关键设计取舍"]) if "关键设计取舍" in verdict["特征"] else False
    new_entity = _find(MEDIUM_NEW_PATTERNS, prompt)
    list_or_rule = _find(MEDIUM_LIST_PATTERNS, prompt) + _find(MEDIUM_RULE_PATTERNS, prompt)
    batch = _find(BATCH_PATTERNS, prompt)
    persist = _find(MEDIUM_PERSIST_PATTERNS, prompt)
    merge = _find(REFACTOR_MERGE_PATTERNS, prompt)
    if task_type in ("代码生成", "功能迭代", "") and new_entity and not (cross or design):
        if list_or_rule or batch or persist:
            detail = "、".join((new_entity + list_or_rule + batch + persist)[:3])
            reasons.append(f"新增实体的常规登记与列表/校验/批量/状态保持（{detail}）")
    if task_type in ("代码重构", "工程化", "") and merge and not (cross or design):
        reasons.append(f"跨调用点把同一段判断收拢成一份（{merge[0]}），没有架构级取舍")
    return reasons


def hell_problems(level: str, prompt: str, meta: dict | None = None) -> list[str]:
    """G17 上限：只有题面确实具备两项地狱特征才允许写地狱。"""
    if str(level or "").strip() != "地狱":
        return []
    meta = meta or {}
    proofs, strong, bad = _collect_proofs(meta.get("地狱特征"), str(prompt or ""),
                                          HELL_KEYWORDS, HELL_KEYS)
    if len(proofs) >= MIN_HELL_FEATURES:
        return []
    detail = "；".join(bad[:2])
    suffix = f"（{detail}）" if detail else ""
    return [
        f"G17 难度上限：写的是地狱，但地狱特征只对上 {len(proofs)} 项"
        f"（{'、'.join(proofs) or '无'}），平台会按「难度标地狱实为困难」打回{suffix}。"
        "平台两档都收：判不准就按困难写；确要写地狱，在 verify/round-1.meta.json 的"
        "「地狱特征」里给两项题面原句"
    ]
