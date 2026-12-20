from spendguard.domain_context_surface import install_domain_context_surface

install_domain_context_surface(globals(), {
    "FanAdmissionClock": "spendguard.manage.routing.lane_fan_coordination:FanAdmissionClock",
    "TaskDeadlines": "spendguard.manage.routing.lane_fan_coordination:TaskDeadlines",
    "settlement_backlog_health": "spendguard.manage.routing.lane_balance:settlement_backlog_health",
})
