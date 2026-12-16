"""CPU tests of the as_sent prompt and of scoring before the residual refiner (wallx.finish_base_candidate)."""
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

import torch

from .judge import MCJudge
from .test_mc import L2, OBS, SCORE_REQUEST, layer_fixture
from .wallx import (begin_pass, capture_decision, export_expert, finish_base_candidate, finish_candidate,
                    infer_with_judge, observe_kv)

L3 = "Put all the fruits into the basket."
L1 = {"left": "Move the left gripper above the red apple.", "right": "Keep still."}
AS_SENT = {"remaining_steps": 15, "prompt": "as_sent"}
# What our runs send: the current L2, a current L1, the Global Task sent (omit flag absent) or omitted.
SENT_WITH_L3 = dict(instruction=L3, sub_tasks=[L2], atom_task=dict(L1))
SENT_WITHOUT_L3 = dict(SENT_WITH_L3, omit_global_task=True)


class Fixture(unittest.TestCase):
    def setUp(self):
        torch.manual_seed(4)
        self.layer = layer_fixture()
        self.expert = export_expert([SimpleNamespace(layer_type="linear_attention"), self.layer],
                                    policy_id="fixture-ckpt/protocol", refiner=False)
        self.attn = self.layer.self_attn
        # A refiner pass: the attention module's action projection is its refiner copy.
        self.refiner_attn = SimpleNamespace(layer_idx=1, q_proj_action=object())
        self.refiner_attn.q_proj_action_refiner = self.refiner_attn.q_proj_action
        self.keys = torch.randn(1, 1, 3, 2)
        self.base = torch.randn(1, 2, 3)
        self.refined = self.base + 1
        self.judge = MCJudge(self.expert, [2, 3], rank=2)
        self.seen = []

    def plain(self, obs):
        """The fork's hooks without a refiner: last pass, then the final candidate."""
        self.seen.append(dict(obs))
        for scale in (2, 1):
            begin_pass(torch.ones(1, 3), torch.tensor([[1, 0, 1]]))
            observe_kv(self.attn, self.keys * scale, self.keys * scale)
        finish_candidate(self.base)
        return {"actions": self.base}

    def refined_sampler(self, refiner_enabled):
        """Base passes, the capture point before the refiner, one refiner pass, the final candidate."""
        def infer(obs):
            self.seen.append(dict(obs))
            for scale in (2, 1):
                begin_pass(torch.ones(1, 3), torch.tensor([[1, 0, 1]]))
                observe_kv(self.attn, self.keys * scale, self.keys * scale)
            finish_base_candidate(self.base, refiner_enabled=refiner_enabled)
            if not refiner_enabled:
                finish_candidate(self.base)
                return {"actions": self.base}
            begin_pass(torch.full((1, 3), 7.), torch.tensor([[1, 1, 1]]))
            observe_kv(self.refiner_attn, self.keys * 5, self.keys * 5)
            finish_candidate(self.refined)
            return {"actions": self.refined}
        return infer


