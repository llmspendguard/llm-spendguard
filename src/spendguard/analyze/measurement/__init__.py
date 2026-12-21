from spendguard.domain_context_surface import install_domain_context_surface

install_domain_context_surface(globals(), {
    'launchd_receipt_health': 'spendguard.analyze.measurement.reliability:launchd_receipt_health',
    'health_reds': 'spendguard.analyze.measurement.reliability:health_reds',
    'derive_health_outcome': 'spendguard.analyze.measurement.reliability:derive_health_outcome',
    'LANE_HEALTH_FRESHNESS_HOURS': 'spendguard.analyze.measurement.reliability:LANE_HEALTH_FRESHNESS_HOURS',
    'item_id': 'spendguard.analyze.measurement.measurement:item_id',
    'record_decision': 'spendguard.analyze.measurement.guard:record_decision',
    'observed_lane_models': 'spendguard.analyze.measurement.lane_servability:observed_lane_models',
    'audit_merge_lane_marks': 'spendguard.analyze.measurement.lane_servability:audit_merge_lane_marks',
    'route_offline_served_check': 'spendguard.analyze.measurement.model_route_report:_route_served_check',
    'route_offline_price_check': 'spendguard.analyze.measurement.model_route_report:_route_price_check',
    'route_preflight_note': 'spendguard.analyze.measurement.model_route_report:_preflight_note',
    'retired_successor_disclosure': 'spendguard.analyze.measurement.model_route_report:retired_successor_disclosure',
    'format_retired_successor_line': 'spendguard.analyze.measurement.model_route_report:format_retired_successor_line',
})
