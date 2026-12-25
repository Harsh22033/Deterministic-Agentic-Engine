"""Pure session-state transitions used by the Streamlit request flow."""


def begin_request(state, request_id, query):
    """Invalidate any visible result before a request starts."""
    state["active_request_id"] = request_id
    state["current_response"] = None
    state["current_error"] = None
    state["current_query"] = query
    state["processing"] = True


def finish_request(state, request_id, *, response=None, error=None):
    """Commit only the response belonging to the currently active request."""
    if state.get("active_request_id") != request_id:
        return False
    state["processing"] = False
    state["active_request_id"] = None
    if error is not None:
        state["current_error"] = str(error)
        state["current_response"] = None
    else:
        state["current_error"] = None
        state["current_response"] = response
    item = {
        "request_id": request_id,
        "query": state.get("current_query", ""),
        "response": response if error is None else None,
        "error": str(error) if error is not None else None,
    }
    history = state.setdefault("local_execution_history", [])
    history[:] = [row for row in history if row.get("request_id") != request_id]
    history.insert(0, item)
    return True


def clear_chat(state):
    """Clear the visible chat without deleting execution history."""
    state["current_response"] = None
    state["current_error"] = None
    state["current_query"] = ""
    state["processing"] = False
    state["active_request_id"] = None
