"""wall_oss.atom_mc_min_probability unset: planner texts, tool schemas, config snapshots, the requests the delegation loop
sends to the policy bridge, the Atom wire payloads and the delegation receipts are byte-identical to commit e9f27c2
(the tree before the L2 MC judge port).

The golden digests in fixtures/atom_mc_unset_identity_e9f27c2.json were written by running this same file, unchanged,
in a pristine export of e9f27c2 (``python tests/test_atom_mc_unset_identity.py --write <json>``); the wire part needs
msgpack, msgpack_numpy and websockets (policy-client environment) and is skipped elsewhere.
"""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import pickle
import re
import sys
import unittest

try:  # the policy-client environment has the wire dependencies but not the whole runtime
    from auriga.core.config import Config, ConfigError
    from auriga.cortex.context import delegation_gate
    from auriga.runtime.tools.definitions import public_definitions
    HAVE_TEXTS = True
except ImportError:
    HAVE_TEXTS = False

HAVE_WIRE = all(importlib.util.find_spec(name) for name in ("msgpack", "msgpack_numpy", "websockets"))
HAVE_HARNESS = HAVE_TEXTS and importlib.util.find_spec("fcntl") is not None
GOLDEN = Path(__file__).with_name("fixtures") / "atom_mc_unset_identity_e9f27c2.json"
REPO = Path(__file__).resolve().parent.parent
URL = "ws://h:1"
GRIP = dict(adapter="atom", gate="atom_l1_v1", instruction_levels="model_choice", replan_steps=24,
            monitor_every_chunks=3, call_budget_max_steps=144, monitor_base_url="http://monitor.invalid/v1",
            monitor_key_file="/nonexistent/key", atom_level_updates="gripper")
MONITOR = dict(monitor_base_url="http://monitor.invalid/v1", monitor_key_file="/nonexistent/key")
MIN2H = dict(GRIP, atom_l1_min_motions=2, atom_l1_hold_steps=24)
WALL_OSS = {
    "wallx_none": dict(server_url=URL),
    "wallx_pickplace_v9": dict(gate="pickplace_v9", server_url=URL, **MONITOR),
    "atom_l3l2_plain": dict(adapter="atom", server_url=URL),
    "atom_l3l2_gate": dict(adapter="atom", gate="atom_l3l2_v1", instruction_levels="l3_l2", server_url=URL, **MONITOR),
    "atom_levels": dict(adapter="atom", gate="atom_levels_v1", instruction_levels="model_choice", server_url=URL,
                        **MONITOR),
    "atom_levels_supervisor": dict(adapter="atom", gate="atom_levels_v1", instruction_levels="model_choice",
                                   atom_level_updates="supervisor", server_url=URL, **MONITOR),
    "atom_l1_fixed": dict(GRIP, atom_level_updates="fixed", server_url=URL),
    "atom_l1_gripper": dict(GRIP, server_url=URL),
    "atom_l1_gripper_omit_suited": dict(GRIP, atom_global_task="omit", atom_l1_use="suited", server_url=URL),
    "atom_l1_min2_hold": dict(MIN2H, server_url=URL),
    "atom_l1_whole_step_off": dict(GRIP, atom_l1_whole_step=False, server_url=URL),
    "atom_l1_whole_step_narrow_own": dict(GRIP, atom_l1_whole_step_narrow_own=True, server_url=URL),
    "atom_l1_whole_step_narrow_own_omit": dict(GRIP, atom_l1_whole_step_narrow_own=True, atom_global_task="omit",
                                               server_url=URL),
}


def digest(value):
    data = value if isinstance(value, bytes) else json.dumps(value, sort_keys=True, default=repr).encode()
    if os.environ.get("ATOM_MC_IDENTITY_RAW") and not isinstance(value, bytes):
        return value  # debugging: the compared value itself
    return hashlib.sha256(data).hexdigest()


