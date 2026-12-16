"""wall_oss.atom_mc_min_probability set: per-inference q_l2 records in the delegation receipt (receipt.atom_mc) and the
as_sent prompt option in the delegation loop and the configuration. CPU only, fake policy bridges."""
import unittest

from auriga.core.config import Config, ConfigError
from test_atom_delegate import RecordingPolicy, STEP
from test_atom_l1_gripper import GRASP, GRIP, PLACE, SUB, GripperPolicy, closing, ends, opening
from test_policy_delegation import DelegationFixture, FakeMonitor, temporary


class ScoredPolicy(RecordingPolicy):
    def __init__(self, scores, l3_sent=None):
        super().__init__()
        self.scores, self.l3_sent, self.mc = list(scores), l3_sent, []

    def infer(self, capture_paths, instruction, task_instruction="<not passed>", *, mc_remaining_steps,
              mc_prompt=None):
        self.mc.append((mc_remaining_steps, mc_prompt))
        result = dict(super().infer(capture_paths, instruction, task_instruction), q_l2=self.scores[len(self.mc) - 1])
        if self.l3_sent is not None:
            result["l3_sent"] = self.l3_sent
        return result


class ScoredGripperPolicy(GripperPolicy):
    def __init__(self, script, scores):
        super().__init__(script)
        self.scores, self.mc = list(scores), []

    def infer(self, capture_paths, instruction, task_instruction=None, task_levels=None, *, mc_remaining_steps,
              mc_prompt=None):
        self.mc.append((mc_remaining_steps, mc_prompt))
        result = super().infer(capture_paths, instruction, task_instruction, task_levels)
        result["q_l2"] = self.scores[len(self.mc) - 1]
        if mc_prompt == "as_sent":
            # What the real client reports: the Global Task line is in the prompt unless omitted.
            result["l3_sent"] = not (task_levels or {}).get("omit_global_task", False)
            result["task_levels"] = dict(l3=None if not result["l3_sent"] else "native", l2=[SUB],
                                         l1=(task_levels or {}).get("atom"))
        return result


class ConfigCheck(unittest.TestCase):
    def test_prompt_option(self):
        self.assertEqual(Config().wall_oss.atom_mc_prompt, "l2_only")
        ok = Config.from_dict(dict(wall_oss=dict(adapter="atom", atom_mc_min_probability=0, atom_mc_prompt="as_sent")))
        self.assertEqual((ok.wall_oss.atom_mc_prompt, ok.wall_oss.atom_mc_min_probability), ("as_sent", 0))
        self.assertIn("atom_mc_prompt", ok.to_dict()["wall_oss"])
        for bad in (dict(adapter="atom", atom_mc_prompt="as_sent"),
                    dict(adapter="wallx", atom_mc_min_probability=0.5, atom_mc_prompt="as_sent"),
                    dict(adapter="atom", atom_mc_min_probability=0.5, atom_mc_prompt="l3")):
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                Config.from_dict(dict(wall_oss=bad))


