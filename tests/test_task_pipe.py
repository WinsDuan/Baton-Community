import os
import unittest

from scripts.task_pipe_probe import measure


@unittest.skipUnless(os.name == "nt", "This probe fills the Windows anonymous pipe used by the host.")
class TaskPipeTests(unittest.TestCase):
    def test_real_pipe_slow_reader_does_not_block_status(self):
        result = measure("slow")
        self.assertEqual(result["first_status"], "starting")
        self.assertLess(result["state_wait_ms"], 300)
        self.assertEqual(result["last_status"], "completed")
        self.assertEqual(result["peer_parsed_methods"], ["turn/start"])

    def test_real_pipe_cannot_finish_partial_record_after_revoke(self):
        result = measure("revoke")
        self.assertTrue(result["revoked"])
        self.assertGreater(result["wire_bytes"], 0)
        self.assertLess(result["revoke_wait_ms"], 300)
        self.assertEqual(result["peer_parsed_methods"], [])
        self.assertEqual(result["write_failures"], 1)

    def test_real_pipe_deadline_closes_uncertain_owner_without_replay(self):
        result = measure("timeout")
        self.assertGreater(result["wire_bytes"], 0)
        self.assertEqual(result["last_status"], "failed")
        self.assertTrue(result["outcome_unknown"])
        self.assertLess(result["elapsed_ms"], 4000)
        self.assertEqual(result["peer_parsed_methods"], [])
        self.assertEqual(result["write_failures"], 1)

    def test_complete_record_without_ack_remains_uncertain_with_exactly_one_start(self):
        result = measure("ack_timeout")
        self.assertEqual(result["last_status"], "failed")
        self.assertTrue(result["outcome_unknown"])
        self.assertEqual(result["peer_parsed_methods"], ["turn/start"])
        self.assertEqual(result["write_failures"], 0)
