"""A forked board CLI turn shows in the root session even when the fork copied only a compacted tail."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from tatai.hosts.claude.transcript import _fork_splice_start

FORKED_AT = 1796002633.0  # 2026-11-30T01:37:13Z


def item(stamp, text=''):
    return {'role': 'user', 'text': text, 'timestamp': stamp}


class ForkSpliceTests(unittest.TestCase):
    def seg(self, **values):
        return {'mode': 'fork', 'fork_msg_count': 409, 'created_at': FORKED_AT, **values}

    def test_compacted_fork_starts_at_the_first_turn_written_after_the_fork(self):
        # The root had 409 items, but after a compaction the fork copied only 51 of them.
        child = [item('2026-11-17T07:31:07.217Z')] * 51 + [item('2026-11-30T01:37:13.981Z', '新的追问'),
                                                           item('2026-11-30T01:37:18.976Z')]
        self.assertEqual(_fork_splice_start(child, self.seg()), 51)

    def test_full_history_fork_matches_the_root_count(self):
        child = [item('2026-11-29T00:00:00Z')] * 409 + [item('2026-11-30T01:37:14Z')]
        self.assertEqual(_fork_splice_start(child, self.seg()), 409)

    def test_compacted_fork_with_more_new_turns_than_the_gap_still_starts_at_its_own_turns(self):
        child = [item('2026-11-17T07:31:07Z')] * 51 + [item('2026-11-30T01:37:14Z')] * 400
        self.assertEqual(_fork_splice_start(child, self.seg()), 51)

    def test_no_new_turn_yet_shows_nothing_from_the_copy(self):
        child = [item('2026-11-17T07:31:07Z')] * 5
        self.assertEqual(_fork_splice_start(child, self.seg()), 5)

    def test_other_segments_keep_their_recorded_offset(self):
        child = [item('2026-11-30T01:40:00Z')] * 10
        self.assertEqual(_fork_splice_start(child, self.seg(mode='handoff_delta', fork_msg_count=7)), 7)
        self.assertEqual(_fork_splice_start(child, self.seg(created_at=None, fork_msg_count=3)), 3)


if __name__ == '__main__':
    unittest.main()
