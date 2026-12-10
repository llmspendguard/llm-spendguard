from spendguard.domain_context_surface import install_domain_context_surface

LANE_REPROBE_COMMAND = "spendguard lanes --reprobe"

install_domain_context_surface(globals(), {
    "apply_model_call_params": "spendguard.store.reference_data.models:apply_call_params",
    "canonical_model_id": "spendguard.store.reference_data.models:canonical_model_id",
    "model_record": "spendguard.store.reference_data.model_catalog:model_record",
    "UnboundedRequestCost": "spendguard.store.reference_data.request_billed_bound:UnboundedRequestCost",
    "strict_request_billed_bound": "spendguard.store.reference_data.request_billed_bound:strict_request_billed_bound",
    "realtime_cost": "spendguard.store.reference_data.pricing:realtime_cost",
    "lane_spec": "spendguard.store.reference_data.lane_registry:lane_spec",
    "all_lanes": "spendguard.store.reference_data.lane_registry:all_lanes",
    "resolve_lane_unserved_ids": "spendguard.store.reference_data.reference_data_accessors:resolve_lane_unserved_ids",
    "resolve_lane_unserved_mark_times": "spendguard.store.reference_data.reference_data_accessors:resolve_lane_unserved_mark_times",
    "resolve_merge_lane_observation": "spendguard.store.reference_data.reference_data_accessors:resolve_merge_lane_observation",
})
