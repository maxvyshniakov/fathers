"""The details panel scrolls as one document and retains terminal links."""
from __future__ import annotations

import datetime
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any
import unittest
from unittest import mock

from helpers import mouse
import view as _view

from godfather.adapters import lanefather as _lanefather
from godfather.layout import Rect

view = _view.current()


def example() -> tuple[dict[str, Any], datetime.datetime]:
    now = datetime.datetime.now(datetime.UTC)
    item: dict[str, Any] = dict(key=(123, 'now'), label='compiler', kind='held', count=1, pid=123,
        style='h0', cpu=20, rss=1024, procs=20, granted=now, since=now, queue='', cmd='build', meta='',
        tree=[(1000 + i, 0, 1024, f'worker-{i:02}') for i in range(20)])
    return dict(holders=[item], waiters=[], cores=12, slots=6), now


class DetailsTests(unittest.TestCase):
    def test_a_waiting_request_lists_each_reason_the_machine_holds_it(self) -> None:
        """fathers#206: memory, the memory budget and CPU load each a `blocked` row beside running leases."""
        model, now = example()
        held = model["holders"][0]
        waiting = dict(held, key=(124, 'now'), label='waiter', kind='waiting', pid=124, granted=None, tree=[])
        load = "CPU load 25.0: 22.0 unleased is at or above 12 cores"
        budget = "expected memory 60000 MB exceeds 55706 MB"
        model.update(waiters=[waiting], free=5, used=1, memory_block=None, load_block=load, memory_budget_block=budget,
                     admission=0, start=None, limit=600.0, order="window", overtake_window=600)
        canvas = view.Canvas(100, 30)
        view.draw_detail(canvas, Rect(0, 0, 30, 100), model, 1, '/project', now)
        lines = [line for line in canvas.render(False).splitlines() if "blocked" in line]
        self.assertEqual(2, len(lines), lines)
        self.assertIn("expected memory 60000 MB", lines[0])
        self.assertIn("CPU load 25.0", lines[1])
        del model["load_block"], model["memory_budget_block"]  # an older Slotfather's model
        canvas = view.Canvas(100, 30)
        view.draw_detail(canvas, Rect(0, 0, 30, 100), model, 1, '/project', now)
        self.assertNotIn("blocked", canvas.render(False))

    def test_the_title_follows_the_selection_lease_while_it_holds_slots_request_while_it_waits(self) -> None:
        model, now = example()
        held = model["holders"][0]
        waiting = dict(held, key=(124, 'now'), label='waiter', kind='waiting', pid=124, granted=None, tree=[])
        yielded = dict(waiting, key=(125, 'now'), label='yielded', pid=125, yields=1)
        model.update(
            waiters=[waiting, yielded], free=0, used=1, memory_block=None, admission=0, start=None, limit=600.0,
            order="backfill",
        )
        titles: list[str] = []
        for selected in range(3):
            canvas = view.Canvas(80, 12)
            view.draw_detail(canvas, Rect(0, 0, 12, 80), model, selected, '/project', now)
            first = canvas.render(False).splitlines()[0]
            titles.append(
                'LEASE DETAILS' if 'LEASE DETAILS' in first
                else 'REQUEST DETAILS' if 'REQUEST DETAILS' in first
                else first
            )
        self.assertEqual(['LEASE DETAILS', 'REQUEST DETAILS', 'REQUEST DETAILS'], titles)
        canvas = view.Canvas(80, 12)
        view.draw_detail(canvas, Rect(0, 0, 12, 80), dict(model, holders=[], waiters=[]), 0, None, now)
        self.assertIn('REQUEST DETAILS', canvas.render(False).splitlines()[0], "nothing selected")

    def test_wheel_anywhere_in_details_scrolls_the_whole_document(self) -> None:
        model, now = example()
        scroll: dict[str, int] = {}
        def draw() -> Any:
            canvas = view.Canvas(80, 12)
            canvas.scroll = scroll
            view.draw_detail(canvas, Rect(0, 0, 12, 80), model, 0, '/project', now)
            return canvas
        canvas = draw()
        self.assertIn('compiler', canvas.render(False))
        self.assertNotIn('processes', canvas.tables)
        mouse(canvas, ('mouse', 65, 25, 3, True), scroll, 0, model)
        canvas = draw()
        self.assertNotIn('compiler', canvas.render(False))
        self.assertNotIn('above', canvas.render(False), 'the scrollbar shows overflow, no row counts')
        for _ in range(20):
            mouse(canvas, ('mouse', 65, 25, 3, True), scroll, 0, model)
            canvas = draw()
        self.assertIn('worker-19', canvas.render(False))
        self.assertNotIn('more', canvas.render(False))
        self.assertIn('LEASE DETAILS', canvas.render(False).splitlines()[0])
        mouse(canvas, ('mouse', 64, 25, 3, True), scroll, 0, model)
        self.assertLess(scroll['details'], canvas.tables['details']['offset'])

    def test_lane_context_has_a_scrolling_ticket_link_and_no_escape_in_plain_text(self) -> None:
        model, now = example()
        model['holders'][0]['lane'] = dict(id='architecture', project='project', status='active',
            branch='lane/architecture', base='dev', claims=['src/**'], after=[],
            ticket=dict(number='42', url='https://github.com/example/project/issues/42'),
            checks=dict(status='green', current=True), review=dict(status='not started', findings=0, unresolved=0))
        model['holders'][0]['context'] = dict(lane='architecture', phase='check')
        canvas = view.Canvas(100, 80)
        view.draw_detail(canvas, Rect(0, 0, 80, 100), model, 0, '/project', now)
        plain = canvas.render(False)
        self.assertNotIn('LANE', plain)
        self.assertRegex(plain, r'lane\s+architecture')
        self.assertRegex(plain, r'phase\s+check')
        self.assertIn('lane/architecture', plain)
        self.assertNotIn('\x1b', plain)
        self.assertIn('\x1b]8;;https://github.com/example/project/issues/42\x1b\\', canvas.render(True))
        self.assertIn('#42\x1b]8;;\x1b\\', canvas.render(True))
        canvas.scroll = {'details': 20}
        short = view.Canvas(100, 12)
        short.scroll = canvas.scroll
        view.draw_detail(short, Rect(0, 0, 12, 100), model, 0, '/project', now)
        self.assertNotIn('https://github.com', short.render(True), 'off-screen links must not leak onto other rows')

    def test_context_query_uses_explicit_identity_and_caches_the_read_only_response(self) -> None:
        model, _ = example()
        item = model['holders'][0]
        item['context'] = {'lane': 'compiler', 'lanefather.state': '/project/state'}
        # Hermetic: an empty cache, no fixture mode, and PATH only the fake's folder, so a lanefather installed on
        # this machine cannot answer once the fake is gone (CI run 43841660797 failed where ~/.local/bin hid it).
        _lanefather._DEFAULT_CACHE.clear()  # pyright: ignore[reportPrivateUsage]
        self.addCleanup(_lanefather._DEFAULT_CACHE.clear)  # pyright: ignore[reportPrivateUsage]
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ):
            os.environ.pop('GODFATHER_FIXTURES', None)
            command = Path(tmp) / 'lanefather'
            calls = Path(tmp) / 'calls'
            command.write_text('#!' + sys.executable + '\nimport json,sys\n'
                + 'from pathlib import Path\n'
                + 'Path(' + repr(str(calls)) + ').write_text(json.dumps(sys.argv[1:]))\n'
                + 'print(json.dumps({"version":1,"id":"compiler","project":"source-project","status":"active"}))\n')
            command.chmod(0o755)
            shows = {'v': 1, 'dashboard': {'v': 1, 'show': {'versions': [1]}}}  # fathers#85: show is advertised
            with mock.patch.dict(os.environ, {'PATH': tmp}):
                view.enrich_details(item, shows)
                self.assertEqual('source-project', item['lane']['project'])
                self.assertEqual(
                    ['show', 'compiler', '--state-dir', '/project/state', '--json'],
                    json.loads(calls.read_text()),
                )
                command.unlink()
                view.enrich_details(item, shows)
                self.assertEqual(
                    'source-project', item['lane']['project'], 'unchanged identity should reuse the cached response',
                )
            item['context'] = {'lane': 'compiler', 'lanefather.state': '/another-project/state'}
            with mock.patch.dict(os.environ, {'PATH': '/does-not-exist'}):
                view.enrich_details(item)
            self.assertIn('error', item['lane'], 'another project must not inherit the cached lane')

    def test_ticket_urls_cannot_inject_terminal_control_sequences(self) -> None:
        canvas = view.Canvas(40, 3)
        canvas.hyperlink(0, 0, '#42', 'https://github.com/project/issues/42\x1b]52;clipboard', 20)
        self.assertNotIn('\x1b]8;', canvas.render(True))
        self.assertNotIn('clipboard', canvas.render(True))
        canvas.hyperlink(1, 0, '#42', 'javascript:alert(1)', 20)
        self.assertNotIn('javascript:', canvas.render(True))

    def test_worktree_is_a_muted_folder_link_before_command(self) -> None:
        model, now = example()
        folder = '/tmp/Project #1/' + 'long-directory-' * 4 + '/agent worktree'
        model['holders'][0]['lane'] = dict(id='compiler', worktree=folder)
        model['holders'][0]['context'] = dict(lane='compiler')
        canvas = view.Canvas(64, 80)
        view.draw_detail(canvas, Rect(0, 0, 80, 64), model, 0, '/project', now)
        plain = canvas.render(False)
        self.assertLess(plain.index('worktree'), plain.index('command'))
        url = Path(folder).as_uri()
        self.assertIn('%20', url)
        self.assertIn('%23', url)
        self.assertIn('\x1b]8;;' + url + '\x1b\\', canvas.render(True))
        self.assertNotIn('file://', plain)
        linked = [(row, column) for (row, column), target in canvas.links.items() if target == url]
        self.assertGreater(len({row for row, _ in linked}), 1, 'wrapped path lines remain linked')
        self.assertTrue(all(canvas.cells[row][column][1] == 'dim' for row, column in linked))
        self.assertFalse(view.safe_link('file://another-host/private/path'))

    def test_known_context_is_structured_and_only_custom_fields_remain_in_meta(self) -> None:
        model, now = example()
        item = model['holders'][0]
        item['priority'] = 'interactive'
        item['ticket'] = '99'
        item['context'] = dict(lane='compiler', ticket='42', phase='check', kind='verify',
            session='session-a', check='syntax', sha='abc123', on='base', model='test-model',
            **{'class': 'batch', 'lanefather.state': '/private/state'})
        item['meta'] = 'class=batch,kind=verify,model=test-model'
        item['lane'] = dict(id='compiler', status='active', project='project', repository='https://github.com/example/project',
            ticket=dict(number='42', url='https://github.com/example/project/issues/42'),
            checks=dict(status='green', current=True), review=dict(status='not started'))
        canvas = view.Canvas(110, 80)
        view.draw_detail(canvas, Rect(0, 0, 80, 110), model, 0, '/project', now)
        text = canvas.render(False)
        for label, value in [('priority', '⚡ interactive'), ('ticket', '#99'), ('phase', 'check'),
                             ('kind', 'verify'), ('revision', 'abc123'), ('run on', 'base'),
                             ('session', 'session-a'), ('stage', 'active'), ('receipt', 'green · current')]:
            self.assertRegex(text, label + r'\s+' + value)
        meta = next(line for line in text.splitlines() if 'meta ' in line)
        self.assertIn('model=test-model', meta)
        self.assertNotIn('class=', meta)
        self.assertNotIn('kind=', meta)
        self.assertNotIn('/private/state', text)
        self.assertIn('https://github.com/example/project/issues/99', canvas.render(True))
        self.assertNotIn('https://github.com/example/project/issues/42', canvas.render(True))


if __name__ == '__main__':
    unittest.main()
