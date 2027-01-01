"""No-import regression for the author-view zero-page transition (#263)."""

import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace
import unittest


SOURCE = Path(__file__).resolve().parents[1] / "src/pixivvault_nicegui/ui/library_view.py"


def view_type():
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    view = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "LibraryView")
    method = next(node for node in view.body if isinstance(node, ast.AsyncFunctionDef)
                  and node.name == "_open_author_unknown")
    view.body = [method]

    class ViewerController:
        def open(self, identifier, index):
            self.opened.append((identifier, index))

    namespace = dict(asyncio=asyncio, ViewerController=ViewerController)
    exec(compile(tree.__class__(body=[view], type_ignores=[]), SOURCE, "exec"), namespace)
    return namespace["LibraryView"]


class AuthorTransitionTests(unittest.IsolatedAsyncioTestCase):
    async def transition(self, count, delta, *, stale=False):
        # Only opaque IDs and a numeric return value: no artwork or storage fixture.
        view = view_type()()
        source, target = object(), object()
        metadata = SimpleNamespace(work_id=target, page_count=count)
        provider = SimpleNamespace(prepare_artwork=lambda _: metadata)
        view._image_provider = provider
        view.state = object()
        view._viewer_state = SimpleNamespace(
            viewer_open=True, closed=False, selected_id=source, selected_page=0)
        view._open_serial = 6 if stale else 5
        view._viewer_active = True
        view.subview = "downloaded"
        view._viewer_focus_page = object()
        view.opened = []
        replaced, failed = [], []
        view._replace_author_viewer_work = replaced.append
        view._author_transition_failed = failed.append
        request = (provider, view.state, (source, 0), 5)
        target_page = SimpleNamespace(work=SimpleNamespace(work_id=target))
        view._author_transition = asyncio.create_task(view._open_author_unknown(target_page, delta, request))
        await view._author_transition
        self.assertIsNone(view._author_transition)
        self.assertIs(view._viewer_state.selected_id, source)
        return view.opened, replaced, failed, target, metadata

    async def test_zero_forward_reports_failure_without_mutation(self):
        opened, replaced, failed, _, _ = await self.transition(0, 1)
        self.assertEqual((opened, replaced), ([], []))
        self.assertEqual(len(failed), 1)
        self.assertIn("再試行", failed[0])

    async def test_zero_backwards_reports_failure_without_mutation(self):
        opened, replaced, failed, _, _ = await self.transition(0, -1)
        self.assertEqual((opened, replaced), ([], []))
        self.assertEqual(len(failed), 1)

    async def test_normal_forward_crossing_identifies_first_page(self):
        opened, replaced, failed, target, metadata = await self.transition(4, 1)
        self.assertEqual((opened, replaced, failed), ([(target, 0)], [metadata], []))

    async def test_normal_backwards_crossing_identifies_last_page(self):
        opened, replaced, failed, target, metadata = await self.transition(4, -1)
        self.assertEqual((opened, replaced, failed), ([(target, 3)], [metadata], []))

    async def test_late_zero_does_not_override_current_view(self):
        opened, replaced, failed, _, _ = await self.transition(0, 1, stale=True)
        self.assertEqual((opened, replaced, failed), ([], [], []))


if __name__ == "__main__":
    unittest.main(verbosity=2)
