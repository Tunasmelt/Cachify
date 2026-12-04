import pytest


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--anthropic-live",
        action="store_true",
        default=False,
        help="run integration tests against live Anthropic services",
    )
    parser.addoption(
        "--embed-live",
        action="store_true",
        default=False,
        help="run tests that download and run the real local embedding model (~70 MB)",
    )
    parser.addoption(
        "--qdrant-live",
        action="store_true",
        default=False,
        help="run tests that create, use and drop a temporary collection on Qdrant Cloud",
    )
    parser.addoption(
        "--gemini-live",
        action="store_true",
        default=False,
        help="run tests that send small paid requests to the live Gemini API",
    )
    parser.addoption(
        "--postgres",
        action="store_true",
        default=False,
        help="run tests against the throwaway Postgres database in PCG_TEST_POSTGRES_URL",
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    skip_integration = pytest.mark.skip(reason="requires --anthropic-live")
    skip_embed = pytest.mark.skip(reason="requires --embed-live")
    skip_qdrant = pytest.mark.skip(reason="requires --qdrant-live")
    skip_gemini = pytest.mark.skip(reason="requires --gemini-live")
    skip_postgres = pytest.mark.skip(reason="requires --postgres")
    for item in items:
        if "integration" in item.keywords and not config.getoption("--anthropic-live"):
            item.add_marker(skip_integration)
        if "embed_live" in item.keywords and not config.getoption("--embed-live"):
            item.add_marker(skip_embed)
        if "qdrant_live" in item.keywords and not config.getoption("--qdrant-live"):
            item.add_marker(skip_qdrant)
        if "gemini_live" in item.keywords and not config.getoption("--gemini-live"):
            item.add_marker(skip_gemini)
        if "postgres" in item.keywords and not config.getoption("--postgres"):
            item.add_marker(skip_postgres)