class AsSentTests(Fixture):
    def test_as_sent_scores_the_request_unchanged_with_l1_and_either_l3_setting(self):
        for sent in (SENT_WITH_L3, SENT_WITHOUT_L3):
            with self.subTest(omit=sent.get("omit_global_task")):
                self.seen = []
                scored = infer_with_judge(self.plain, {**sent, "atom_l2_mc_v1": AS_SENT}, self.judge, self.expert)
                self.assertEqual(self.seen, [sent])  # only the scoring field is removed
                self.assertTrue(0 <= scored["q_l2"] <= 1)
                with capture_decision(self.expert, 15, sent, prompt="as_sent") as capture:
                    self.plain(sent)
                self.assertEqual(capture["sample"]["subtask"], L2)
                self.assertAlmostEqual(scored["q_l2"],
                                       self.judge(self.expert, capture["sample"]).sigmoid().item(), places=7)

    def test_as_sent_refuses_missing_or_ambiguous_l2_before_forward(self):
        infer = Mock()
        for sub_tasks in (None, [], [""], ["  "], [L2, L2], [3], L2):
            sent = dict(SENT_WITH_L3)
            if sub_tasks is None:
                sent.pop("sub_tasks")
            else:
                sent["sub_tasks"] = sub_tasks
            with self.subTest(sub_tasks=sub_tasks), self.assertRaisesRegex(ValueError, "sub_tasks"):
                infer_with_judge(infer, {**sent, "atom_l2_mc_v1": AS_SENT}, self.judge, self.expert)
        infer.assert_not_called()

    def test_without_prompt_field_the_strict_l2_only_validation_is_unchanged(self):
        infer = Mock()
        for sent in (SENT_WITH_L3, SENT_WITHOUT_L3):
            with self.subTest(sent=sent), self.assertRaisesRegex(ValueError, "only task prompt"):
                infer_with_judge(infer, {**sent, "atom_l2_mc_v1": {"remaining_steps": 15}}, self.judge, self.expert)
        for context in ({"remaining_steps": 15, "prompt": "l2_only"}, {"remaining_steps": 15, "prompt": None},
                        {"remaining_steps": 15, "prompt": "as_sent", "other": 1}, [15]):
            with self.subTest(context=context), self.assertRaises(ValueError):
                infer_with_judge(infer, {**SENT_WITH_L3, "atom_l2_mc_v1": context}, self.judge, self.expert)
        infer.assert_not_called()
        self.assertIn("q_l2", infer_with_judge(self.plain, SCORE_REQUEST, self.judge, self.expert))
        self.assertEqual(self.seen, [OBS])


class PreRefinerTests(Fixture):
    def test_refiner_on_scores_the_base_candidate_and_last_base_pass_and_returns_refined_actions(self):
        with capture_decision(self.expert, 15, OBS) as capture:
            response = self.refined_sampler(True)(OBS)
        self.assertIs(response["actions"], self.refined)
        sample = capture["sample"]
        torch.testing.assert_close(sample["candidate"], self.base[0])
        torch.testing.assert_close(sample["kv"][0][0], self.keys[0, :, [0, 2]])  # last base pass, mask applied
        torch.testing.assert_close(sample["condition"], torch.ones(3))
        self.assertFalse(sample["refiner"])
        scored = infer_with_judge(self.refined_sampler(True), {**SENT_WITH_L3, "atom_l2_mc_v1": AS_SENT},
                                  self.judge, self.expert)
        self.assertIs(scored["actions"], self.refined)
        self.assertAlmostEqual(scored["q_l2"], self.judge(self.expert, sample).sigmoid().item(), places=7)

    def test_refiner_off_keeps_the_fork_capture(self):
        with capture_decision(self.expert, 15, OBS) as off:
            self.refined_sampler(False)(OBS)
        with capture_decision(self.expert, 15, OBS) as fork:
            self.plain(OBS)
        self.assertNotIn("pre_refiner", off)
        torch.testing.assert_close(off["sample"]["candidate"], fork["sample"]["candidate"])
        torch.testing.assert_close(off["sample"]["kv"][0][0], fork["sample"]["kv"][0][0])

    def test_refiner_exported_expert_and_no_capture_are_untouched(self):
        finish_base_candidate(self.base, refiner_enabled=True)  # outside a capture: nothing
        with capture_decision(dict(self.expert, refiner=True), 15, OBS) as capture:
            self.refined_sampler(True)(OBS)  # a refiner-exported judge: the fork's capture of the last refiner pass
        self.assertNotIn("pre_refiner", capture)
        torch.testing.assert_close(capture["sample"]["candidate"], self.refined[0])
        self.assertTrue(capture["sample"]["refiner"])

    def test_a_second_candidate_after_scoring_is_still_refused(self):
        with capture_decision(self.expert, 15, OBS) as capture:
            self.plain(OBS)
            with self.assertRaisesRegex(RuntimeError, "multiple candidates"):
                begin_pass(torch.ones(1, 3), None)
        self.assertIn("sample", capture)


if __name__ == "__main__":
    unittest.main()
