from nicegui import Client, ui
from nicegui.element import Element
from types import SimpleNamespace
import pytest

from pixivvault_nicegui.ui.request_status_view import RequestStatusView
from pixivvault_nicegui.ui.job_views import QueueView


def test_request_idle_poll_does_not_update_elements(monkeypatch):
    class Policy:
        def progress_snapshot(self):
            return []

    client = Client(ui.page('/_d4_request_idle'))
    try:
        with client:
            view = RequestStatusView(Policy())
            try:
                updates = []
                original = Element.update

                def record_update(element):
                    updates.append(element)
                    return original(element)

                monkeypatch.setattr(Element, 'update', record_update)
                view.refresh()
                view.refresh()
                assert updates == []
            finally:
                view.close()
    finally:
        client.delete()


def test_unchanged_stop_is_not_announced_again(monkeypatch):
    class Policy:
        def progress_snapshot(self):
            return [dict(phase='stopped', attempt=1, limit=1, status=403,
                         stop_cause='durable_gate', notice_id='stop', gate_owners=('shared',))]

    client = Client(ui.page('/_d4_request_stop_idle'))
    try:
        with client:
            view = RequestStatusView(Policy(), compact=True)
            try:
                updates = []
                original = Element.update

                def record_update(element):
                    updates.append(element)
                    return original(element)

                monkeypatch.setattr(Element, 'update', record_update)
                view.refresh()
                view.refresh()
                assert updates == []
            finally:
                view.close()
    finally:
        client.delete()


@pytest.mark.parametrize('failed_only', [False, True])
def test_queue_idle_poll_does_not_update_elements(monkeypatch, failed_only):
    class Jobs:
        faulted = False

        def snapshot(self):
            return ()

    client = Client(ui.page('/_d4_queue_idle'))
    try:
        with client:
            view = QueueView(SimpleNamespace(jobs=Jobs(), artworks=(), queue_log=None), failed_only=failed_only)
            try:
                updates = []
                original = Element.update

                def record_update(element):
                    updates.append(element)
                    return original(element)

                monkeypatch.setattr(Element, 'update', record_update)
                view.refresh()
                assert updates == []
            finally:
                view.close()
    finally:
        client.delete()
