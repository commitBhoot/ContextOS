from contextos.classify.extract import _error_title
from contextos.ingest.origin import classify_user_text


def test_relayed_agent_message_is_not_a_human_prompt():
    origin, _ = classify_user_text("Another Claude session sent a message:\n<agent-message from=\"a1\">done")
    assert origin == "agent_message"


def test_error_title_skips_bare_exit_code():
    assert _error_title("Exit code 1\nModuleNotFoundError: no module named x") == "ModuleNotFoundError: no module named x"
    assert _error_title("Exit code 1") == "tool error"
