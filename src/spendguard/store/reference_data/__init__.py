from spendguard.domain_context_surface import install_domain_context_surface

LANE_REPROBE_COMMAND = "spendguard lanes --reprobe"

install_domain_context_surface(globals(), {
    "image_token_rule_for_identity": "spendguard.store.reference_data.image_token_catalog:image_token_rule_for_identity",
    "NANO_USD_PER_USD": "spendguard.store.reference_data.money_scale:NANO_USD_PER_USD",
    "route_price_unknown_error": "spendguard.store.reference_data.pricing:PriceUnknownError",
    "route_catalog_cache": "spendguard.store.reference_data.catalog:CATALOG_CACHE",
    "route_catalog_lane_mark_times": "spendguard.store.reference_data.model_catalog:catalog_lane_mark_times",
    "route_live_model_ids": "spendguard.store.reference_data.catalog:live_model_ids",
    "route_model_price": "spendguard.store.reference_data.pricing:price",
    "route_lane_base": "spendguard.store.reference_data.lane_catalog:configured_base",
    "route_lanes": "spendguard.store.reference_data.lane_catalog:lanes",
    "route_lane_provider": "spendguard.store.reference_data.lane_catalog:lane_provider",
    "apply_model_call_params": "spendguard.store.reference_data.models:apply_call_params",
    "canonical_model_id": "spendguard.store.reference_data.models:canonical_model_id",
    "evaluate_image_patch_rule": "spendguard.store.reference_data.image_token_rule_math:evaluate_image_patch_rule",
    "evaluate_image_tile_rule": "spendguard.store.reference_data.image_token_rule_math:evaluate_image_tile_rule",
    "image_rule_model_facts": "spendguard.store.reference_data.models:facts",
    "model_record": "spendguard.store.reference_data.model_catalog:model_record",
    "price_for_date_from_record": "spendguard.store.reference_data.model_catalog:price_for_date_from_record",
    "UnboundedRequestCost": "spendguard.store.reference_data.request_billed_bound:UnboundedRequestCost",
    "strict_request_billed_bound": "spendguard.store.reference_data.request_billed_bound:strict_request_billed_bound",
    "realtime_cost": "spendguard.store.reference_data.pricing:realtime_cost",
    "batch_cost": "spendguard.store.reference_data.pricing:batch_cost",
    "lane_spec": "spendguard.store.reference_data.lane_registry:lane_spec",
    "all_lanes": "spendguard.store.reference_data.lane_registry:all_lanes",
    "resolve_lane_unserved_ids": "spendguard.store.reference_data.reference_data_accessors:resolve_lane_unserved_ids",
    "resolve_lane_unserved_mark_times": "spendguard.store.reference_data.reference_data_accessors:resolve_lane_unserved_mark_times",
    "resolve_merge_lane_observation": "spendguard.store.reference_data.reference_data_accessors:resolve_merge_lane_observation",
})
