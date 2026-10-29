import logging


def test_app_logging_survives_qaas_import():
    # iqm-pulla reconfigures logging on import; src.logging_setup must neutralise that
    import src.logging_setup  # noqa: F401
    import src.vlq_session  # noqa: F401
    import qaas.client  # noqa: F401

    logger = logging.getLogger("src.vlq_session")
    assert not logger.disabled
    assert logger.getEffectiveLevel() <= logging.INFO
    assert src.logging_setup.handler in logging.getLogger().handlers
