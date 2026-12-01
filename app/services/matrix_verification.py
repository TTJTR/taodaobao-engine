"""Conservative comparison of clauses with versioned enterprise evidence."""

import asyncio
import hashlib
import re
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel

from app.ai.model_client import ModelClientError
from app.services.ai_harness import run_validated_generation
from app.services.retrieval_service import search_terms


class MetricStatement(BaseModel):
    quote: str
    value: str | None = None
    unit: str | None = None
    operator: Literal["ge", "gt", "le", "lt", "eq"] | None = None
    environment: Literal["production", "test", "unknown"] = "unknown"


class EvidenceStatement(MetricStatement):
    asset_id: str
    source_id: str
    source_version: int
    quote_sha256: str | None = None
    outcome: str


class MetricComparison(BaseModel):
    metric: str
    requirement: MetricStatement
    evidence: EvidenceStatement | None = None
    outcome: str


class CapabilityCheck(BaseModel):
    requirement: str
    outcome: Literal["met", "missing_evidence"]
    quote_hashes: list[str]


class MatrixVerificationV1(BaseModel):
    schema_version: Literal[1] = 1
    state: Literal["supported", "insufficient", "conflicting", "no_evidence"]
    requirement_version: int
    requirement: MetricStatement
    evidence: list[EvidenceStatement]
    comparisons: list[MetricComparison] = []
    capability_checks: list[CapabilityCheck] = []
    model_check: Literal["not_requested", "validated", "rejected"] = "not_requested"


_METRICS = {
    "availability": r"(?:系统)?(?:可用率|可用性)",
    "concurrency": r"(?:最大)?并发(?:用户数|数)?",
}
_NUMBER = r"(?P<value>[0-9]+(?:\.[0-9]+)?)\s*(?P<unit>%|万)?"
_OPERATORS = {
    ">=": "ge", "≥": "ge", "至少": "ge", "不低于": "ge", "不少于": "ge",
    "<=": "le", "≤": "le", "不超过": "le", ">": "gt", "<": "lt",
}
_COMPLEX = re.compile(r"[；;]|(?:且|并且|同时|以及|并须|并应|并通过|或)")
_UNSAFE = re.compile(r"监控|目标|预计|计划|假设|未达到|不支持|无法|不能|尚未|模拟|并非|不代表")
_FRONTMATTER = re.compile(
    r"\A\ufeff?---[ \t]*\r?\n.*?^(?:---|\.\.\.)[ \t]*(?:\r?\n|\Z)", re.MULTILINE | re.DOTALL
)
_REDO_LOG_SIZE = re.compile(r"(?:单个\s*)?redo\s+log\s*文件大小", re.I)
_REDO_LOG_DEFAULT = re.compile(
    r"(?:(?:默认值?\s*(?:为|[=:])?\s*(?P<with_unit>\d+(?:\.\d+)?)\s*(?P<unit>MiB|MB)\b)"
    r"|(?:单位\s*(?P<declared_unit>MiB|MB)\s*[,，]\s*默认值?\s*(?:为|[=:])?\s*(?P<declared>\d+(?:\.\d+)?)))",
    re.I,
)


def _environment(text: str) -> Literal["production", "test", "unknown"]:
    if "测试" in text and "生产" not in text:
        return "test"
    if "生产" in text and "测试" not in text:
        return "production"
    return "unknown"


def _metric(text: str) -> tuple[str | None, MetricStatement]:
    result = MetricStatement(quote=text, environment=_environment(text))
    normalized = text.translate(
        str.maketrans({"％": "%", "：": ":", "＝": "=", "＞": ">", "＜": "<"})
    )
    scope = _REDO_LOG_SIZE.search(normalized)
    if scope:
        default = _REDO_LOG_DEFAULT.match(normalized[scope.end():].lstrip(" ，,:"))
        if default:
            result.value = default["with_unit"] or default["declared"]
            result.unit = {"mib": "MiB", "mb": "MB"}[
                (default["unit"] or default["declared_unit"]).lower()
            ]
            result.operator = "eq"
        return "redo_log_default_size", result
    for key, label in _METRICS.items():
        if not re.search(label, normalized):
            continue
        match = re.search(
            rf"{label}\s*(?:应|需|须)?\s*(?P<op>>=|<=|≥|≤|至少|不低于|不少于|不超过|>|<|[=:]|为|达到)?\s*{_NUMBER}",
            normalized,
        )
        if not match and key == "concurrency":
            match = re.search(
                rf"(?P<op>>=|<=|≥|≤|至少|不低于|不少于|不超过|>|<)?\s*{_NUMBER}\s*{label}",
                normalized,
            )
        if not match:
            return key, result
        unit = match["unit"]
        if (key == "availability" and unit != "%") or (key == "concurrency" and unit == "%"):
            return key, result
        value = Decimal(match["value"]) * (10000 if unit == "万" else 1)
        if key == "availability" and value > 100:
            return key, result
        result.value = format(value, "f")
        result.unit = "%" if key == "availability" else "count"
        result.operator = _OPERATORS.get(match["op"], "eq")
        return key, result
    return None, result


