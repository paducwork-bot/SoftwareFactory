"""Resource scoring shared by the scanner, enrichment CLI, and dashboard."""


def compute_combined_score(r: dict) -> float | None:
    auto_score = r.get("auto_metrics", {}).get("auto_score")
    ae_score = r.get("auto_experience", {}).get("experience_score")
    man_score = r.get("experience", {}).get("experience_score")

    if man_score is not None and ae_score is not None:
        exp_layer = round(man_score * 0.55 + ae_score * 0.45, 1)
    elif man_score is not None:
        exp_layer = man_score
    elif ae_score is not None:
        exp_layer = ae_score
    else:
        exp_layer = None

    if auto_score is not None and exp_layer is not None:
        return round(auto_score * 0.4 + exp_layer * 0.6, 1)
    if exp_layer is not None:
        return round(exp_layer, 1)
    return None
