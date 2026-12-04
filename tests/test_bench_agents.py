"""The agent savings harness (M6.4, docs/SAVINGS.md): its tool sandbox and its two variants.

The live run itself (``python -m bench.agents``) needs ``PCG_GEMINI_API_KEY`` and is not run here.
"""

from bench import agents


def test_tools_read_only_tracked_public_files() -> None:
    files = agents.tracked_files()
    assert "src/pcg/gateway.py" in files and "README.md" in files
    assert not [path for path in files if ".env" in path or path.startswith(".")]
    assert agents.run_tool("read_file", {"path": ".env"}, files) == "not a readable file"
    assert agents.run_tool("read_file", {"path": "../README.md"}, files) == "not a readable file"
    assert agents.run_tool("read_file", {"path": "CLAUDE.md"}, files) == "not a readable file"
    text = agents.run_tool("read_file", {"path": "src/pcg/gateway.py"}, files)
    assert 0 < len(text) <= agents.READ_LIMIT
    assert "src/pcg/eligibility.py" in agents.run_tool("list_files", {"prefix": "src/pcg/"}, files)
    found = agents.run_tool("search", {"text": "def request_ineligible"}, files)
    assert found.startswith("src/pcg/eligibility.py:")


def test_naive_agent_varies_its_prefix_and_fixed_agent_does_not() -> None:
    contents = [{"role": "user", "parts": [{"text": "q"}]}]
    naive = [agents.coding_body(contents, "DOCS", True, call) for call in range(3)]
    fixed = [agents.coding_body(contents, "DOCS", False, call) for call in range(3)]
    assert all(body == fixed[0] for body in fixed)
    assert naive[0]["systemInstruction"]["parts"][0]["text"].startswith("Current time: ")
    orders = [[tool["name"] for tool in body["tools"][0]["functionDeclarations"]] for body in naive]
    assert len({tuple(order) for order in orders}) == 3
    assert all(sorted(order) == sorted(orders[0]) for order in orders)
    assert fixed[0]["systemInstruction"]["parts"][0]["text"].endswith("DOCS")