def _meets(requirement: MetricStatement, evidence: MetricStatement) -> bool:
    actual, threshold = Decimal(evidence.value), Decimal(requirement.value)
    if evidence.unit != requirement.unit:
        factors = {"MB": Decimal(1000000), "MiB": Decimal(1048576)}
        if evidence.unit not in factors or requirement.unit not in factors:
            return False
        actual *= factors[evidence.unit]
        threshold *= factors[requirement.unit]
    match requirement.operator:
        case "ge":
            return evidence.operator in {"eq", "gt", "ge"} and actual >= threshold
        case "gt":
            return (evidence.operator in {"eq", "gt", "ge"} and actual > threshold) or (
                evidence.operator == "gt" and actual == threshold
            )
        case "le":
            return evidence.operator in {"eq", "lt", "le"} and actual <= threshold
        case "lt":
            return (evidence.operator in {"eq", "lt", "le"} and actual < threshold) or (
                evidence.operator == "lt" and actual == threshold
            )
        case _:
            return evidence.operator == "eq" and actual == threshold


def _threshold_outcome(requirement: MetricStatement, evidence: MetricStatement) -> str:
    if _meets(requirement, evidence):
        return "met"

    complements = {
        "ge": ("lt",),
        "gt": ("le",),
        "le": ("gt",),
        "lt": ("ge",),
        "eq": ("lt", "gt"),
    }
    incompatible = any(
        _meets(requirement.model_copy(update={"operator": operator}), evidence)
        for operator in complements.get(requirement.operator, ())
    )
    return "below_requirement" if incompatible else "unverifiable"


_RECOVERY = re.compile(
    r"(?<![a-z0-9_])(?P<metric>RPO|RTO)(?![a-z_])\s*(?:时间\s*)?(?:(?:必须|应当|应|须)\s*)?"
    r"(?P<op><=|>=|[≤≥<>=＝]|等于|为|小于|低于|不超过|大于|至少|达到)?"
    r"\s*(?P<value>\d+(?:\.\d+)?)\s*(?P<unit>毫秒|ms|秒|s|分钟|min|小时|h)?", re.I,
)
_RECOVERY_TERM = re.compile(r"(?<![a-z0-9_])(?:RPO|RTO)(?![a-z_])", re.I)
_TIME_IN_SECONDS = {
    "毫秒": Decimal(".001"), "ms": Decimal(".001"), "秒": Decimal(1), "s": Decimal(1),
    "分钟": Decimal(60), "min": Decimal(60), "小时": Decimal(3600), "h": Decimal(3600),
}
_RECOVERY_SCOPE = re.compile(
    r"异地(?:灾备|容灾)?|同城(?:多可\s*用区|双中心)?|多可\s*用区|单(?:数据库)?实例|单节点"
)


def recovery_metrics(text: str) -> dict[str, MetricStatement]:
    normalized = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", text)
    result = {
        match.group().upper(): MetricStatement(quote=text, environment=_environment(text))
        for match in _RECOVERY_TERM.finditer(text)
    }
    seen = set()
    for match in _RECOVERY.finditer(normalized):
        metric = match["metric"].upper()
        if metric in seen:
            result[metric].value = None
            continue
        seen.add(metric)
        unit = (match["unit"] or "").lower()
        value = Decimal(match["value"])
        if not unit and value != 0:
            continue
        if re.match(r"[.\d%~～—-]|(?:至|到)\s*\d|(?:年|月|天|周|分)(?!钟)|"
                    r"(?!RPO|RTO)[a-zA-Z]", normalized[match.end():], re.I):
            continue
        result[metric].value = format(
            (value * _TIME_IN_SECONDS.get(unit, Decimal(1))).normalize(), "f"
        )
        result[metric].unit = "s"
        result[metric].operator = {"小于": "lt", "低于": "lt", "大于": "gt"}.get(
            match["op"], _OPERATORS.get(match["op"], "eq")
        )
    return result


