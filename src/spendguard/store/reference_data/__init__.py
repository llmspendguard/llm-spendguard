from spendguard.domain_context_surface import install_domain_context_surface

LANE_REPROBE_COMMAND = "spendguard lanes --reprobe"

install_domain_context_surface(globals(), {
    "lane_spec": "spendguard.store.reference_data.lane_registry:lane_spec",
    "all_lanes": "spendguard.store.reference_data.lane_registry:all_lanes",
    "resolve_lane_unserved_ids": "spendguard.store.reference_data.reference_data_accessors:resolve_lane_unserved_ids",
    "resolve_lane_unserved_mark_times": "spendguard.store.reference_data.reference_data_accessors:resolve_lane_unserved_mark_times",
    "resolve_merge_lane_observation": "spendguard.store.reference_data.reference_data_accessors:resolve_merge_lane_observation",
})
