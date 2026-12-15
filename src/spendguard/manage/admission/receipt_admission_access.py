"""Call-time access to receipt inputs owned by this context."""


def receipt_flow_project():
    from . import admission_accessors
    return admission_accessors.resolve__project()


def receipt_flow_spent_total():
    from . import admission_accessors
    return admission_accessors.resolve_spent_all_time()