def _verbatim_body(row, source) -> str:
    if source is None or not source.content:
        return ""
    scoped = (row.get("data") or {}).get("source_chunk", source.content)
    if not scoped or scoped not in source.content:
        return ""
    frontmatter = _FRONTMATTER.match(source.content)
    offset = source.content.find(scoped)
    return scoped[max(0, frontmatter.end() - offset):] if frontmatter else scoped


def _verify_recovery(text, version, candidates, metrics) -> MatrixVerificationV1:
    comparisons = [MetricComparison(metric=key, requirement=metric, outcome="missing_value")
                   for key, metric in metrics.items()]
    normalized = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", text)
    residual = _RECOVERY.sub("", normalized)
    scope = set(_RECOVERY_SCOPE.findall(normalized))
    residual = _RECOVERY_SCOPE.sub("", residual)
    residual = re.sub(
        r"生产环境|测试环境|故障时|场景下|要求|必须|需满足|应满足|同时|以及|并且|且|和|与|均",
        "",
        residual,
    )
    recognized_only = not re.search(r"[\w\u4e00-\u9fff]", residual)
    if not recognized_only:
        comparisons.append(
            MetricComparison(
                metric="其他约束", requirement=MetricStatement(quote=text), outcome="unverifiable"
            )
        )
    rank = {
        "met": 4,
        "below_requirement": 3,
        "scope_mismatch": 2,
        "imprecise": 1,
        "unverifiable": 1,
        "missing_value": 0,
    }
    entries = []
    complete = None
    conflicts = {}
    for row, source in candidates:
        for match in re.finditer(r"[^。！？\r\n]+", _verbatim_body(row, source)):
            quote = match.group().strip()
            if not quote or len(quote) > 400:
                continue
            actual = recovery_metrics(quote)
            if not actual.keys() & metrics.keys():
                continue
            raw_scope = set(_RECOVERY_SCOPE.findall(quote))
            shared_scope = raw_scope == scope
            local = []
            for key, expected in metrics.items():
                evidence = actual.get(key)
                outcome = "missing_value"
                if evidence is not None:
                    if evidence.value is None and re.search(r"秒级|分钟级|小时级", quote):
                        outcome = "imprecise"
                    elif (
                        not shared_scope
                        or ("测试" in quote and "生产" in quote)
                        or (
                            expected.environment != "unknown"
                            and evidence.environment != expected.environment
                        )
                        or (evidence.environment == "test" and expected.environment != "test")
                    ):
                        outcome = "scope_mismatch"
                    elif (
                        evidence.value is not None
                        and expected.value is not None
                        and not _UNSAFE.search(quote)
                    ):
                        outcome = _threshold_outcome(expected, evidence)
                local.append(
                    MetricComparison(
                        metric=key,
                        requirement=expected,
                        outcome=outcome,
                        evidence=EvidenceStatement(
                            **evidence.model_dump(),
                            asset_id=row["id"],
                            source_id=str(source.id),
                            source_version=source.content_version,
                            quote_sha256=hashlib.sha256(quote.encode()).hexdigest(),
                            outcome=outcome,
                        )
                        if evidence
                        else None,
                    )
                )
            met = recognized_only and all(entry.outcome == "met" for entry in local)
            entries.append(
                EvidenceStatement(
                    quote=quote,
                    asset_id=row["id"],
                    source_id=str(source.id),
                    source_version=source.content_version,
                    quote_sha256=hashlib.sha256(quote.encode()).hexdigest(),
                    environment=_environment(quote),
                    outcome="met" if met else "unverifiable",
                )
            )
            if met and complete is None:
                complete = local
            for entry in local:
                if entry.outcome == "below_requirement":
                    conflicts.setdefault(entry.metric, entry)
            for index, entry in enumerate(local):
                if entry.evidence and (comparisons[index].evidence is None or
                                       rank[entry.outcome] > rank[comparisons[index].outcome]):
                    comparisons[index] = entry
    if complete:
        comparisons = [conflicts[entry.metric].model_copy(update={"outcome": "conflicting"})
                       if entry.metric in conflicts else entry for entry in complete]
    elif comparisons and all(entry.outcome == "met" for entry in comparisons):
        comparisons.append(
            MetricComparison(
                metric="同一证据范围",
                requirement=MetricStatement(quote=text),
                outcome="unverifiable",
            )
        )
    # Individual hits from different reports never establish a compound commitment.
    entries.sort(key=lambda item: item.outcome != "met")
    state = ("conflicting" if conflicts else "supported") if complete else (
        "insufficient" if candidates else "no_evidence"
    )
    return MatrixVerificationV1(state=state, requirement_version=version,
        requirement=MetricStatement(quote=text), evidence=entries[:20], comparisons=comparisons)


