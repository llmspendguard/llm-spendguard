from spendguard.domain_context_surface import install_domain_context_surface


install_domain_context_surface(globals(), {
    "refresh_receipt_lane_value": "spendguard.analyze.treasury.receipt_lane_access:refresh_receipt_lane_value",
})
