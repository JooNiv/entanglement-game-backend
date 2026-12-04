import logging


def test_app_logging_is_configured():
    import src.logging_setup
    import src.lumi_session  # noqa: F401

    logger = logging.getLogger("src.lumi_session")
    assert not logger.disabled
    assert logger.getEffectiveLevel() <= logging.INFO
    assert src.logging_setup.handler in logging.getLogger().handlers


def test_app_entrypoint_imports_logging_setup():
    # src.logging_setup is only imported for its side effect, so linters may drop it from src.main
    import ast
    from pathlib import Path

    tree = ast.parse((Path(__file__).parents[1] / "src" / "main.py").read_text())
    imported = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    assert "src.logging_setup" in imported
