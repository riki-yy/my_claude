"""Send the same synthetic history before and after recovery to the configured API."""

import json
import sys
from pathlib import Path

from anthropic import APIError, APIStatusError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import agent


def main():
    agent.configure_model()
    client = agent.client.with_options(max_retries=0, timeout=60)
    messages = [
        {"role": "user", "content": "Read test.py. If the tool result reports an unknown outcome, acknowledge it in one short Chinese sentence without calling any more tools."},
        {"role": "assistant", "content": [{
            "type": "tool_use", "id": "toolu_test_001", "name": "read_file",
            "input": {"path": "test.py"},
        }]},
    ]
    tools = [tool for tool in agent.TOOLS if tool["name"] == "read_file"]
    repaired = agent.recover_missing_tool_results(messages)
    agent.validate_llm_message_protocol(repaired)
    print(json.dumps({"model": agent.MODEL, "endpoint": str(client.base_url),
                      "added_result": repaired[-1]["content"][0]}, ensure_ascii=False), flush=True)

    for label, history in (("before", messages), ("after", repaired)):
        record = {"case": label}
        try:
            raw = client.messages.with_raw_response.create(
                model=agent.MODEL, messages=history, tools=tools, max_tokens=1024,
            )
            result = raw.parse()
            record.update(
                status=raw.status_code, request_id=result._request_id, message_id=result.id,
                stop_reason=result.stop_reason,
                text=agent._text_from(result.content),
                tool_calls=[block.name for block in result.content if block.type == "tool_use"],
            )
        except APIStatusError as exc:
            record.update(status=exc.status_code, request_id=exc.request_id,
                          error_type=type(exc).__name__, message=agent.redact(str(exc)))
        except APIError as exc:
            record.update(error_type=type(exc).__name__, message=agent.redact(str(exc)))
        print(json.dumps(record, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
