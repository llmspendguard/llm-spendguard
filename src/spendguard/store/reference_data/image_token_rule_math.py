"""Evaluate the patch-based image token rule recorded in reference data."""

import math


def evaluate_image_tile_rule(rule, width, height):
    """Evaluate a tile rule, refusing dimensions outside its measured cap."""
    params = rule["parameters"]
    tile = params["tile_px"]
    values = (width, height, tile, params["fit_square"], params["short_side"], params["base"], params["per_tile"])
    if any(not isinstance(value, int) or isinstance(value, bool) for value in values):
        raise ValueError("image dimensions and tile parameters must be integers")
    if width <= 0 or height <= 0 or tile <= 0 or params["fit_square"] <= 0 or params["short_side"] <= 0 or params["base"] < 0 or params["per_tile"] < 0:
        raise ValueError("image dimensions and tile parameters must be valid")
    cap = rule.get("measured_cap")
    if cap is not None and math.ceil(width / tile) * math.ceil(height / tile) > cap:
        return None
    if rule["detail"] == "low":
        return params["base"]
    if max(width, height) > params["fit_square"]:
        scale = params["fit_square"] / max(width, height)
        width, height = width * scale, height * scale
    if min(width, height) > params["short_side"]:
        scale = params["short_side"] / min(width, height)
        width, height = math.floor(width * scale), math.floor(height * scale)
    return params["base"] + params["per_tile"] * math.ceil(width / tile) * math.ceil(height / tile)


def evaluate_image_patch_rule(rule, width, height):
    """Return a patch rule's tokens, or None outside its measured range."""
    params = rule["parameters"]
    patch = params["patch_px"]
    multiplier = params["multiplier"]
    per_image = params.get("per_image", 0)
    if width <= 0 or height <= 0 or patch <= 0 or multiplier <= 0 or per_image < 0:
        raise ValueError("image dimensions and rule parameters must be positive")
    raw_patches = math.ceil(width / patch) * math.ceil(height / patch)
    measured_cap = rule.get("measured_cap")
    if measured_cap is not None and raw_patches > measured_cap:
        return None
    max_edge = params.get("max_edge")
    if max_edge and max(width, height) > max_edge:
        scale = max_edge / max(width, height)
        width, height = max(1, round(width * scale)), max(1, round(height * scale))
    patches = math.ceil(width / patch) * math.ceil(height / patch)
    budget = params.get("patch_budget")
    if budget and patches > budget:
        scale = math.sqrt(budget * patch * patch / (width * height))
        width, height = width * scale, height * scale
        # The published alignment cannot represent a side below one patch.
        if min(width, height) < patch:
            return None
        scale = min(math.floor(width / patch) / (width / patch),
                    math.floor(height / patch) / (height / patch))
        width, height = math.floor(width * scale), math.floor(height * scale)
        patches = math.ceil(width / patch) * math.ceil(height / patch)
    max_patches = params.get("max_patches")
    if max_patches is not None and patches > max_patches:
        return None
    return math.ceil(patches * multiplier) + per_image
