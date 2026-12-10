from nicegui import core


_original_state = None


def test_script_state_can_change_within_test():
    global _original_state
    _original_state = (core.script_mode, core.script_client)
    core.script_mode = not core.script_mode
    core.script_client = object()


def test_script_state_is_restored_for_next_test():
    assert _original_state is not None
    assert core.script_mode is _original_state[0]
    assert core.script_client is _original_state[1]
