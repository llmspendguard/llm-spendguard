from spendguard.domain_context_surface import install_domain_context_surface


install_domain_context_surface(globals(), {
    "lane_plan_economics": "spendguard.analyze.treasury.lane_economics:economics",
    "refresh_receipt_lane_value": "spendguard.analyze.treasury.receipt_lane_access:refresh_receipt_lane_value",
})
