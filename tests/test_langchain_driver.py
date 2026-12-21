from types import SimpleNamespace

import pytest

pytest.importorskip("langchain_deepseek")
from langchain_core.messages import AIMessage

from InputAnalysisAgent.langchain_driver import LangChainDriver


def test_planning_probe_and_invalid_submission_return_to_agent(tmp_path):
    class Model:
        def bind_tools(self, tools):
            assert {tool.name for tool in tools} >= {"inspect_environment", "submit"}
            return self

        def invoke(self, messages):
            if len(messages) == 2:
                name, args = "inspect_environment", {}
            elif len(messages) == 4:
                assert "unavailable" in messages[-1].content
                name, args = "submit", {"payload": {}}
            else:
                assert "error" in messages[-1].content
                raise StopIteration("received validation feedback")
            return AIMessage(content="", tool_calls=[{"id": str(len(messages)), "name": name, "args": args}])

    driver = LangChainDriver.__new__(LangChainDriver)
    driver.model = Model()
    runtime = SimpleNamespace(status=lambda root: {"state": {"completed_phases": []}})
    with pytest.raises(StopIteration, match="validation feedback"):
        driver.decide_stage(runtime, tmp_path, "submit_blueprint", "fixture", tmp_path / "decisions")
