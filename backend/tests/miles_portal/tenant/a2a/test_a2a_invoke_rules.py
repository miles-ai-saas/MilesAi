from miles_portal.tenant.a2a.invoke import evaluate_rule_triggered_peers


class _Ref:
    def __init__(self, peer_id: str, keywords: list[str], enabled: bool = True):
        self.peer_id = peer_id
        self.enabled = enabled
        self.trigger_keywords = keywords
        self.peer = type("P", (), {"id": peer_id, "name": "ext"})()


def test_rule_keywords_match():
    refs = [_Ref("a", ["合作伙伴", "外部"])]
    hits = evaluate_rule_triggered_peers("请转合作伙伴处理", refs)
    assert len(hits) == 1

    hits2 = evaluate_rule_triggered_peers("普通问题", refs)
    assert len(hits2) == 0


def test_rule_skips_disabled_and_peerless_refs():
    refs = [_Ref("a", ["合作"], enabled=False), _Ref("b", ["合作"])]
    refs[1].peer = None
    assert evaluate_rule_triggered_peers("合作", refs) == []


def test_rule_tolerates_non_list_keywords():
    ref = _Ref("a", ["合作"])
    ref.trigger_keywords = "合作"
    assert evaluate_rule_triggered_peers("合作", [ref]) == []


def test_rule_ignores_empty_keyword_entries():
    ref = _Ref("a", ["", "合作"])
    assert len(evaluate_rule_triggered_peers("合作", [ref])) == 1


def test_policy_falls_back_on_unknown_value():
    from types import SimpleNamespace

    from miles_core.models.a2a.models import A2aInvokePolicy
    from miles_portal.tenant.a2a.invoke.rules import _policy

    agent = SimpleNamespace(config={"a2a_invoke_policy": "not-a-policy"})
    assert _policy(agent) is A2aInvokePolicy.RULES_THEN_PLAN
    # 非映射 config 也不能抛 AttributeError
    assert _policy(SimpleNamespace(config=None)) is A2aInvokePolicy.RULES_THEN_PLAN


def test_max_calls_clamps_dirty_config():
    from types import SimpleNamespace

    from miles_portal.tenant.a2a.invoke.rules import _max_calls

    assert _max_calls(SimpleNamespace(config={"max_a2a_calls_per_turn": "3"})) == 3
    assert _max_calls(SimpleNamespace(config={"max_a2a_calls_per_turn": "很多"})) == 2
    assert _max_calls(SimpleNamespace(config={"max_a2a_calls_per_turn": 999})) == 20
    assert _max_calls(SimpleNamespace(config={"max_a2a_calls_per_turn": -1})) == 0


def test_build_rule_plan_items_skips_peerless_refs():
    from miles_portal.tenant.a2a.invoke.rules import build_rule_plan_items

    refs = [_Ref("a", ["合作"]), _Ref("b", ["合作"])]
    refs[1].peer = None
    items = build_rule_plan_items(refs, "合作")
    assert [i["peer_id"] for i in items] == ["a"]
    assert items[0]["task"] == "合作"
    assert items[0]["trigger"] == "rule"
