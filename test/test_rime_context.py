from app.rime_context import contextual_candidate_order, normalize_rime_preedit


def test_normalizes_full_pinyin_preedit_without_guessing_non_code_text():
    assert normalize_rime_preedit("cuo bie") == "cuobie"
    assert normalize_rime_preedit("jiu shi") == "jiushi"
    assert normalize_rime_preedit("错 bie") == "bie"


def test_promotes_suffix_predicted_by_combined_rime_phrase():
    order = contextual_candidate_order(
        "错别",
        ["错别字", "错别", "错别致"],
        ["子", "自", "字", "资", "紫"],
    )
    assert order == (2, 0, 1, 3, 4)


def test_context_changes_the_promoted_candidate_instead_of_global_frequency():
    order = contextual_candidate_order(
        "孩",
        ["孩子", "海滋"],
        ["字", "子", "自", "资"],
    )
    assert order == (1, 0, 2, 3)


def test_keeps_original_order_without_an_exact_rime_suffix_candidate():
    assert contextual_candidate_order("未知", ["别的内容"], ["子", "字"]) == (0, 1)
    assert contextual_candidate_order("错别", ["错别字"], ["子", "自"]) == (0, 1)
