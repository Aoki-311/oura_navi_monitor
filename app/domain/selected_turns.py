"""Read the current branch of the production LCS answer-attempt contract."""

from __future__ import annotations


def _parent_changed(parent: dict, anchor: dict) -> bool:
    if not parent.get("acceptedAssistantMessageId"):
        return False
    return (
        (parent.get("acceptedVersion") or 0) != (anchor.get("accepted_version") or 0)
        or any(anchor.get(key) and anchor[key] != parent.get(field) for key, field in (
            ("user_message_id", "acceptedUserMessageId"),
            ("assistant_message_id", "acceptedAssistantMessageId"),
        ))
    )


def selected_message_ids(headers: list[dict], turns: dict[str, dict]) -> list[str]:
    """Mirror LCS turn selection before loading bodies, including mixed legacy conversations."""
    groups: dict[str, list[dict]] = {}
    by_id = {row["id"]: row for row in headers}
    for row in sorted(headers, key=lambda row: (str(row.get("timestamp") or ""), row["id"])):
        groups.setdefault(row.get("turnId") or "message:" + row["id"], []).append(row)

    choices = {}
    for sequence, (turn_id, rows) in enumerate(groups.items(), 1):
        users = [r["id"] for r in rows if r.get("role") == "user"]
        answers = [r["id"] for r in rows if r.get("role") == "assistant" and r.get("status") in (None, "done")]
        choice = dict(sequence=sequence, ids=[r["id"] for r in rows],
                      parentAnchor={"turn_id": rows[0].get("parentTurnId"), "accepted_version": 0})
        if len(rows) == 2 and len(users) == len(answers) == 1:
            choice.update(acceptedUserMessageId=users[0], acceptedAssistantMessageId=answers[0])
        choices[turn_id] = choice

    for turn_id, turn in turns.items():
        answer = turn.get("acceptedAssistantMessageId")
        expected = [(turn.get("latestUserMessageId"), "user")] if not answer else [
            (turn.get("acceptedUserMessageId"), "user"), (answer, "assistant")
        ]
        ids = [mid for mid, role in expected if mid in by_id and by_id[mid].get("turnId") == turn_id
               and by_id[mid].get("role") == role]
        choices[turn_id] = {**turn, "ids": ids if len(ids) == len(expected) else []}

    # Walk iteratively. A missing or never-accepted parent is not evidence of
    # an obsolete branch. Cache results for deep follow-up chains.
    validity: dict[str, bool] = {}
    def current(turn_id: str) -> bool:
        path = set()
        while turn_id not in path and turn_id not in validity:
            path.add(turn_id)
            anchor = choices[turn_id].get("parentAnchor") or {}
            parent = anchor.get("turn_id")
            if parent not in choices:
                break
            if _parent_changed(choices[parent], anchor):
                validity[turn_id] = False
                break
            turn_id = parent
        valid = validity.get(turn_id, True)
        validity.update(dict.fromkeys(path, valid))
        return valid

    ordered = sorted(choices, key=lambda key: (choices[key].get("sequence") or 0, key))
    return [mid for turn_id in ordered if current(turn_id) for mid in choices[turn_id]["ids"]]
