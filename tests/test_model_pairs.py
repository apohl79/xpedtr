from xpedtr.acp import split_model_value


def test_split_model_value_reads_provider_pairs_and_plain_slugs():
    assert split_model_value('["openai","gpt-6.2-astra"]') == ("openai", "gpt-6.2-astra")
    assert split_model_value("claude-sonnet-5-5") == (None, "claude-sonnet-5-5")
    assert split_model_value('["only-one"]') == (None, '["only-one"]')
    assert split_model_value(None) == (None, None)