class ReceiptCheck(DelegationFixture):
    def test_every_inference_q_l2_in_receipt_aligned_with_inferences(self):
        policy = ScoredPolicy([0.8, 0.6, 0.4])
        harness, robot = self.harness(temporary(self), policy, wall_oss=dict(
            adapter="atom", replan_steps=16, atom_mc_min_probability=0.5))
        receipt = self.delegate(harness, instruction=STEP, max_policy_steps=64).data["receipt"]
        self.assertEqual((receipt["stop_reason"], receipt["inference_calls"], receipt["policy_steps_used"]),
                         ("atom_low_confidence", 3, 32))
        mc = receipt["atom_mc"]
        self.assertEqual((mc["min_probability"], mc["prompt"]), (0.5, "l2_only"))
        self.assertEqual([item["index"] for item in mc["inferences"]], [0, 1, 2])
        self.assertEqual([item["q_l2"] for item in mc["inferences"]], [0.8, 0.6, 0.4])
        self.assertEqual([item["below_threshold"] for item in mc["inferences"]], [False, False, True])
        self.assertEqual((mc["q_l2_first"], mc["q_l2_min"], mc["q_l2_last"]), (0.8, 0.4, 0.4))
        # l2_only rewrites every scored request to the current L2 alone: no L3, no L1.
        self.assertEqual({(i["l3_sent"], i["l1_sent"], i["l1_motion"]) for i in mc["inferences"]}, {(False, False, None)})
        self.assertEqual([prompt for _, prompt in policy.mc], [None] * 3)
        finished = next(e for e in harness.store.events(limit=1000)
                        if e["type"] == "policy_delegation.finished")["payload"]
        self.assertEqual([i["q_l2"] for i in finished["inferences"]], [0.8, 0.6, 0.4])
        self.assertEqual([i["index"] for i in finished["inferences"]], [i["index"] for i in mc["inferences"]])
        self.assertEqual(len(robot.received), 2)

    def test_gate_inferences_limits_rejection_to_the_leading_inferences(self):
        # First inference only: a later low score is recorded and executed, not rejected.
        policy = ScoredPolicy([0.8, 0.1, 0.2])
        harness, robot = self.harness(temporary(self), policy, wall_oss=dict(
            adapter="atom", replan_steps=16, atom_mc_min_probability=0.5, atom_mc_gate_inferences=1))
        receipt = self.delegate(harness, instruction=STEP, max_policy_steps=48).data["receipt"]
        self.assertEqual((receipt["stop_reason"], receipt["inference_calls"], receipt["policy_steps_used"]),
                         ("max_policy_steps", 3, 48))
        mc = receipt["atom_mc"]
        self.assertEqual((mc["min_probability"], mc["gate_inferences"]), (0.5, 1))
        self.assertEqual([item["below_threshold"] for item in mc["inferences"]], [False, False, False])
        self.assertEqual(len(robot.received), 3)
        # A low first score still rejects the call before anything is executed.
        policy = ScoredPolicy([0.1, 0.9])
        harness, robot = self.harness(temporary(self), policy, wall_oss=dict(
            adapter="atom", replan_steps=16, atom_mc_min_probability=0.5, atom_mc_gate_inferences=1))
        receipt = self.delegate(harness, instruction=STEP, max_policy_steps=48).data["receipt"]
        self.assertEqual((receipt["stop_reason"], receipt["inference_calls"], receipt["policy_steps_used"]),
                         ("atom_low_confidence", 1, 0))
        self.assertEqual([item["below_threshold"] for item in receipt["atom_mc"]["inferences"]], [True])
        self.assertEqual(len(robot.received), 0)

    def test_gate_inferences_option(self):
        self.assertIsNone(Config().wall_oss.atom_mc_gate_inferences)
        self.assertNotIn("atom_mc_gate_inferences", Config().to_dict()["wall_oss"])
        ok = Config.from_dict(dict(wall_oss=dict(adapter="atom", atom_mc_min_probability=0.1, atom_mc_gate_inferences=1)))
        self.assertEqual(ok.to_dict()["wall_oss"]["atom_mc_gate_inferences"], 1)
        for bad in (dict(adapter="atom", atom_mc_gate_inferences=1),
                    dict(adapter="atom", atom_mc_min_probability=0.1, atom_mc_gate_inferences=0)):
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                Config.from_dict(dict(wall_oss=bad))

    def test_as_sent_is_forwarded_and_l3_sent_is_recorded(self):
        policy = ScoredPolicy([0.9, 0.7], l3_sent=True)
        harness, _ = self.harness(temporary(self), policy, wall_oss=dict(
            adapter="atom", replan_steps=16, atom_mc_min_probability=0, atom_mc_prompt="as_sent"))
        receipt = self.delegate(harness, instruction=STEP, max_policy_steps=32).data["receipt"]
        self.assertEqual(receipt["stop_reason"], "max_policy_steps")
        self.assertEqual([prompt for _, prompt in policy.mc], ["as_sent", "as_sent"])
        mc = receipt["atom_mc"]
        self.assertEqual(mc["prompt"], "as_sent")
        self.assertEqual([(i["q_l2"], i["l3_sent"]) for i in mc["inferences"]], [(0.9, True), (0.7, True)])
        self.assertEqual((mc["q_l2_first"], mc["q_l2_min"], mc["q_l2_last"]), (0.9, 0.7, 0.7))

    def test_no_inference_gives_empty_record(self):
        policy = ScoredPolicy([None])
        harness, _ = self.harness(temporary(self), policy, wall_oss=dict(adapter="atom", atom_mc_min_probability=0.5))
        receipt = self.delegate(harness, instruction=STEP, max_policy_steps=16).data["receipt"]
        self.assertEqual(receipt["stop_reason"], "policy_error")
        self.assertEqual(receipt["atom_mc"], dict(min_probability=0.5, prompt="l2_only", inferences=[],
                                                  q_l2_first=None, q_l2_min=None, q_l2_last=None))

    def test_l1_motion_index_follows_the_motion_list(self):
        script = [(closing(5), [1.0] * 32), (opening(3), [1.0] * 32), (closing(8), [1.0] * 32)]
        policy = ScoredGripperPolicy(script, [0.9, 0.8, 0.7])
        harness, _ = self.harness(temporary(self), policy, wall_oss=dict(
            GRIP, atom_l1_monitor_every_chunks=1, atom_mc_min_probability=0.1, atom_mc_prompt="as_sent"))
        from auriga.runtime.tools.builtins import create_registry
        harness.tool_registry = create_registry((), runtime=harness)
        harness.delegate_monitor = FakeMonitor([])
        response = self.delegate(harness, call="g1", sub_task=SUB, left_arm_motion=GRASP, **ends("close"),
                                 next_motions=[dict(left_arm_motion=PLACE, **ends("open")),
                                               dict(left_arm_motion=GRASP, **ends("close"))])
        receipt = response.data["receipt"]
        self.assertEqual(receipt["stop_reason"], "motions_done")
        mc = receipt["atom_mc"]["inferences"]
        self.assertEqual([(i["index"], i["q_l2"], i["l1_sent"], i["l1_motion"]) for i in mc],
                         [(0, 0.9, True, 1), (1, 0.8, True, 2), (2, 0.7, True, 3)])
        self.assertEqual({i["l3_sent"] for i in mc}, {True})
        self.assertEqual([levels["atom"]["left"] for levels in policy.levels], [GRASP, PLACE, GRASP])


if __name__ == "__main__":
    unittest.main()