def verify_requirement(
    text: str, version: int, candidates: list[tuple[dict, object]]
) -> MatrixVerificationV1:
    recovery = recovery_metrics(text)
    if recovery:
        return _verify_recovery(text, version, candidates, recovery)
    key, requirement = _metric(text)
    # A single recognized metric cannot establish a compound clause.
    compound = bool(_COMPLEX.search(text) or len(re.findall(r"\d+(?:\.\d+)?", text)) != 1)
    statements = []
    terms = [term for term in search_terms(text) if not term[0].isdigit()]
    for row, source in candidates:
        for match in re.finditer(r"[^。！？；;\r\n]+", _verbatim_body(row, source)):
            quote = match.group().strip()
            if not quote or len(quote) > 1000:
                continue
            found_key, evidence = _metric(quote)
            if not (key and key == found_key) and not any(
                term in quote.casefold() for term in terms
            ):
                continue
            if key != found_key or _UNSAFE.search(quote):
                evidence.value = None
                evidence.operator = None
            outcome = "missing_value" if evidence.value is None else "unverifiable"
            if evidence.value is not None and (
                evidence.environment == "test"
                and requirement.environment != "test"
                or requirement.environment != "unknown"
                and evidence.environment != requirement.environment
            ):
                outcome = "scope_mismatch"
            elif requirement.value is not None and evidence.value is not None and not compound:
                outcome = _threshold_outcome(requirement, evidence)
            statements.append(EvidenceStatement(
                **evidence.model_dump(),
                asset_id=row["id"], source_id=str(source.id),
                source_version=source.content_version,
                quote_sha256=hashlib.sha256(quote.encode("utf8")).hexdigest(),
                outcome=outcome,
            ))
    # Missing original material remains a candidate but cannot prove the clause.
    outcomes = {statement.outcome for statement in statements}
    if {"met", "below_requirement"} <= outcomes:
        state = "conflicting"
    elif "met" in outcomes:
        state = "supported"
    elif statements or candidates:
        state = "insufficient"
    else:
        state = "no_evidence"
    statements.sort(key=lambda entry: entry.outcome != "met")
    return MatrixVerificationV1(
        state=state, requirement_version=version, requirement=requirement,
        evidence=statements[:20],
    )


MODEL_EXCERPT_LIMIT = 5
MODEL_EXCERPT_CHAR_LIMIT = 400
MODEL_REQUIREMENT_CHAR_LIMIT = 800

_FUNCTION = re.compile(r"支持|提供|具备|保障|保证|实现|可使用|能够|compatible|supports?\b", re.I)
_ASSERTION = re.compile(
    r"支持|提供|具备|保障|保证|实现|部署|管理|同步|复制|备份|恢复|运行|使用|查询|检测|报警|配置|切换|可以|能够|supports?\b",
    re.I,
)
_SUBPOINT = re.compile(
    r"(?<![A-Za-z])[a-z][)）]\s*|[；;]\s*|[，,]\s*(?=(?:并\s*)?(?:支持|具备|提供))", re.I
)
_THRESHOLD = re.compile(
    r"\d|[≥≤<>％%]|(?:至少|至多|最多|不低于|不超过|不少于|小于|大于)\s*[一二两三四五六七八九十百千万半]"
    r"|零(?:数据)?(?:丢失|停机|延迟)|[一二两三四五六七八九十百千万半]+"
    r"(?:秒钟?|分钟|小时|天内|个工作日|个月|年内|倍|种|副本|个节点)|(?:毫秒|秒|分钟|小时|天)级"
)
_NON_PROOF_LINE = re.compile(
    r"^(?:\s*#{1,6}\s|\s*\|.*\|\s*$|\s*(?:title|summary|description)\s*:|\s*(?:[-*+]\s*)?\[[^]]+\]\(#|\s*(?:本[文节章]|下面|如下|本文档|本教程)\s*(?:主要)?(?:介绍|描述|说明|概述))",
    re.I,
)
_NON_PROOF = re.compile(r"不会|无法|不能|尚未|暂不|不支持|不提供|不能保证|计划支持|仅用于演示|模拟")
_KEYWORDS = re.compile(r"(?<![a-zA-Z0-9])(?:ODBC|JDBC|RPO|RTO|NUMA|SMP)(?![a-zA-Z0-9])", re.I)
_GENERIC_TERMS = {
    "数据库",
    "数据",
    "功能",
    "能力",
    "支持",
    "提供",
    "具备",
    "系统",
    "要求",
    "技术",
    "保证",
    "服务",
    "使用",
}


