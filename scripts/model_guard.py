"""Background agy hooks. Supply the request once and permit only schema completion."""
import json
from pathlib import Path
import sys
from uuid import UUID


def guard(action, root, event):
    conversation_id = str(UUID(event["conversationId"]))
    injected = root / "injected"
    if action == "tool":
        tool = event.get("toolCall")
        if isinstance(tool, dict) and tool.get("name") == "finish":
            if injected.read_text(encoding="ascii") == conversation_id:
                (root / "finished").write_text(conversation_id, encoding="ascii")
                return {"decision": "allow"}
        return {"decision": "deny", "reason": "Only schema completion is available"}

    if injected.exists():
        if injected.read_text(encoding="ascii") == conversation_id:
            return {}
        return {"terminationBehavior": "terminate"}
    request = root / "request.json"
    steps = json.loads(request.read_text(encoding="utf-8"))
    request.unlink()
    injected.write_text(conversation_id, encoding="ascii")
    return {"injectSteps": steps}


def main():
    action = sys.argv[1]
    try:
        outcome = guard(action, Path(sys.argv[2]), json.load(sys.stdin))
    except (KeyError, OSError, TypeError, ValueError, AttributeError):
        outcome = {"decision": "deny"} if action == "tool" else {"terminationBehavior": "terminate"}
    print(json.dumps(outcome, ensure_ascii=True))


if __name__ == "__main__":
    main()
