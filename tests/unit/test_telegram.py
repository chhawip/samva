from samva.channels.telegram import split_message, to_inbound


def update(text="hi", chat_type="private"):
    return {
        "update_id": 7,
        "message": {
            "text": text,
            "chat": {"id": 42, "type": chat_type},
            "from": {"id": 42, "first_name": "Chhawi"},
        },
    }


def test_private_text_message_is_translated():
    msg = to_inbound(update())
    assert (msg.message_key, msg.user_external_id, msg.chat_id, msg.text) == ("7", "42", "42", "hi")
    assert msg.display_name == "Chhawi"


def test_groups_and_non_text_are_ignored():
    assert to_inbound(update(chat_type="group")) is None
    assert to_inbound({"update_id": 8, "message": {"chat": {"type": "private"}}}) is None


def test_long_replies_are_split_on_line_boundaries():
    text = "\n".join(["x" * 30] * 10)
    chunks = split_message(text, limit=100)
    assert all(len(c) <= 100 for c in chunks)
    assert "".join(chunks).replace("\n", "") == text.replace("\n", "")
