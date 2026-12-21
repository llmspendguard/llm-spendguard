# Retired successor routing inventory
- `generate/execution/adapters.py`: `call` resolves served IDs, lane-drop preflight, then dispatches to lane or metered API.
- `generate/execution/vendor_call.py`: `served_substitute` selects a lane-servable or vendor-servable replacement.
- `generate/execution/adapters.py`: `_resolve_lane_drop_preflight` handles known lane-unserved IDs and exact-model pins.
- `store/reference_data/model_catalog.json`: `gpt-5-nano` successor is `gpt-6-luna`, decided 2026-12-11; `model_catalog.py` also represents retirement aliases.
- `generate/execution/submit.py`: `guarded_submit` and `submit_chat_tasks` estimate, preflight and submit batches.
- `manage/routing/lane_balance.py` and `manage/routing/delegate_router.py`: delegate dispatches through adapters and reconstructs its result.
- Explicit model pins include `no_substitution` and measurement; `metered_only` also currently pins the requested model.
