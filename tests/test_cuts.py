"""Clips start and end on whole sentences, keep the payoff, and stop before the next segment.
Cases taken from real Foltyn clips that ended "Sorry about ‖ that." or ran into "Okay, so now for next task"."""
import unittest

from studio import director
from studio.editor.transcribe import Word


def words(spec):
    """'t:word' pairs, each word 0.3 s long."""
    out = []
    for item in spec.split():
        t, w = item.split(":", 1)
        out.append(Word(float(t), float(t) + 0.3, w.replace("_", " ")))
    return out


SPEECH = words("10.0:Excuse 10.4:me 10.8:sir. 12.0:Can 12.4:I 12.8:get 13.2:some 13.6:money? "
               "20.0:Sorry. 20.5:Sorry 20.9:about 21.3:that. "
               "24.0:Okay, 24.4:so 24.8:now 25.2:for 25.6:the 26.0:next 26.4:task")


class SnapTests(unittest.TestCase):
    def test_end_mid_sentence_runs_to_the_sentence_end(self):
        out = director.snap_segments([[12.0, 21.0]], SPEECH, 60)            # ended "Sorry about ‖ that."
        self.assertAlmostEqual(out[-1][1], 21.6 + 0.4, places=1)

    def test_start_mid_sentence_goes_back_to_the_sentence_start(self):
        out = director.snap_segments([[10.5, 14.5]], SPEECH, 60)            # started "‖ me sir."
        self.assertAlmostEqual(out[0][0], 10.0 - 0.25, places=2)

    def test_stops_before_the_next_segment_of_the_video(self):
        out = director.snap_segments([[12.0, 26.7]], SPEECH, 60, {"reaction_at": 20.5})
        self.assertLess(out[-1][1], 24.0)                                    # "Okay, so now for the next task" is out
        self.assertGreater(out[-1][1], 21.6)                                 # "Sorry about that." is in

    def test_snapping_twice_changes_nothing(self):
        tight = words("10.0:Sorry. 10.35:Sorry 10.7:about 11.05:that. 13.0:Wait 13.4:what")   # sentences 0.05 s apart
        for segs in ([[10.5, 13.2]], [[12.0, 21.0]], [[10.5, 14.5]]):
            once = director.snap_segments(segs, tight + SPEECH, 60)
            self.assertEqual(director.snap_segments(once, tight + SPEECH, 60), once)

    def test_long_run_on_sentence_does_not_jump_far_back(self):
        run_on = words(" ".join(f"{25 + i * 0.5:.1f}:word" for i in range(40)))  # 20 s with no pause or full stop
        out = director.snap_segments([[0.0, 43.1]], run_on, 60)
        self.assertGreater(out[-1][1], 42.5)                                  # not back to 25 s

    def test_a_bare_okay_is_still_the_reaction(self):
        # real case: "Okay, that was not a punch. That was a kick." IS the punchline
        speech = words("30.0:punch 30.4:them! 33.0:Okay, 33.4:that 33.8:was 34.2:not 34.6:a 35.0:punch. 36.0:That 36.4:was 36.8:a 37.2:kick.")
        out = director.snap_segments([[29.0, 37.6]], speech, 60, {"reaction_at": 31.0})
        self.assertGreater(out[-1][1], 37.4)

    def test_never_stretches_into_the_outro(self):
        speech = words("40.0:i'm 40.4:finding 40.8:these 41.2:two 41.6:people 42.0:in 42.4:the 42.8:next 43.2:video 43.6:so 44.0:subscribe")
        out = director.snap_segments([[30.0, 42.1]], speech, 60)
        self.assertLess(out[-1][1], 42.8)

    def test_a_new_topic_early_on_is_part_of_the_bit(self):
        # the director kept 15 s after an "Okay..." on purpose (the bit continues): don't cut it
        speech = SPEECH + words("30.0:still 30.4:asking 30.8:everyone 31.2:for 31.6:money. 38.0:Nobody 38.4:gave 38.8:me 39.2:anything.")
        out = director.snap_segments([[12.0, 39.6]], speech, 60, {"reaction_at": 20.5})
        self.assertGreater(out[-1][1], 39.4)

    def test_jump_cuts_never_cut_through_a_word(self):
        out = director.snap_segments([[10.0, 12.5], [20.6, 22.0]], SPEECH, 60)
        self.assertGreaterEqual(out[0][1], 12.7)                             # "I" (12.4-12.7) is kept whole
        self.assertLessEqual(out[1][0], 20.5)                                # "Sorry" (20.5-20.8) starts whole

    def test_cuts_in_pauses_stay_put(self):
        self.assertEqual(director.snap_segments([[11.5, 17.0]], SPEECH, 60), [[11.5, 17.0]])


class LengthTests(unittest.TestCase):
    def test_too_long_trims_the_setup_not_the_payoff(self):
        segs = director.clean_segments([{"from": 0, "to": 80}], 90, 15, 60, payoff=70)
        self.assertEqual(segs, [[20.0, 80.0]])                               # 20 s of setup gone, the end intact

    def test_setup_can_only_go_so_far(self):
        segs = director.clean_segments([{"from": 0, "to": 80}], 90, 15, 60, payoff=10)
        self.assertEqual(segs[0][0], 7.0)                                     # stops 3 s before the payoff...
        self.assertEqual(sum(b - a for a, b in segs), 60)                    # ...then the end gives way


if __name__ == "__main__":
    unittest.main()
