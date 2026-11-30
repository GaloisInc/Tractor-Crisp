import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import cbor

from crisp.__main__ import prior_agent_plans
from crisp.history import predecessors
from crisp.mvir import CodexAgentOpNode, FileNode, IndexEntry, MVIR, TreeNode, to_cbor
from crisp.node_id import NodeId


class PlanRecoveryTest(unittest.TestCase):
    def test_current_records_recover_latest_producers_plan(self):
        with tempfile.TemporaryDirectory() as storage:
            mvir = MVIR(storage, '.')
            code = TreeNode.new(mvir, files={})
            plans = TreeNode.new(mvir, files={
                'SAFETY_PLAN.md': FileNode.new(mvir, 'original plan').node_id()})
            revised = TreeNode.new(mvir, files={
                'SAFETY_PLAN.md': FileNode.new(mvir, 'revised plan').node_id()})
            session = FileNode.new(mvir, '').node_id()

            def record(inputs, outputs):
                op = CodexAgentOpNode.new(mvir, inputs=inputs, outputs=outputs,
                    cmds=[], stdin=None, exit_code=0, raw_output_files=code.node_id(),
                    json_session=session, body='')
                mvir.set_tag('op_history', op.node_id(), op.kind)

            # A reference in inputs or a different output is not a producer.
            record({'code': code.node_id()},
                {'code': revised.node_id(), 'plans': code.node_id()})
            record({}, {'plans': code.node_id()})
            self.assertIsNone(prior_agent_plans(mvir, code))
            record({}, {'code': code.node_id(), 'plans': plans.node_id()})
            self.assertEqual(prior_agent_plans(mvir, code).node_id(), plans.node_id())
            record({}, {'code': code.node_id(), 'plans': revised.node_id()})
            self.assertEqual(prior_agent_plans(mvir, code).node_id(), revised.node_id())

    def test_v3_operation_migrates_and_remains_discoverable_in_old_index(self):
        with tempfile.TemporaryDirectory() as storage:
            mvir = MVIR(storage, '.')
            old_code = TreeNode.new(mvir, files={})
            code = TreeNode.new(mvir, files={
                'lib.rs': FileNode.new(mvir, 'fn example() {}').node_id()})
            plans = TreeNode.new(mvir, files={
                'SAFETY_PLAN.md': FileNode.new(mvir, 'previous plan').node_id()})
            session = FileNode.new(mvir, '').node_id()
            kind = 'codex_agent_op_v3'
            cmds = [['codex', 'exec', 'old prompt']]
            raw = cbor.dumps(to_cbor(dict(kind=kind, inputs={'code': old_code.node_id()},
                outputs={'code': code.node_id(), 'plans': plans.node_id()},
                cmds=cmds, exit_code=0, raw_output_files=code.node_id(), json_session=session)))
            node_id = NodeId(hashlib.sha256(raw).digest())
            path = Path(mvir._node_path(node_id))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)

            op = mvir.node(node_id)
            self.assertEqual(op.kind, CodexAgentOpNode.KIND)
            self.assertIsNone(op.stdin)
            self.assertEqual(op.cmds, cmds)
            with patch.object(mvir, 'index', return_value=[IndexEntry(node_id, kind, 'outputs')]):
                self.assertEqual(prior_agent_plans(mvir, code).node_id(), plans.node_id())
                self.assertEqual(list(predecessors(mvir, code)), [(old_code, op)])


if __name__ == '__main__':
    unittest.main()
