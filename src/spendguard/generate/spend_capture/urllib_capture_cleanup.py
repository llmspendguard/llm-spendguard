"""Preserve response ownership when urllib capture refuses a call."""


def capture_urllib_with_refusal_cleanup(capture, is_deliberate_stop, fullurl, data, response):
    """Close responses that cannot be returned when a deliberate refusal propagates."""
    try:
        capture(fullurl, data, response)
    except BaseException as error:
        if not isinstance(error, Exception) or is_deliberate_stop(error):
            response.close()
            raise
