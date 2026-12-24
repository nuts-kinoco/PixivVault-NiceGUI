import asyncio
from types import SimpleNamespace

from pixivvault_nicegui.ui.learning_view import LearningView


def test_tagger_rerank_keeps_the_visible_card_first():
    cards = tuple(SimpleNamespace(work_id=str(n), author_id='a%d' % n) for n in range(4))
    seen = []

    class State:
        closed = saving = False
        generation = 1
        index = 1
        artworks = cards

        def _invalidate(self):
            self.generation += 1

    async def rank_pending(work_ids, authors):
        seen.append((work_ids, authors))
        return tuple(reversed(work_ids)), {}

    view = SimpleNamespace(
        state=State(), services=SimpleNamespace(closing=False), _tagger_rank_epoch=1,
        _refill_merge_revision=0, _discovery_frames={}, refresh=lambda: None,
        discovery=SimpleNamespace(rank_pending=rank_pending))
    asyncio.run(LearningView._rerank_tagger_order(view, 1))
    assert [a.work_id for a in view.state.artworks] == ['0', '1', '3', '2']
    assert seen == [(('2', '3'), ('a0', 'a1'))]
