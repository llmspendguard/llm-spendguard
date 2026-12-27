from spendguard.domain_context_surface import install_domain_context_surface

install_domain_context_surface(globals(), {
    "count_text_tokens": "spendguard.analyze.cost_estimation.provider_tokens:count_text",
    "provider_char_ratio": "spendguard.analyze.cost_estimation.provider_tokens:_char_ratio",
    "smallest_tokenizer_count": "spendguard.analyze.cost_estimation.provider_tokens:smallest_tokenizer_count",
    "expected_output_tokens": "spendguard.analyze.cost_estimation.expected_output:expect",
    "ImageTokenRuleMissing": "spendguard.analyze.cost_estimation.content_tokens:ImageTokenRuleMissing",
    "stop_or_locked": "spendguard.analyze.cost_estimation.provider_tokens:_stop_or_locked",
})