def qualitative_points(text: str) -> list[str]:
    # The parser preserves table labels and the yes/no column in the original quote.
    table = re.match(r"^\s*\d+\s+(?:功能|性能|可靠|兼容|服务|安全|通用|易用|可维护|可扩展)", text)
    if table:
        body = re.sub(r"^\s*\d+\s+", "", text)
        labels = re.match(r"^.{1,90}?\s[是否]\s+", body, re.S)
        if (
            labels
            and not _THRESHOLD.search(labels.group())
            and not _FUNCTION.search(labels.group())
        ):
            body = body[labels.end() :]
    else:
        body = re.sub(r"^\s*\d+[、.](?=\s)", "", text)
    body = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", body)
    if (
        _THRESHOLD.search(body)
        or recovery_metrics(body)
        or _metric(body)[0]
        or not _FUNCTION.search(body)
    ):
        return []
    parts = [part.strip(" \t\n，,。；;") for part in _SUBPOINT.split(body)]
    return [part for part in parts if len(part) >= 3]


def _substantive_line(line: str) -> bool:
    return (not _NON_PROOF_LINE.match(line) and not _NON_PROOF.search(line)
            and bool(_ASSERTION.search(line)) and len(re.findall(r"[\w\u4e00-\u9fff]", line)) >= 13)


def _point_overlap(point: str, quote: str) -> int:
    return sum(term in quote.casefold() for term in set(search_terms(point)) - _GENERIC_TERMS)


def _qualitative_excerpts(points, candidates):
    distinct = {}
    for row, source in candidates:
        body = _verbatim_body(row, source)
        for match in re.finditer(r"[^\r\n]+", body):
            line = match.group().strip()
            if not _substantive_line(line):
                continue
            for quote in (line, *re.findall(r"[^。！？]+[。！？]", line)):
                quote = quote.strip()
                if (quote in distinct or len(quote) > MODEL_EXCERPT_CHAR_LIMIT
                        or not _substantive_line(quote) or quote not in source.content):
                    continue
                distinct[quote] = EvidenceStatement(
                    quote=quote,
                    asset_id=row["id"],
                    source_id=str(source.id),
                    source_version=source.content_version,
                    quote_sha256=hashlib.sha256(quote.encode("utf8")).hexdigest(),
                    environment=_environment(quote),
                    outcome="met",
                )
    picks = {}
    for point in points:
        ranked = sorted(distinct.values(), key=lambda item: -_point_overlap(point, item.quote))
        for item in ranked[:3]:
            if _point_overlap(point, item.quote):
                picks.setdefault(item.quote, item)
    return list(picks.values())[: max(5, min(12, len(points) * 3))]