def text_digests():
    out = {"config_default": digest(json.loads(json.dumps(Config().to_dict(), sort_keys=True, default=repr)
                                               .replace(str(Path.cwd()), "<cwd>").replace(str(REPO), "<repo>")))}
    for name, wall_oss in WALL_OSS.items():
        try:
            cfg = Config.from_dict(dict(features=dict(wall_oss=True), wall_oss=wall_oss))
        except ConfigError as error:
            out[name] = "invalid:" + str(error)
            continue
        settings = cfg.wall_oss
        monitor = (delegation_gate.monitor_steps(settings), settings.monitor_takeover_consecutive,
                   settings.call_budget_fraction)
        tools = public_definitions(wall_oss_gate=settings.gate,
                                   wall_oss_call_budget=delegation_gate.published_budget(settings),
                                   wall_oss_monitor=monitor, wall_oss_atom=delegation_gate.atom_settings(settings))
        # The default storage root is an absolute path under the working directory: compared without its location.
        value = json.dumps(dict(config=cfg.to_dict(), tools=tools, developer=delegation_gate.developer_instructions(cfg)),
                           sort_keys=True, default=repr).replace(str(Path.cwd()), "<cwd>").replace(str(REPO), "<repo>")
        out[name] = digest(json.loads(value))
    return out


def _receipt(response):
    """The receipt with its per-run random ids (capture-<uuid>, obs-<uuid>) replaced by a placeholder."""
    return _scrub(response.data["receipt"])


def _scrub(value):
    return json.loads(re.sub(r"[0-9a-f]{32}", "<uuid>", json.dumps(value, sort_keys=True, default=repr)))


def _calls(policy):
    """The bridge requests without their per-run temporary directories."""
    return _scrub(dict(resets=policy.resets, calls=[([Path(path).name for path in paths], instruction)
                                                    for paths, instruction in policy.calls]))


def loop_digests(fixture):
    """Delegations with scripted fake policies: reset/infer arguments, executed chunks and the receipt."""
    from test_atom_l1_gripper import GripperPolicy, closing, ends, opening, GRASP, PLACE, SUB
    from test_atom_delegate import RecordingPolicy
    from test_policy_delegation import FakeMonitor, temporary
    from auriga.runtime.tools.builtins import create_registry

    out = {}
    policy = RecordingPolicy()
    harness, robot = fixture.harness(temporary(fixture), policy, wall_oss=dict(adapter="atom", replan_steps=16))
    response = fixture.delegate(harness, instruction=SUB, max_policy_steps=48)
    out["atom_plain"] = digest(dict(receipt=_receipt(response), **_calls(policy),
                                    task_instructions=policy.task_instructions,
                                    actions=[item["actions"] for item in robot.received]))
    script = [(closing(5), [1.0] * 32), (opening(3), [1.0] * 32), (closing(8), [1.0] * 32)]
    policy = GripperPolicy(script)
    harness, robot = fixture.harness(temporary(fixture), policy, wall_oss=dict(GRIP, atom_l1_monitor_every_chunks=1))
    harness.tool_registry = create_registry((), runtime=harness)
    harness.delegate_monitor = FakeMonitor([])
    response = fixture.delegate(harness, call="g1", sub_task=SUB, left_arm_motion=GRASP, **ends("close"),
                                next_motions=[dict(left_arm_motion=PLACE, **ends("open")),
                                              dict(left_arm_motion=GRASP, **ends("close"))])
    out["atom_l1_gripper_three_motions"] = digest(dict(receipt=_receipt(response), **_calls(policy),
                                                       levels=policy.levels, memory=policy.memory,
                                                       actions=[item["actions"] for item in robot.received]))
    return out


