from spendguard.domain_context_surface import install_domain_context_surface

install_domain_context_surface(globals(), {
    'ReceiptSectionUnavailable': 'spendguard.egress.receipt_unavailability:ReceiptSectionUnavailable',
    'RECEIPT_ERROR_DISPLAY_LENGTH': 'spendguard.egress.receipt_unavailability:RECEIPT_ERROR_DISPLAY_LENGTH',
    'receipt_error_display': 'spendguard.egress.receipt_unavailability:receipt_error_display',
    'redact': 'spendguard.egress.deid:redact',
})