async def verify_qualitative_with_model(engine, result, candidates, points):
    excerpts = _qualitative_excerpts(points, candidates)
    missing = [
        CapabilityCheck(requirement=point, outcome="missing_evidence", quote_hashes=[])
        for point in points
    ]
    if not excerpts:
        return result.model_copy(update={"capability_checks": missing})

    async def generate(feedback):
        return await engine.verify_matrix_capabilities(points,
            [{"index": i, "quote": item.quote} for i, item in enumerate(excerpts)], feedback)

    def validate(payload):
        checks = payload.get("checks") if isinstance(payload, dict) else None
        if not isinstance(checks, list) or len(checks) != len(points):
            raise ValueError("checks must cover every supplied requirement exactly once")
        by_point = {}
        for check in checks:
            point_id = check.get("point") if isinstance(check, dict) else None
            if type(point_id) is not int or not 0 <= point_id < len(points) or point_id in by_point:
                raise ValueError("checks must contain distinct valid point indexes")
            links = check.get("evidence")
            if not isinstance(links, list) or len(links) > 3:
                raise ValueError("each evidence list must contain zero to three original excerpts")
            selected = set()
            for link in links:
                index = link.get("index") if isinstance(link, dict) else None
                if (
                    type(index) is not int
                    or not 0 <= index < len(excerpts)
                    or link.get("quote") != excerpts[index].quote
                ):
                    raise ValueError("each quote must exactly match its supplied excerpt")
                expected_environment = _environment(points[point_id])
                item = excerpts[index]
                if not _point_overlap(points[point_id], item.quote) or (
                    item.environment == "test"
                    and expected_environment != "test"
                    or expected_environment != "unknown"
                    and item.environment != expected_environment
                ):
                    raise ValueError(
                        "an excerpt must directly overlap its requirement "
                        "in the applicable environment"
                    )
                selected.add(index)
            required_protocols = {key.casefold() for key in _KEYWORDS.findall(points[point_id])}
            cited_protocols = {
                key.casefold()
                for index in selected
                for key in _KEYWORDS.findall(excerpts[index].quote)
            }
            if selected and not required_protocols <= cited_protocols:
                raise ValueError("evidence must mention required named protocols explicitly")
            by_point[point_id] = selected
        return by_point

    try:
        async with asyncio.timeout(35):
            checked = await run_validated_generation(generate, validate)
    except (ValueError, TimeoutError, ModelClientError):
        return result.model_copy(update={"capability_checks": missing, "model_check": "rejected"})
    checks = [
        CapabilityCheck(
            requirement=point,
            outcome="met" if checked[i] else "missing_evidence",
            quote_hashes=[excerpts[j].quote_sha256 for j in sorted(checked[i])],
        )
        for i, point in enumerate(points)
    ]
    supported = all(checked.values())
    used = set().union(*checked.values())
    evidence = [
        excerpts[i].model_copy(update={"outcome": "met" if supported else "partial_match"})
        for i in sorted(used)
    ]
    return result.model_copy(
        update={
            "state": "supported" if supported else "insufficient",
            "evidence": evidence,
            "capability_checks": checks,
            "model_check": "validated",
        }
    )


async def verify_with_model(engine, result: MatrixVerificationV1) -> MatrixVerificationV1:
    """The model can select excerpts; deterministic comparison controls release."""
    if result.state == "no_evidence" or not result.evidence:
        return result
    indexed = {}
    seen_assets = set()
    for item in result.evidence:
        if item.asset_id in seen_assets:
            continue
        quote = item.quote[:MODEL_EXCERPT_CHAR_LIMIT]
        if quote != item.quote and item.value is not None:
            key, original = _metric(item.quote)
            short_key, short = _metric(quote)
            if (short_key, short.value, short.operator, short.environment) != (
                key, original.value, original.operator, original.environment
            ):
                continue
        seen_assets.add(item.asset_id)
        indexed[len(indexed)] = item.model_copy(update={"quote": quote})
        if len(indexed) == MODEL_EXCERPT_LIMIT:
            break
    if not indexed:
        state = "insufficient" if result.state == "supported" else result.state
        return result.model_copy(update={"state": state, "model_check": "rejected"})
    excerpts = [{"index": index, "quote": item.quote} for index, item in indexed.items()]

    async def generate(feedback):
        return await engine.extract_matrix_evidence(
            result.requirement.quote[:MODEL_REQUIREMENT_CHAR_LIMIT], excerpts, feedback
        )

    def validate(payload):
        if not isinstance(payload, dict) or not isinstance(payload.get("statements"), list):
            raise ValueError("statements must be a nonempty array")
        if not payload["statements"]:
            if payload.get("decision") == "no_supported_excerpt":
                return set()
            raise ValueError("statements cannot be empty when supplied excerpts are available")
        selected = set()
        for index, statement in enumerate(payload["statements"]):
            if not isinstance(statement, dict) or type(statement.get("index")) is not int:
                raise ValueError(f"statements[{index}].index must identify a supplied excerpt")
            expected = indexed.get(statement["index"])
            if expected is None or statement.get("quote") != expected.quote:
                raise ValueError(
                    f"statements[{index}].quote must equal the supplied original excerpt"
                )
            if statement.get("value") != expected.value:
                raise ValueError(f"statements[{index}].value must equal the parsed value or null")
            selected.add(statement["index"])
        return selected

    try:
        async with asyncio.timeout(35):
            selected = await run_validated_generation(generate, validate)
    except (ValueError, TimeoutError, ModelClientError):
        state = "insufficient" if result.state == "supported" else result.state
        return result.model_copy(update={"state": state, "model_check": "rejected"})
    if result.state == "supported" and not any(indexed[i].outcome == "met" for i in selected):
        return result.model_copy(update={"state": "insufficient", "model_check": "rejected"})
    return result.model_copy(update={"model_check": "validated"})