def wire_digests():
    """AtomSession observations sent to the (fake) Atom server for the request shapes our runs use."""
    from xpolicylab_fake_server import FakeAtomServer
    from test_xpolicylab_client import STATE, images
    from auriga.runtime.policy.policy_workers.xpolicylab_ws_client import AtomSession, XPolicyLabClient

    native, step = "Put the fruits into the basket.", "Put the red apple into the basket."
    atom = {"left": "Grasp the red apple on the table.", "right": None}
    cases = {"l3_l2": ("l3_l2", None), "l3": ("l3", None),
             "model_choice_l1_l3_sent": ("model_choice", dict(global_task=native, sub_task=step, atom=atom)),
             "model_choice_l1_l3_omitted": ("model_choice", dict(global_task=native, sub_task=step, atom=atom,
                                                                 omit_global_task=True))}
    out = {}
    for name, (levels, task_levels) in cases.items():
        server = FakeAtomServer()
        try:
            client = XPolicyLabClient(server.url, evaluation_id="eval-1", trial_id="trial-1", timeout_s=5.0)
            try:
                session = AtomSession(client, replan_steps=24, instruction_levels=levels)
                session.reset(task_id="classify_objects", context_key="ctx-1")
                session.add_frames([images(0)["cam_head"]])
                first = session.infer(images(0), STATE, step, native, task_levels)
                session.add_frames([images(k % 200)["cam_head"] for k in range(1, 25)])
                second = session.infer(images(1), STATE, step, native, task_levels)
            finally:
                client.close()
            observations = [sorted(obs.items()) for obs in server.observations]
            frames = [(frame.get("message_type"), sorted(frame.get("payload") or {})) for frame in server.frames]
        finally:
            server.close()
        predictions = [{key: value for key, value in p.items() if key != "inference_seconds"} for p in (first, second)]
        out[name] = digest(pickle.dumps((observations, repr(frames), repr(predictions)), protocol=4))
    return out


def collect(fixture):
    out = {}
    if HAVE_TEXTS:
        out["texts"] = text_digests()
    if HAVE_HARNESS:
        out["loops"] = loop_digests(fixture)
    if HAVE_WIRE:
        out["wire"] = wire_digests()
    return out


DelegationFixture = unittest.TestCase
if HAVE_HARNESS:
    try:
        from test_policy_delegation import DelegationFixture
    except ImportError:  # the policy-client environment lacks the gateway dependencies
        HAVE_HARNESS = False


class UnsetIdentityCheck(DelegationFixture):
    def setUp(self):
        super().setUp()
        self.golden = json.loads(GOLDEN.read_text())

    @unittest.skipUnless(HAVE_TEXTS, "the Auriga runtime environment is required")
    def test_planner_texts_tool_schemas_and_config_snapshots(self):
        self.assertEqual(text_digests(), self.golden["texts"])

    @unittest.skipUnless(HAVE_HARNESS, "Harness scene storage requires Linux fcntl")
    def test_bridge_requests_executed_chunks_and_receipts(self):
        self.assertEqual(loop_digests(self), self.golden["loops"])

    @unittest.skipUnless(HAVE_WIRE, "msgpack, msgpack_numpy and websockets required")
    def test_atom_wire_payloads(self):
        self.assertEqual(wire_digests(), self.golden["wire"])

    @unittest.skipUnless(HAVE_TEXTS, "the Auriga runtime environment is required")
    def test_defaults_are_unset_and_absent_from_snapshots(self):
        settings = Config().wall_oss
        self.assertEqual((settings.atom_mc_min_probability, settings.atom_mc_prompt), (None, "l2_only"))
        self.assertNotIn("atom_mc_min_probability", Config().to_dict()["wall_oss"])
        self.assertNotIn("atom_mc_prompt", Config().to_dict()["wall_oss"])


class _Writer(DelegationFixture):
    def runTest(self):
        pass


if __name__ == "__main__":
    if sys.argv[1:2] == ["--write"]:
        writer = _Writer()
        writer.setUp() if hasattr(writer, "setUp") else None
        try:
            result = collect(writer)
        finally:
            writer.doCleanups()
        Path(sys.argv[2]).write_text(json.dumps(result, indent=1, sort_keys=True) + "\n")
        print(json.dumps({k: sorted(v) for k, v in result.items()}))
    else:
        unittest.main()
