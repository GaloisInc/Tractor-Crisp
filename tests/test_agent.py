import contextlib
import io
from pathlib import Path
import subprocess
import tempfile
import tomllib
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from crisp import agent, prompts
from crisp.error import CrispError
from crisp.mvir import MVIR
from crisp.work_dir import WorkDir


class CodexStdinTest(unittest.TestCase):
    def test_long_prompt_reaches_command_and_is_recorded_on_failure(self):
        class LocalSandbox(WorkDir):
            def run(self, cmd, cwd, stream, env):
                p = subprocess.run(cmd, cwd=self.join(cwd), env=env, timeout=10,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                return p.returncode, p.stdout

        prompt = 'Plan café migration.\n' * 26000
        expected = prompt.encode('utf-8')
        with tempfile.TemporaryDirectory() as directory:
            storage = Path(directory) / 'mvir'
            mvir = MVIR(storage, '.')
            work = Path(directory) / "work dir's sandbox"
            (work / 'nested').mkdir(parents=True)
            sandbox = LocalSandbox(mvir, work)
            cmd = ['sh', '-c', 'cat > received.txt && exit 7']

            with patch.object(agent, 'run_sandbox', return_value=contextlib.nullcontext(sandbox)), \
                    contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaisesRegex(CrispError, 'exit code 7') as failure:
                    agent.run_agent(None, mvir, {}, cmd, {}, stdin=prompt,
                        cwd='nested', init_git=False)

            self.assertEqual((work / 'nested' / 'received.txt').read_bytes(), expected)
            saved = MVIR(storage, '.')
            op = saved.node(failure.exception.node_id)
            self.assertEqual(saved.node(op.stdin).body(), expected)

    def test_review_requests_custom_instructions_from_stdin(self):
        prompt = 'Review the changes.'
        cfg = SimpleNamespace(codex_login=False)
        with patch.object(agent, 'run_agent', return_value=(None, {})) as run:
            agent.run_review_op(cfg, None, prompt, 'test-model', None, None)

        self.assertEqual(run.call_args.args[3][-1], '-')
        self.assertEqual(run.call_args.kwargs['stdin'], prompt)


class CodexAgentProfilesTest(unittest.TestCase):
    def test_planning_profiles_use_current_codex_schema(self):
        expected_models = {
            'ffi_abi_analyst': ('gpt-6.2-sol', 'high'),
            'ownership_analyst': ('gpt-6.2-sol', 'xhigh'),
            'collections_analyst': ('gpt-6.2-sol', 'high'),
            'strings_analyst': ('gpt-6.2-sol', 'medium'),
            'libc_analyst': ('gpt-6.2-sol', 'medium'),
            'macro_analyst': ('gpt-6.2-sol', 'medium'),
        }
        profiles = {
            path.stem: tomllib.loads(path.read_text())
            for path in agent._CODEX_ASSET_DIR.glob('*.toml')
        }

        self.assertEqual(set(profiles), set(agent.PLANNING_CODEX_AGENTS))
        for name, profile in profiles.items():
            self.assertEqual(profile['name'], name)
            self.assertTrue(profile['description'])
            self.assertTrue(profile['developer_instructions'])
            self.assertEqual(profile['sandbox_mode'], 'read-only')
            self.assertEqual(
                (profile['model'], profile['model_reasoning_effort']),
                expected_models[name],
            )
            self.assertIn(
                '.codex/safety_constraints.md',
                profile['developer_instructions'],
            )

    def test_planning_profiles_are_injected_under_codex_home(self):
        inputs = {}
        agent._add_codex_agent_inputs(inputs, agent.PLANNING_CODEX_AGENTS)
        written = {inp.path: inp.item for inp in inputs.values()}

        self.assertIn('.codex/safety_constraints.md', written)
        self.assertEqual(
            written['.codex/safety_constraints.md'],
            (agent._CODEX_ASSET_DIR / 'safety_constraints.md').read_bytes(),
        )
        self.assertEqual(
            {
                path.removeprefix('.codex/agents/').removesuffix('.toml')
                for path in written
                if path.startswith('.codex/agents/')
            },
            set(agent.PLANNING_CODEX_AGENTS),
        )
        for name in agent.PLANNING_CODEX_AGENTS:
            profile = tomllib.loads(written[f'.codex/agents/{name}.toml'].decode())
            self.assertEqual(profile['name'], name)

    def test_unknown_profile_is_rejected(self):
        inputs = {}
        with self.assertRaisesRegex(CrispError, 'unknown Codex agent profile'):
            agent._add_codex_agent_inputs(inputs, ('missing',))
        self.assertEqual(inputs, {})

    def test_planning_prompt_orchestrates_all_profiles(self):
        prompt = prompts.agent_plan('translated_rust')
        for name in agent.PLANNING_CODEX_AGENTS:
            self.assertIn(f'`{name}`', prompt)
        self.assertIn('fork_turns="none"', prompt)
        self.assertIn('Wait for all agents', prompt)
        self.assertIn('only the parent agent write', prompt)
        self.assertIn('`translated_rust`', prompt)
        self.assertIn('$FIND_UNSAFE2_JSON_DIR', prompt)
        self.assertIn('.codex/safety_constraints.md', prompt)
        self.assertIn('Do not modify, create, rename, or delete',
                      prompt)
        # The required plan sections.
        self.assertIn('## FFI entry point rules', prompt)
        self.assertIn('## Conventions', prompt)
        self.assertIn('## Cluster guide', prompt)
        self.assertIn('## Status', prompt)
        # The plan must not carry verification commands; the harness does.
        self.assertIn('the harness supplies all validation', prompt)


if __name__ == '__main__':
    unittest.main()
