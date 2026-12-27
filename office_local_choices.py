"""Optional structured Glimmer adapter. Same registered local profile, never an external provider."""

from inference import data_json
from office_models import ProfileChat, GLIMMER

FORM_POLICY = (
    "你是 Hestia AI 的私人来表助手。仅从用户明确给出的公斤数中选定本次要填的最终数量，"
    "quantity_kg 取字符串。用户修改了数量时取修改后的数值。缺少依据时用 ask。仅输出指定 JSON，"
    "不换算单位，不提交，不发信，不签章。身份、客户、日期、金额、来源和模板均由工作台单独核实。"
)


def allowed(view):
    """Scope, units and the approved price come from the host. No guessing from an old file."""
    from office_forms import QTY, PRICE
    import re
    from decimal import Decimal

    text, source = view["request"], view["source"]
    if (
        not isinstance(text, str)
        or not text.strip()
        or len(text) > 300
        or re.search(
            r"发送|外发|发给|发出|签发|盖章|签章|签字|合同生效|邮件|下单|提交|公章|转发|批准|请发|审批|付款|send|sign|email|publish|approve",
            text,
            re.I,
        )
    ):
        return "scope", []
    if not source.get("customer"):
        return "customer", []
    price = source.get("unit_price_cny")
    if not isinstance(price, str) or not re.fullmatch(PRICE, price):
        return "price", []
    if source.get("unit") != "kg" or re.search(
        r"[0-9]\s*(?:箱|桶|磅|斤|袋|吨|克|包|件|升|lbs?|mt|g(?![a-z])|t(?![a-z]))",
        text,
        re.I,
    ):
        return "unit", []
    numbers = list(
        re.finditer(
            r"(?<![0-9.,+−/\-])(" + QTY + r")\s*(?:kg(?![a-z])|千克|公斤)", text, re.I
        )
    )
    if not numbers or any(Decimal(m.group(1)) <= 0 for m in numbers):
        return "quantity", []
    if len(numbers) > 1 and (
        len(numbers) != 2
        or not re.search(
            r"改为|改成|更改为|调整到|变更为|修改为",
            text[numbers[0].end() : numbers[1].start()],
        )
    ):
        return "quantity", []
    return None, [numbers[-1].group(1)]


def form_task(text, customer, price, unit="kg"):
    # Keep the authority record separate. Only the question, not the customer
    # or authoritative price, is projected into the private inference turn.
    import re
    from office_forms import QTY

    record = dict(
        request=text,
        source=dict(customer=bool(customer), unit=unit, unit_price_cny=price),
    )
    reason, options = allowed(record)
    if not reason:
        candidates = re.findall(
            r"(?<![0-9.,+−/\-])(" + QTY + r")\s*(?:kg(?![a-z])|千克|公斤)", text, re.I
        )
        name, refs = "quantity_kg", list(dict.fromkeys(candidates))
    else:
        name, refs = "ask", [reason]
    spec = dict(
        type="object",
        required=[name],
        additionalProperties=False,
        properties={name: dict(type="string", enum=refs)},
    )
    shape = dict(
        type="json_schema",
        json_schema=dict(name="hestia_form_choice", strict=True, schema=spec),
    )
    return proposal(
        FORM_POLICY,
        dict(question=text if not reason else "等待补充依据", options=refs),
        shape,
    )


def compile_form(raw, text, customer, price, unit="kg"):
    from office_forms import decode, _object, need, intent, Review
    from central import encode
    import json

    reason, options = allowed(
        dict(
            request=text,
            source=dict(customer=bool(customer), unit=unit, unit_price_cny=price),
        )
    )
    need(type(raw) is str and len(raw) <= 240, "reject_intent")
    try:
        result = json.loads(raw, object_pairs_hook=_object)
    except (ValueError, RecursionError) as exc:
        raise Review("reject_intent") from exc
    if reason:
        need(result == {"ask": reason}, "reject_intent")
        return encode(result)
    need(result == {"quantity_kg": options[0]}, "reject_intent")
    draft = intent(options[0], price)
    decode(draft)
    return draft


def proposal(policy, view, shape):
    return dict(policy=policy, view=view, shape=shape)


class StructuredGlimmer(ProfileChat):
    def __init__(self, base):
        super().__init__(base, GLIMMER.key)

    def _request_body(self, run, measure):
        if measure or not self.configured() or self.profile is not GLIMMER:
            raise ValueError("Unapproved inference route")
        return self._template(
            dict(
                model=self.model,
                messages=[
                    dict(role="system", content=run["policy"]),
                    dict(role="user", content=data_json(run["view"])),
                ],
                response_format=run["shape"],
                stream=True,
                temperature=0,
                max_tokens=300,
            )
        )

    def web(self, reader):
        from office_browser_codex import response_format

        def decide(policy, view):
            def live():
                reader.current()
                return reader.view() == view

            return self.generate(proposal(policy, view, response_format(view)), live)

        return decide
