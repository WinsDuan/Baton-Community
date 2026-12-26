"""Refusal and request ID helpers for the text-only chat client."""

METHOD = "item/fileChange/requestApproval"


def decline(request_id):
    return {"id": request_id, "result": {"decision": "decline"}}


def rpc_id(value):
    return ((type(value) is int and -(1 << 63) <= value < (1 << 63))
            or (type(value) is str and 0 < len(value) <= 128))
