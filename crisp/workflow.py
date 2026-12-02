from abc import ABCMeta, abstractmethod
import cbor
from dataclasses import dataclass
from datetime import datetime
import functools
import inspect
import os
from pathlib import Path
import re
import subprocess
import sys
import toml
import traceback
import typing
from typing import Any, Callable

from . import agent, analysis, llm, prompts
from .analysis import COMPILE_COMMANDS_PATH
from .config import Config, CrispTestPaths
from .error import CrispError, ValidateError, ValidateErrorCollector
from .mvir import (
    MVIR, Node, FileNode, TreeNode, CompileCommandsOpNode, TranspileOpNode,
    LlmOpNode, TestResultNode, FindUnsafeAnalysisNode, SplitFfiOpNode,
    CargoCheckJsonAnalysisNode, EditOpNode, WorkflowStepInputsNode,
    WorkflowStepNode, SplitOpNode, MergeOpNode, CrateNode, DefNode,
    RelatedDeclsOpNode, FindUnsafe2AnalysisNode, CheckUnsafe2AnalysisNode,
    CargoFixOpNode, CodexReviewAnalysisNode,
    CompareObservationTestsAnalysisNode,
)
from .planning import StepPlan, StepGoal
from .sandbox import run_sandbox
from .work_dir import lock_work_dir

# Same format, capturing the title for `merge_ffi_finding_titles`.
AGENT_FFI_REVIEW_FINDING_TITLE_RE = re.compile(
    r'^\s*-\s*\[P\d+\]\s*(.+?)\s*$', re.MULTILINE)
# Trailing `— file:line` location; stripped because locations go stale.
AGENT_FFI_REVIEW_FINDING_LOCATION_RE = re.compile(
    r'\s+(?:—|--)\s+\S+:\d+(?:[-:]\d+)*$')

FFI_SEEN_FINDINGS_CAP = 10

def merge_ffi_finding_titles(seen: list[str], report: str) -> list[str]:
    """
    Merge finding titles from a rejecting FFI review `report` into `seen`,
    deduplicated and bounded to the most recent `FFI_SEEN_FINDINGS_CAP`.
    """
    for m in AGENT_FFI_REVIEW_FINDING_TITLE_RE.finditer(report):
        title = AGENT_FFI_REVIEW_FINDING_LOCATION_RE.sub('', m.group(1)).strip()
        if title and title not in seen:
            seen.append(title)
    return seen[-FFI_SEEN_FINDINGS_CAP:]

VA_LIST_IMPL_RE = re.compile(r'\bVaListImpl\b')

def upgrade_toolchain_rust_src(src: str) -> str:
    """
    Rewrite c2rust-transpile output, which targets a 2023 toolchain, so it
    builds with the 2026 toolchain `patch_upgrade_toolchain` switches to.
    """
    src = (src
        # This handles both `from_exposed_addr` and `from_exposed_addr_mut`
        .replace('ptr::from_exposed_addr', 'ptr::with_exposed_provenance')
        .replace('.expose_addr()', '.expose_provenance()')
        # `raw_ref_op` no longer requires a feature gate
        .replace('#![feature(raw_ref_op)]', '')
        # rust-lang/rust#141980 removed `as_va_list`; `VaList` is now
        # `Clone` (`va_copy`).  c2rust `--edition 2024` emits the same.
        .replace('.as_va_list()', '.clone()')
        # rust-lang/rust#155614 renamed `VaList::arg` to `next_arg`
        .replace('.arg::<', '.next_arg::<')
        # rust-lang/rust#155697 stabilized `c_variadic`
        .replace('#![feature(c_variadic)]', '')
        )
    # rust-lang/rust#141980 merged `VaListImpl` into `VaList`
    return VA_LIST_IMPL_RE.sub('VaList', src)

class AgentTarget(metaclass = ABCMeta):
    @abstractmethod
    def prompt(self):
        ...

@dataclass(frozen = True)
class AgentTargetField(AgentTarget):
    """
    Remove raw pointers from the type of a struct field.
    """
    struct_name: str
    field_name: str
    def prompt(self):
        return prompts.agent_target_field(
            struct_name = self.struct_name,
            field_name = self.field_name,
        )

@dataclass(frozen = True)
class AgentTargetFunction(AgentTarget):
    """
    Make a function and all its callees safe.
    """
    func_name: str
    def prompt(self):
        return prompts.agent_target_function(func_name = self.func_name)

@dataclass(frozen = True)
class AgentTargetOther(AgentTarget):
    """
    Remove any leftover unsafe from the codebase.
    """
    # The prompt asks the agent to continue the plan, so we
    # expect it to make a reasonable choice for the next target
    # based on that document.
    def prompt(self):
        return ''

@dataclass(frozen = True)
class AgentTargetStep(AgentTarget):
    """
    Make a function and all its callees safe.
    """
    step_plan: StepPlan
    details: list[str]
    relevant_code: dict

    def prompt(self):
        return prompts.plan_step_target(
            description = self.step_plan.description,
            goals = [g.to_cbor() for g in self.step_plan.goals],
            details = self.details,
            relevant_code = self.relevant_code,
        )


_CRISP_DIR = os.path.dirname(os.path.dirname(__file__))


@dataclass
class FuelCounter:
    desc: str
    default_give: int | None = None
    fuel: int = 0

    def __post_init__(self):
        if self.default_give is not None:
            self.give()

    def use(self):
        if self.fuel == 0:
            raise OutOfFuelError(self.desc)
        else:
            self.fuel -= 1

    def try_use(self) -> bool:
        if self.fuel == 0:
            return False
        else:
            self.fuel -= 1
            return True

    def is_empty(self) -> bool:
        return self.fuel == 0

    def give(self, amount: int | None = None):
        if amount is None:
            amount = self.default_give
        if amount is None:
            raise ValueError('must provide `amount` because `default_give` is None')
        if amount > self.fuel:
            self.fuel = amount

# Note this is *not* a `CrispError`, so it won't be caught by generic retry
# logic for failing steps.
class OutOfFuelError(Exception):
    pass


def _print_step_value(prefix: str, x: Any):
    if isinstance(x, (tuple, list)):
        for i, y in enumerate(x):
            _print_step_value('%s[%d]' % (prefix, i), y)
    elif isinstance(x, dict):
        for k, v in x.items():
            _print_step_value('%s[%r]' % (prefix, k), v)
    else:
        if isinstance(x, Node):
            x = x.node_id()
        print('%s = %s' % (prefix, x))

def step(f):
    name = f.__name__
    sig = inspect.signature(f)

    @functools.wraps(f)
    def g(self, *args, **kwargs):
        bound = sig.bind(self, *args, **kwargs)
        if self._step_depth == 0:
            print(' ** ' + name)
        else:
            print(' ' * (1 + self._step_depth) + '* ' + name)
        for arg_name, val in bound.arguments.items():
            if isinstance(val, Workflow):
                continue
            _print_step_value(arg_name, val)

        self._step_depth += 1
        try:
            result = f(self, *args, **kwargs)
        finally:
            self._step_depth -= 1

        if result is not None:
            _print_step_value(name + ' result', result)
        return result

    return g


class Workflow:
    def __init__(self, cfg: Config, mvir: MVIR):
        self.cfg = cfg
        self.mvir = mvir
        self.fuel = FuelCounter('safety tries')
        self._step_depth = 0

    def accept(self, code: TreeNode, reason = None):
        self.mvir.set_tag('current', code.node_id(), reason)

        if self.cfg.on_accept is not None:
            try:
                p = subprocess.run([self.cfg.on_accept], check=False)
            except OSError as e:
                print(f'warning: on-accept hook failed to run: {e}', file=sys.stderr)
            else:
                if p.returncode != 0:
                    print(
                        f'warning: on-accept hook exited with status {p.returncode}',
                        file=sys.stderr,
                    )
                    print(f'warning: on-accept hook cwd: {os.getcwd()}', file=sys.stderr)

    @step
    def cc_custom(self, c_code: TreeNode, artifact: str | int | None = None) -> FileNode:
        n_op_cc = self.cc_custom_op(c_code, artifact = artifact)
        if n_op_cc.exit_code != 0:
            raise CrispError(f"cc_custom_op failed with exit code {n_op_cc.exit_code}; "
                "ensure all needed c_code files were committed", n_op_cc)
        assert n_op_cc.compile_commands is not None
        compile_commands = self.mvir.node(n_op_cc.compile_commands)
        return compile_commands

    @step
    def cc_custom_op(
        self,
        c_code: TreeNode,
        artifact: str | int | None = None,
    ) -> CompileCommandsOpNode:
        cfg, mvir = self.cfg, self.mvir
        art_cfg = cfg.transpile.artifact(artifact)
        return analysis.cc_custom(cfg, mvir, c_code, art_cfg)

    @step
    def transpile(
        self,
        c_code: TreeNode,
        src_loc_annotations: bool = False,
        refactor_transforms: tuple[str, ...] = (),
        hayroll: bool = False,
    ) -> TreeNode:
        cfg, mvir = self.cfg, self.mvir

        # Count the number of artifacts to transpile.  This excludes artifacts
        # that are generated using `lib_from_bin_artifact`.  If there's only
        # one transpiled artifact, we put it at the top level of the output
        # directory as a non-virtual workspace root.
        num_transpiled_artifacts = sum(1 for a in cfg.transpile.artifacts
            if a.lib_from_bin_artifact is None)

        artifact_code = {}
        for i, art_cfg in enumerate(cfg.transpile.artifacts):
            art_name = art_cfg.name
            if art_cfg.lib_from_bin_artifact is None:
                compile_commands = self.cc_custom(c_code, artifact = art_name)
                if num_transpiled_artifacts > 1:
                    subdir = art_cfg.name
                else:
                    subdir = '.'
                n_op_transpile = self.transpile_cc_op(
                    c_code,
                    compile_commands,
                    artifact=i,
                    subdir=subdir,
                    src_loc_annotations=src_loc_annotations,
                    refactor_transforms=refactor_transforms,
                    hayroll=hayroll,
                )
                if n_op_transpile.rust_code is None:
                    print(f'error: transpile of {art_name} failed', file=sys.stderr)
                    return None
                art_code = mvir.node(n_op_transpile.rust_code)

                # Patch Cargo.toml before building and testing.  This makes sure we
                # test the code that will actually be used, and also gives
                # `patch_cargo_toml` a chance to fix the c2rust-bitflags dependency if
                # needed.
                art_code = self.patch_cargo_toml(art_code, name = art_name)

                # Add `-lcrypto` or similar flags if needed.
                if len(art_cfg.system_libs) > 0:
                    art_code = self.patch_build_rs(art_code, libs = art_cfg.system_libs)

            else:
                base_code = artifact_code[art_cfg.lib_from_bin_artifact]
                art_code = self.generate_lib_from_bin_cargo_toml(
                        base_code, art_name, subdir = art_name)

            artifact_code[art_name] = art_code

        all_files = {}
        path_origin = {}
        for art_name, art_code in artifact_code.items():
            for path, file in art_code.files.items():
                assert path not in all_files, \
                    f'artifacts {path_origin[path]!r} and {art_name!r} ' \
                    f'both contain file {path!r}'
                all_files[path] = file
                path_origin[path] = art_name
        code = TreeNode.new(mvir, files = all_files)

        code = self.patch_cargo_toml_workspace(code)

        # Note: the toolchain upgrade must run after c2rust-refactor, since
        # that tool only supports an older version of Rust.
        code = self.patch_upgrade_toolchain(code)

        if not self.cargo_check_json_op(code).passed:
            print('error: build failed after transpile')
            return None
        if not self.test(code, c_code):
            print('error: tests failed after transpile')
            return None
        return code

    @step
    def transpile_cc_op(
        self,
        n_c_code: TreeNode,
        n_cc: FileNode,
        artifact: str | int | None = None,
        subdir: str = '',
        src_loc_annotations: bool = False,
        refactor_transforms: tuple[str, ...] = (),
        hayroll: bool = False,
    ) -> TranspileOpNode:
        if "reorganize_definitions" in refactor_transforms:
            assert src_loc_annotations, (
                "reorganize_definitions requires src loc annotations"
            )
        if hayroll:
            assert len(refactor_transforms) == 0, (
                "refactor_transforms are not supported with hayroll yet"
            )

        if hayroll:
            # Hack: edit compile_commands.json to include `arguments` field
            import json, shlex
            j = n_cc.body_json()
            for x in j:
                if 'command' in x and 'arguments' not in x:
                    x['arguments'] = shlex.split(x['command'])
            n_cc = FileNode.new(self.mvir, json.dumps(j))

        cfg, mvir = self.cfg, self.mvir
        art_cfg = cfg.transpile.artifact(artifact)
        # Require a consistent sandbox path for this because it references
        # `compile_commands.json`, which may include absolute paths.
        with run_sandbox(cfg, mvir, require_consistent_path = True) as sb:
            output_path = cfg.relative_path(os.path.join(cfg.transpile.output_dir, subdir))

            sb.checkout(n_c_code)
            sb.checkout_file(COMPILE_COMMANDS_PATH, n_cc)

            # Create each directory mentioned in compile_commands.json, since
            # c2rust may assume that they already exist.
            j = n_cc.body_json()
            sb_dir = sb.join()
            cc_dirs = {os.path.relpath(x['directory'], sb_dir)
                for x in j if 'directory' in x}
            for d in cc_dirs:
                sb.run(['mkdir', '-p', d])

            # Run c2rust-transpile
            if not hayroll:
                sb.run(['mkdir', '-p', output_path])

                c2rust_cmd = [
                    "c2rust",
                    "transpile",
                    sb.join(COMPILE_COMMANDS_PATH),
                    "--output-dir",
                    sb.join(output_path),
                    "--emit-build-files",
                ]
                if src_loc_annotations:
                    c2rust_cmd += [
                        "--reorganize-definitions",
                        "--disable-refactoring",
                    ]
                if art_cfg.bin_main is not None:
                    c2rust_cmd.extend((
                        '--binary', art_cfg.bin_main,
                        '--thin-binaries',
                        ))
                exit_code, logs = sb.run(c2rust_cmd)

                for transform in refactor_transforms:
                    if exit_code == 0:
                        c2rust_refactor_cmd = [
                            "c2rust",
                            "refactor",
                            "--cargo",
                            "--rewrite-mode",
                            "inplace",
                            transform,
                        ]
                        new_exit_code, new_logs = sb.run(
                            c2rust_refactor_cmd, cwd=output_path
                        )
                        exit_code = new_exit_code
                        logs += new_logs

                if exit_code == 0:
                    new_exit_code, new_logs = sb.run(["cargo", "clean"], cwd=output_path)
                    exit_code = new_exit_code
                    logs += new_logs

            else:
                project_dir_rel = cfg.relative_path(art_cfg.hayroll_project_dir)

                # Setting `--project-dir` explicitly prevents Hayroll from
                # including various ancestor directories as intermediate
                # modules.  We want it to translate `src/lib.c` to `src/lib.rs`
                # rather than `foo/bar/baz/src/lib.rs` because overly long file
                # paths sometimes confuse weaker LLMs.
                c2rust_cmd = [
                        'hayroll',
                        sb.join(COMPILE_COMMANDS_PATH),
                        sb.join(output_path),
                        '--project-dir', project_dir_rel,
                        ]
                # hayroll already has c2rust-transpile emit src loc annotations.
                if art_cfg.bin_main is not None:
                    c2rust_cmd.extend((
                        '--binary', art_cfg.bin_main,
                        '--thin-binaries',
                        ))
                exit_code, logs = sb.run(c2rust_cmd)

                if exit_code == 0:
                    exit_code, logs2 = sb.run([
                        'find', sb.join(output_path), '-name', '*.*.*', '-delete',
                    ])
                    logs = b'\n\n'.join((logs, logs2))

            if exit_code == 0:
                n_rust_code = sb.commit_dir(output_path)
            else:
                n_rust_code = None
            n_rust_code_id = n_rust_code.node_id() if n_rust_code is not None else None

        n_op = TranspileOpNode.new(
            mvir,
            body = logs,
            compile_commands = n_cc.node_id(),
            c_code = n_c_code.node_id(),
            cmd = c2rust_cmd,
            exit_code = exit_code,
            rust_code = n_rust_code_id,
            )
        mvir.set_tag('op_history', n_op.node_id(), n_op.kind)

        if exit_code != 0:
            # TODO: proper log parsing
            print(logs.decode())
        print('c2rust process %s with code %d:\n%s' % (
            'succeeded' if n_op.exit_code == 0 else 'failed', n_op.exit_code, n_op.cmd))

        return n_op

    @step
    def patch_cargo_toml(self, code: TreeNode, name: str | None = None) -> TreeNode:
        n_op = self.patch_cargo_toml_op(code, name = name)
        new_code = self.mvir.node(n_op.new_code)
        return new_code

    @step
    def patch_cargo_toml_op(self, code: TreeNode, name: str | None = None) -> EditOpNode:
        cfg, mvir = self.cfg, self.mvir

        if name is None:
            name = cfg.project_name

        cargo_toml_paths = [k for k in code.files.keys()
                if os.path.basename(k) == 'Cargo.toml']
        assert len(cargo_toml_paths) == 1, (
                f'expected only 1 Cargo.toml in transpiler output, but got {cargo_toml_paths}')
        cargo_toml_path, = cargo_toml_paths
        cargo_toml = mvir.node(code.files[cargo_toml_path])

        t = toml.loads(cargo_toml.body_str())

        if 'bin' in t:
            kind = 'bin'
            t['package']['name'] = name
            assert isinstance(t['bin'], list)
            assert len(t['bin']) == 1
            t['bin'][0]['name'] = name
        else:
            kind = 'lib'
            t['package']['name'] = name
            t['lib']['name'] = name
            t['lib']['crate-type'] = ['cdylib']

        new_files = code.files.copy()
        new_files[cargo_toml_path] = FileNode.new(mvir, toml.dumps(t)).node_id()
        new_code = TreeNode.new(mvir, files = new_files)

        n_op = EditOpNode.new(
            mvir,
            old_code = code.node_id(),
            new_code = new_code.node_id(),
            body = f'patch Cargo.toml (kind = {kind})',
        )
        mvir.set_tag('op_history', n_op.node_id(), n_op.kind + ' patch_cargo_toml')
        return n_op

    @step
    def generate_lib_from_bin_cargo_toml(
        self,
        base_code: TreeNode,
        name: str,
        subdir: str,
    ) -> TreeNode:
        cfg, mvir = self.cfg, self.mvir

        if name is None:
            name = cfg.project_name

        base_cargo_toml_paths = [k for k in base_code.files.keys()
                if os.path.basename(k) == 'Cargo.toml']
        assert len(base_cargo_toml_paths) == 1, (
            f'expected only 1 Cargo.toml in transpiler output, but got {base_cargo_toml_paths}')
        base_cargo_toml_path, = base_cargo_toml_paths
        base_cargo_dir = os.path.dirname(base_cargo_toml_path)
        base_cargo_toml = mvir.node(base_code.files[base_cargo_toml_path])

        new_cargo_dir = cfg.relative_path(os.path.join(cfg.transpile.output_dir, subdir))
        new_cargo_toml_path = os.path.join(new_cargo_dir, 'Cargo.toml')

        t = toml.loads(base_cargo_toml.body_str())

        t['package']['name'] = name

        # The base Cargo.toml will have a `lib` containing all the relevant
        # code, and a `bin` that wraps it and calls `lib::main`.  We discard
        # the `bin` section, and read out the `lib` so we can create a modified
        # version of it.
        t_lib = t['lib']
        del t['bin']

        # Use the baseline `lib` section to create the `lib` section for the
        # derived artifact.
        base_cargo_dir_rel = os.path.relpath(base_cargo_dir, new_cargo_dir)
        t['lib'] = {
            'path': os.path.join(base_cargo_dir_rel, t_lib['path']),
            'name': name,
            'crate-type': ['cdylib'],
        }

        new_files = {
            new_cargo_toml_path: FileNode.new(mvir, toml.dumps(t)).node_id(),
        }
        base_build_rs_path = os.path.join(base_cargo_dir, 'build.rs')
        if base_build_rs_path in base_code.files:
            new_build_rs_path = os.path.join(new_cargo_dir, 'build.rs')
            new_files[new_build_rs_path] = base_code.files[base_build_rs_path]
        new_code = TreeNode.new(mvir, files = new_files)

        return new_code

    @step
    def patch_cargo_toml_workspace(self, code: TreeNode) -> TreeNode:
        n_op = self.patch_cargo_toml_workspace_op(code)
        new_code = self.mvir.node(n_op.new_code)
        return new_code

    @step
    def patch_cargo_toml_workspace_op(self, code: TreeNode) -> EditOpNode:
        cfg, mvir = self.cfg, self.mvir

        workspace_dir = cfg.relative_path(cfg.transpile.output_dir)
        workspace_cargo_toml_path = os.path.join(workspace_dir, 'Cargo.toml')

        cargo_toml_paths = [k for k in code.files.keys()
                if os.path.basename(k) == 'Cargo.toml']

        all_t = {path: toml.loads(mvir.node(code.files[path]).body_str())
             for path in cargo_toml_paths}

        # Remove workspace sections from all Cargo.toml files
        for t in all_t.values():
            t.pop('workspace', None)

        members = [os.path.relpath(os.path.dirname(path), workspace_dir)
            for path in cargo_toml_paths
            if path != workspace_cargo_toml_path]

        if workspace_cargo_toml_path in code.files:
            # Add workspace options to the existing Cargo.toml
            t = all_t[workspace_cargo_toml_path]
            t['workspace'] = {
                'members': members,
                'default-members': ['.'] + members,
            }
        else:
            # Generate a virtual workspace manifest
            all_t[workspace_cargo_toml_path] = {
                'workspace': {
                    'members': members,
                    'default-members': members,
                },
            }

        # With several codegen units, rustc may give a small unexported fn several addresses.
        profiles = all_t[workspace_cargo_toml_path].setdefault('profile', {})
        for profile in ('dev', 'release'):
            profiles.setdefault(profile, {})['codegen-units'] = 1

        new_files = code.files.copy()
        for path, t in all_t.items():
            new_files[path] = FileNode.new(mvir, toml.dumps(t)).node_id()

        # Add a rust-toolchain.toml to the top-level workspace if needed.
        workspace_toolchain_path = os.path.join(workspace_dir, 'rust-toolchain.toml')
        if workspace_toolchain_path not in code.files:
            toolchain_paths = [k for k in code.files.keys()
                    if os.path.basename(k) == 'rust-toolchain.toml']
            if len(toolchain_paths) > 0:
                # All toolchain files must be identical.
                toolchain_file_id = code.files[toolchain_paths[0]]
                assert all(code.files[path] == toolchain_file_id
                    for path in toolchain_paths)
                # Copy the toolchain file into the new workspace root.
                new_files[workspace_toolchain_path] = toolchain_file_id

        new_code = TreeNode.new(mvir, files = new_files)

        n_op = EditOpNode.new(
            mvir,
            old_code = code.node_id(),
            new_code = new_code.node_id(),
            body = f'patch Cargo.toml files to create workspace',
        )
        mvir.set_tag('op_history', n_op.node_id(), n_op.kind + ' patch_cargo_toml_workspace')
        return n_op

    @step
    def patch_build_rs(self, code: TreeNode, libs: list[str]) -> TreeNode:
        n_op = self.patch_build_rs_op(code, libs)
        new_code = self.mvir.node(n_op.new_code)
        return new_code

    @step
    def patch_build_rs_op(self, code: TreeNode, libs: list[str]) -> EditOpNode:
        cfg, mvir = self.cfg, self.mvir

        # Look only for the build script next to `Cargo.toml`.  A C file named
        # `build.c` is transpiled to `src/build.rs`, which is not one.
        cargo_toml_paths = [k for k in code.files.keys()
                if os.path.basename(k) == 'Cargo.toml']
        assert len(cargo_toml_paths) == 1, (
                f'expected only 1 Cargo.toml in transpiler output, but got {cargo_toml_paths}')
        cargo_toml_path, = cargo_toml_paths
        build_rs_path = os.path.join(os.path.dirname(cargo_toml_path), 'build.rs')
        assert build_rs_path in code.files, (
                f'expected {build_rs_path} in transpiler output')
        build_rs = mvir.node(code.files[build_rs_path])

        new_build_rs_lines = ['fn main() {']
        for lib in libs:
            new_build_rs_lines.append(f'    println!("cargo:rustc-link-lib={lib}");')
        new_build_rs_lines.append('}\n')
        new_build_rs_src = '\n'.join(new_build_rs_lines)

        new_files = code.files.copy()
        new_files[build_rs_path] = FileNode.new(mvir, new_build_rs_src).node_id()
        new_code = TreeNode.new(mvir, files = new_files)

        n_op = EditOpNode.new(
            mvir,
            old_code = code.node_id(),
            new_code = new_code.node_id(),
            body = f'patch build.rs (libs = {libs})',
        )
        mvir.set_tag('op_history', n_op.node_id(), n_op.kind + ' patch_build_rs')
        return n_op

    @step
    def patch_upgrade_toolchain(self, code: TreeNode) -> TreeNode:
        """
        Patch `rust-toolchain.toml` and `.rs` files to make the project build
        with a newer toolchain.  c2rust-transpile outputs code for a 2023
        toolchain by default, but find-unsafe2 uses a newer 2026 toolchain;
        this upgrades the project to work with the latter.

        This is necessary because c2rust-transpile now outputs calls to the
        strict provenance APIs, which were renamed in 2024, making the
        transpiler output incompatible with find-unsafe2.  Upgrading to the
        newer toolchain (and renaming the strict provenance calls in the
        process) allows find-unsafe2 to work on the transpiled code.

        The `core::ffi::VaList` API was also redesigned in 2025-26, so
        definitions of variadic functions are rewritten to the new API.
        """
        n_op = self.patch_upgrade_toolchain_op(code)
        new_code = self.mvir.node(n_op.new_code)
        return new_code

    @step
    def patch_upgrade_toolchain_op(self, code: TreeNode) -> EditOpNode:
        cfg, mvir = self.cfg, self.mvir

        new_files = {}
        for path, file_id in code.files.items():
            if path.endswith('.rs'):
                file = mvir.node(file_id)
                old_src = file.body_str()
                new_src = upgrade_toolchain_rust_src(old_src)
                new_file = FileNode.new(mvir, new_src)
                new_file_id = new_file.node_id()

            elif path.endswith('rust-toolchain.toml'):
                file = mvir.node(file_id)
                OLD_TOOLCHAIN = 'nightly-2023-04-15'
                NEW_TOOLCHAIN = 'nightly-2026-08-02'
                old_src = file.body_str()
                assert OLD_TOOLCHAIN in old_src, f'old toolchain toml = {old_src!r}'
                new_src = old_src.replace(OLD_TOOLCHAIN, NEW_TOOLCHAIN)
                new_file = FileNode.new(mvir, new_src)
                new_file_id = new_file.node_id()

            else:
                new_file_id = file_id

            new_files[path] = new_file_id

        new_code = TreeNode.new(mvir, files = new_files)

        n_op = EditOpNode.new(
            mvir,
            old_code = code.node_id(),
            new_code = new_code.node_id(),
            body = f'patch to upgrade toolchain',
        )
        mvir.set_tag('op_history', n_op.node_id(), n_op.kind + ' patch_upgrade_toolchain')
        return n_op

    @step
    def test(self, code: TreeNode, c_code: TreeNode) -> bool:
        n = self.test_op(code, c_code)
        return n.exit_code == 0

    @step
    def test_op(self, code: TreeNode, c_code: TreeNode) -> TestResultNode:
        test_cmd = self.cfg.test_command
        if test_cmd is None:
            test_cmd = 'true'
        n = analysis.run_tests(self.cfg, self.mvir, code, c_code, test_cmd)
        return n

    @step
    def compare_observation_tests_op(
        self,
        old_code: TreeNode,
        new_code: TreeNode,
        c_code: TreeNode
    ) -> CompareObservationTestsAnalysisNode:
        return analysis.compare_observation_tests(self.cfg, self.mvir, old_code, new_code, c_code)

    @step
    def cargo_fix(self, code: TreeNode) -> TreeNode:
        n = self.cargo_fix_op(code)
        return self.mvir.node(n.new_code)

    @step
    def cargo_fix_op(self, code: TreeNode) -> CargoFixOpNode:
        return analysis.cargo_fix(self.cfg, self.mvir, code)

    @step
    def cargo_check_json(self, code: TreeNode) -> list[dict]:
        n = self.cargo_check_json_op(code)
        n_json = self.mvir.node(n.json)
        return n_json.body_json()

    @step
    def cargo_check_json_op(self, code: TreeNode) -> CargoCheckJsonAnalysisNode:
        n = analysis.cargo_check_json(self.cfg, self.mvir, code)
        return n

    @step
    def inline_errors(self, code: TreeNode) -> TreeNode:
        n = self.inline_errors_op(code)
        return self.mvir.node(n.new_code)

    @step
    def inline_errors_op(self, code: TreeNode) -> CargoCheckJsonAnalysisNode:
        n_check_op = self.cargo_check_json_op(code)
        n_check_json = self.mvir.node(n_check_op.json)
        n = analysis.inline_errors(self.cfg, self.mvir, code, n_check_json)
        return n

    @step
    def count_unsafe(self, n_code: TreeNode) -> int:
        n_find_unsafe = self.find_unsafe_op(n_code)
        j_unsafe = n_find_unsafe.body_json()
        unsafe_count = sum(
            len(file_info.get('internal_unsafe_fns', [])) +
            len(file_info.get('fns_containing_unsafe', [])) +
            len(file_info.get('statics_containing_unsafe', [])) +
            len(file_info.get('mutable_statics', [])) +
            len(file_info.get('global_macro_invocations_containing_unsafe', [])) +
            len(file_info.get('macro_definitions_containing_unsafe', []))
            for file_info in j_unsafe.values())
        print('%d unsafe functions remaining' % unsafe_count)
        return unsafe_count

    @step
    def find_unsafe_op(self, n_code: TreeNode) -> FindUnsafeAnalysisNode:
        return analysis.find_unsafe(self.cfg, self.mvir, n_code)

    @step
    def count_unsafe2(self, n_code: TreeNode) -> int:
        total = sum(j['total_unsafe'] for j in self.find_unsafe2_json_dicts(n_code))
        print('%d unsafe operations remaining' % total)
        return total

    @step
    def find_unsafe2_json(self, n_code: TreeNode) -> TreeNode:
        n_op = self.find_unsafe2_op(n_code)
        return self.mvir.node(n_op.unsafe_json)

    def find_unsafe2_json_files(self, n_code: TreeNode) -> list[FileNode]:
        n_json = self.find_unsafe2_json(n_code)
        return [self.mvir.node(file_id) for file_id in n_json.files.values()]

    def find_unsafe2_json_dicts(self, n_code: TreeNode) -> list[dict]:
        return [f.body_json() for f in self.find_unsafe2_json_files(n_code)]

    @step
    def find_unsafe2_op(self, n_code: TreeNode) -> FindUnsafe2AnalysisNode:
        return analysis.find_unsafe2(self.cfg, self.mvir, n_code)

    @step
    def check_unsafe2_op(
            self, n_code: TreeNode, n_unsafe_json: TreeNode) -> CheckUnsafe2AnalysisNode:
        return analysis.check_unsafe2(self.cfg, self.mvir, n_code, n_unsafe_json)

    @step
    def compare_unsafe2_op(
            self, n_old_code: TreeNode, n_new_code: TreeNode) -> CheckUnsafe2AnalysisNode:
        n_find_op = self.find_unsafe2_op(n_old_code)
        n_unsafe_json = self.mvir.node(n_find_op.unsafe_json)
        return self.check_unsafe2_op(n_new_code, n_unsafe_json)

    @step
    def llm_safety(
        self,
        n_code: TreeNode,
        prompt: Callable[..., str] = prompts.llm_safety,
    ) -> TreeNode:
        n_new_code, n_op_llm = self.llm_safety_op(n_code, prompt = prompt)
        return n_new_code

    @step
    def llm_safety_op(
        self,
        n_code: TreeNode,
        prompt: Callable[..., str] = prompts.llm_safety,
    ) -> tuple[TreeNode, LlmOpNode]:
        return llm.run_rewrite(
                self.cfg, self.mvir, prompt, n_code,
                glob_filter = self.cfg.src_globs)

    @step
    def llm_gepa(
        self,
        n_code: TreeNode,
        prompt: str,
    ) -> TreeNode:
        n_new_code, _ = llm.run_rewrite(
            self.cfg, self.mvir, prompt.format, n_code,
            glob_filter = self.cfg.src_globs,
            separate_system_prompt = True
        )
        return n_new_code

    @step
    def llm_repair(self, n_code: TreeNode, n_op_test: TestResultNode) -> TreeNode:
        n_new_code, n_op_llm = self.llm_repair_op(n_code, n_op_test)
        return n_new_code

    @step
    def llm_repair_op(self, n_code: TreeNode,
            n_op_test: TestResultNode) -> tuple[TreeNode, LlmOpNode]:
        return llm.run_rewrite(
                self.cfg, self.mvir, prompts.llm_repair_tests, n_code,
                glob_filter = self.cfg.src_globs,
                format_kwargs = {'test_output': n_op_test.body_str()},
                think = True)

    @step
    def llm_repair_compile(
        self,
        n_code: TreeNode,
        n_op_check: CargoCheckJsonAnalysisNode,
    ) -> TreeNode:
        n_new_code, n_op_llm = self.llm_repair_compile_op(n_code, n_op_check)
        return n_new_code

    @step
    def llm_repair_compile_op(
        self,
        n_code: TreeNode,
        n_op_check: CargoCheckJsonAnalysisNode,
    ) -> tuple[TreeNode, LlmOpNode]:
        n_json = self.mvir.node(n_op_check.json)
        json_errors = n_json.body_json()
        stderr = ''.join(j['message']['rendered']
            for j in json_errors if j.get('reason') == 'compiler-message')
        return llm.run_rewrite(
                self.cfg, self.mvir, prompts.llm_repair_compile, n_code,
                glob_filter = self.cfg.src_globs,
                format_kwargs = {'stderr': stderr},
                think = True)

    @step
    def llm_repair_safety(
        self,
        n_code: TreeNode,
        n_op_check: CargoCheckJsonAnalysisNode,
    ) -> TreeNode:
        n_new_code, n_op_llm = self.llm_repair_safety_op(n_code, n_op_check)
        return n_new_code

    @step
    def llm_repair_safety_op(
        self,
        n_code: TreeNode,
        n_op_check: CheckUnsafe2AnalysisNode,
    ) -> tuple[TreeNode, LlmOpNode]:
        return llm.run_rewrite(
                self.cfg, self.mvir, prompts.llm_repair_safety, n_code,
                glob_filter = self.cfg.src_globs,
                format_kwargs = {'logs': n_op_check.body_str()},
                think = True)

    @step
    def split_ffi(self, n_tree: TreeNode) -> TreeNode:
        op = self.split_ffi_op(n_tree)
        return self.mvir.node(op.new_code)

    @step
    def split_ffi_op(self, n_tree: TreeNode) -> SplitFfiOpNode:
        cfg, mvir = self.cfg, self.mvir

        rust_path_rel = cfg.relative_path(cfg.transpile.output_dir)

        with run_sandbox(cfg, mvir) as sb:
            sb.checkout(n_tree)

            exit_code, logs = sb.run(['split_ffi_entry_points', sb.join(rust_path_rel)])

            if exit_code == 0:
                exit_code, logs2 = sb.run([
                    'cargo', 'fmt', '--manifest-path',
                    sb.join(rust_path_rel, 'Cargo.toml')])

                # `cargo fmt` sometimes fails with an internal error about
                # being unable to remove trailing whitespace (see issue #146).
                # We log the error in that case and then suppress it.
                if exit_code != 0:
                    logs2 += f'\n`cargo fmt` failed with code {exit_code}\n'.encode()
                    exit_code = 0

                logs = b'\n\n'.join((logs, logs2))

            if exit_code == 0:
                exit_code, logs2 = sb.run(['rm', '-rfv', sb.join(rust_path_rel, 'target')])
                logs = b'\n\n'.join((logs, logs2))

            if exit_code == 0:
                n_new_tree = sb.commit_dir(rust_path_rel)
            else:
                # TODO: record exit code in the `Node`, like `transpile_cc_op` does
                raise CrispError(
                    f'split_ffi_entry_points failed (exit code = {exit_code})\n'
                    f'logs:\n{logs.decode("utf-8", errors="replace")}')

        n_op = SplitFfiOpNode.new(
                mvir,
                old_code = n_tree.node_id(),
                new_code = n_new_tree.node_id(),
                body = logs,
                )
        mvir.set_tag('op_history', n_op.node_id(), n_op.kind)

        return n_op

    @step
    def split(self, n_code: TreeNode, root_file: str | None = None) -> CrateNode:
        n_op = self.split_op(n_code, root_file = root_file)
        return self.mvir.node(n_op.crate_out)

    @step
    def split_op(self, n_code: TreeNode, root_file: str | None = None) -> SplitOpNode:
        return analysis.split_rust(self.cfg, self.mvir, n_code, root_file = root_file)

    @step
    def merge(self, n_code: TreeNode, n_crate: CrateNode) -> TreeNode:
        n_op = self.merge_op(n_code, n_crate)
        return self.mvir.node(n_op.code_out)

    @step
    def merge_op(self, n_code: TreeNode, n_crate: CrateNode) -> MergeOpNode:
        return analysis.merge_rust(self.cfg, self.mvir, n_code, n_crate)

    @step
    def related_decls_op(
        self,
        n_code: TreeNode,
        query_def_names: list[str] | None = None,
    ) -> RelatedDeclsOpNode:
        return analysis.related_decls(self.cfg, self.mvir, n_code,
            query_def_names = query_def_names)

    def _filter_defs(self, code: TreeNode, f: Callable[[str], bool]) -> CrateNode:
        mvir = self.mvir

        crate = self.split(code)

        crate_erased = CrateNode.new(mvir,
            defs = {k: v for k, v in crate.defs.items() if f(k)})
        return crate_erased

    @step
    def erase_ffi(self, code: TreeNode) -> TreeNode:
        """
        Erase all FFI functions introduced by `split_ffi` from `code`.  They
        can be handled separately and re-inserted using `unerase_ffi`.
        """
        # For now, we assume any function whose name ends with `_ffi` is an FFI
        # entry point introduced by `split_ffi`.  It should be fairly rare for
        # the original C code to use such names itself, since FFI logic is
        # usually in a language-specific adapter rather than the core C
        # library.
        crate_erased = self._filter_defs(code, lambda k: not k.endswith('_ffi'))
        code_erased = self.merge(code, crate_erased)
        return code_erased

    @step
    def extract_ffi_defs(self, code: TreeNode) -> CrateNode:
        """
        Extract FFI function definitions from `code`.
        """
        return self._filter_defs(code, lambda k: k.endswith('_ffi'))

    @step
    def unerase_ffi(self,
            code_old: TreeNode, code_new: TreeNode, crate_ffi: CrateNode) -> TreeNode:
        mvir = self.mvir

        crate_new = self.split(code_new)

        defs_out = crate_new.defs.copy()
        for k, v in crate_ffi.defs.items():
            if k in defs_out:
                raise CrispError(f'{k!r} is present in both the ffi and non-ffi inputs')
            defs_out[k] = v
        crate_out = CrateNode.new(mvir, defs = defs_out)

        code_out = self.merge(code_old, crate_out)
        return code_out

    @step
    def llm_safety_no_ffi(self, orig_code: TreeNode) -> TreeNode:
        main_code = self.erase_ffi(orig_code)
        # TODO: alternate safety prompt
        new_main_code = self.llm_safety(main_code, prompt = prompts.llm_safety_no_ffi)

        orig_sigs = self.extract_sigs(orig_code)
        main_sigs = self.extract_sigs(new_main_code)
        ffi_defs = self.extract_ffi_defs(orig_code)
        new_ffi_defs = self.llm_repair_call_sites(ffi_defs, orig_sigs, main_sigs)

        code = self.unerase_ffi(main_code, new_main_code, new_ffi_defs)
        return code

    @step
    def extract_sigs(self, code: TreeNode) -> CrateNode:
        cfg, mvir = self.cfg, self.mvir
        n_op = self.related_decls_op(code)
        return mvir.node(n_op.sigs_out)

    @step
    def llm_repair_call_sites(
        self,
        ffi_defs: CrateNode,
        old_sigs: CrateNode,
        new_sigs: CrateNode,
    ) -> CrateNode:
        cfg, mvir = self.cfg, self.mvir

        ffi_defs_list = [mvir.node(v) for k,v in ffi_defs.defs.items() if k.endswith('_ffi')]
        if len(ffi_defs_list) == 0:
            return CrateNode.new(mvir, defs = {})
        ffi_file = FileNode.new(mvir, '\n\n'.join(d.body_str() for d in ffi_defs_list))
        ffi_tree = TreeNode.new(mvir, files = {'ffi.rs': ffi_file.node_id()})

        old_sigs_str = '\n'.join(mvir.node(v).body_str() for v in old_sigs.defs.values())
        new_sigs_str = '\n'.join(mvir.node(v).body_str() for v in new_sigs.defs.values())

        new_ffi_tree, _llm_op = llm.run_rewrite(
                cfg, mvir, prompts.llm_repair_call_sites, ffi_tree,
                format_kwargs = dict(
                    old_sigs = old_sigs_str,
                    new_sigs = new_sigs_str,
                ))

        # `new_ffi_tree` has a flat module structure; all FFI functions have
        # been renamed to be at top level, e.g. `foo::bar_ffi` -> `bar_ffi`.
        # We need to move these back to their respective paths.
        new_ffi_crate_renamed = self.split(new_ffi_tree, root_file = 'ffi.rs')
        new_ffi_defs_dct = {}
        for k in ffi_defs.defs.keys():
            _, _, def_name = k.rpartition('::')
            if def_name in new_ffi_crate_renamed.defs:
                new_ffi_defs_dct[k] = new_ffi_crate_renamed.defs[def_name]
            else:
                print(f'warning: LLM omitted FFI def {def_name!r}')
                # Copy the original version of this FFI function.  This will
                # likely cause a compile error, which `llm_repair_compile` will
                # try to fix.
                new_ffi_defs_dct[k] = ffi_defs.defs[k]
        new_ffi_defs = CrateNode.new(mvir, defs = new_ffi_defs_dct)

        return new_ffi_defs

    @step
    def agent_warning_cleanup(self, n_code: TreeNode, n_c_code: TreeNode) -> TreeNode:
        """Keep one cleanup only if it reduces warnings and passes tests."""
        cfg, mvir = self.cfg, self.mvir
        cargo_dir = cfg.relative_path(cfg.transpile.output_dir)

        def warnings(code):
            check = self.cargo_check_json_op(code)
            if not check.passed:
                raise CrispError('warning cleanup build failed', check)
            return [item['message']['rendered']
                for item in mvir.node(check.json).body_json()
                if item.get('reason') == 'compiler-message'
                    and item['message']['level'] == 'warning']

        before = warnings(n_code)
        if not before:
            return n_code
        diagnostics = TreeNode.new(mvir, files={
            'COMPILER_WARNINGS.txt': FileNode.new(mvir, '\n'.join(before)).node_id()})
        prompt = prompts.warning_cleanup(cargo_dir_path = cargo_dir)
        candidate, _ = agent.run_rewrite(cfg, mvir, prompt, cfg.models.agent_warning_cleanup,
            n_code, extra_code={'c_code': n_c_code, 'warnings': diagnostics},
            clean_cmds=[['cargo', 'clean', '--manifest-path',
                os.path.join(cargo_dir, 'Cargo.toml')]],
            effort='xhigh')
        if (candidate.node_id() == n_code.node_id()
                or len(warnings(candidate)) >= len(before)):
            return n_code
        # Cleanup output is the safety loop's baseline, so the unsafe checker doesn't apply.
        if not self.test(candidate, n_c_code):
            return n_code
        if not self.do_ffi_review(n_code, candidate)[0]:
            return n_code
        return candidate

    def http_build_app_for_tests(
        self,
        n_orig_code: TreeNode,
        n_test_code: TreeNode | None,
    ):
        """Provide the same test command to test generators and rewriters."""
        from fastapi import Response

        def build_app(asb, app):
            @app.post('/crisp/run_tests')
            def run_tests():
                code = asb.get_output('code')
                try:
                    ops = (
                        self.test_op(code, n_test_code),
                        self.compare_observation_tests_op(n_orig_code, code, n_test_code),
                    )
                except Exception as e:
                    traceback.print_exc()
                    return Response(f'{type(e).__name__}: {e}',
                        media_type = 'text/plain', status_code = 500)
                body = b'\n\n'.join(f' === Part {i + 1} ===\n'.encode() + op.body()
                    for i, op in enumerate(ops))
                return Response(body, media_type = 'text/plain',
                    status_code = 200 if all(op.passed for op in ops) else 400)

        return build_app

    @step
    def agent_gen_tests(
        self,
        n_code: TreeNode,
        n_c_code: TreeNode,
        plan: StepPlan,
        n_orig_code: TreeNode | None = None,
    ) -> TreeNode:
        """Extend a step's differential coverage without changing implementation code."""
        cfg, mvir = self.cfg, self.mvir
        cargo_dir = cfg.relative_path(cfg.transpile.output_dir)
        if n_orig_code is None:
            n_orig_code = n_code

        test_paths = CrispTestPaths.from_config(cfg)

        prompt = prompts.plan_step_gen_tests(
            cargo_dir_path = cargo_dir,
            c_dir_path = test_paths.c,
            test_dir_path = test_paths.suite,
            description = plan.description,
            goals = [g.to_cbor() for g in plan.goals],
            details = [mvir.node(n).body_str() for n in plan.details],
            relevant_code = plan.relevant_code(self.find_unsafe2_json_dicts(n_code)),
        )
        candidate, _ = agent.run_rewrite(cfg, mvir, prompt, cfg.models.agent_loop, n_code,
            extra_code = {'c_code': n_c_code},
            clean_cmds = [
                ['cargo', 'clean', '--manifest-path', os.path.join(cargo_dir, 'Cargo.toml')],
            ],
            http_build_app = self.http_build_app_for_tests(n_orig_code, n_c_code),
        )
        if candidate is None:
            raise CrispError('test generator failed to produce any code')

        def implementation_files(code):
            return {p: n for p, n in code.files.items()
                if not Path(p).is_relative_to(test_paths.suite)}

        if implementation_files(candidate) != implementation_files(n_code):
            raise CrispError(f'test generator modified files outside {test_paths.suite}/')

        op = self.compare_observation_tests_op(n_orig_code, candidate, n_c_code)
        if op.exit_code != 0:
            raise CrispError('generated differential tests failed', op)
        return candidate

    @step
    def agent_safety(
        self,
        n_code: TreeNode,
        n_test_code: TreeNode | None,
        # Incremental planning documents.
        n_plans: TreeNode | None,
        # If set, provide `cfg.test_command` to the agent, if it's available.
        provide_test_cmd: bool = True,
        prompt_suffix: str | None = None,
        target_goal: AgentTarget = AgentTargetOther(),
        # Reference for observation tests; may precede earlier refactorings.
        n_orig_code: TreeNode | None = None,
    ) -> tuple[TreeNode, TreeNode]:
        cfg, mvir = self.cfg, self.mvir
        cargo_dir = cfg.relative_path(cfg.transpile.output_dir)

        if n_orig_code is None:
            n_orig_code = n_code

        test_paths = CrispTestPaths.from_config(cfg)
        has_differential_tests = any(Path(p).is_relative_to(test_paths.tests)
            for p in n_code.files)
        if provide_test_cmd and (cfg.test_command is not None or has_differential_tests):
            after_refactoring_instruction = prompts.agent_after_refactoring_run_tests()
        else:
            after_refactoring_instruction = prompts.agent_after_refactoring_build()

        extra_code = {}
        if n_test_code is not None:
            extra_code['tests'] = n_test_code

        prompt = prompts.agent_safety(
            cargo_dir_path = cargo_dir,
            after_refactoring_instruction = after_refactoring_instruction,
            target_goal = target_goal.prompt(),
            has_incremental_plans = n_plans is not None,
        )
        if prompt_suffix is not None:
            prompt = f'{prompt}\n\n{prompt_suffix}'

        def mk_response(body, ok = True, status = None):
            from fastapi import Response
            if status is None:
                status = 200 if ok else 400
            return Response(content = body, media_type = "text/plain",
                status_code = status)

        def op_response(op):
            return mk_response(op.body(), op.passed)

        def build_app(asb, app):
            # NB: because these are `def` rather than `async def`, they run on
            # a thread pool managed by FastAPI, rather than on the main thread.
            # For now we're just hoping this doesn't cause a problem.  If it
            # does in the future, we can modify `crisp.http_server` to run the
            # HTTP server in a background thread, and communicate back to the
            # main thread what operations to perform.

            self.http_build_app_for_tests(n_orig_code, n_test_code)(asb, app)

            @app.post('/crisp/check_unsafe2')
            def check_unsafe2():
                code = asb.get_output('code')
                try:
                    unsafe_json = self.find_unsafe2_json(n_code)
                    op = self.check_unsafe2_op(code, unsafe_json)
                except Exception as e:
                    traceback.print_exc()
                    return mk_response(f'{type(e).__name__}: {e}', status = 500)
                return op_response(op)

            @app.post('/crisp/ffi_review')
            def ffi_review():
                new_code = asb.get_output('code')
                try:
                    op = self.ffi_review_op(n_code, new_code)
                    if op is None:
                        # No FFI functions were modified.
                        return mk_response('No changes required review.')
                    report = mvir.node(op.report)
                except Exception as e:
                    traceback.print_exc()
                    return mk_response(f'{type(e).__name__}: {e}', status = 500)
                return mk_response(report.body(), op.passed)

        return agent.run_rewrite(cfg, mvir, prompt, self.cfg.models.agent_loop, n_code,
            extra_code = extra_code,
            planning_files = n_plans,
            unsafe_json = self.find_unsafe2_json(n_code),
            clean_cmds = [
                ['cargo', 'clean', '--manifest-path', os.path.join(cargo_dir, 'Cargo.toml')],
            ],
            find_unsafe2_json_dir = analysis.UNSAFE_JSON_DIR,
            find_unsafe2_src_dir = cargo_dir,
            http_build_app = build_app,
        )

    @step
    def ffi_review_op(
        self,
        n_old_code: TreeNode,
        n_new_code: TreeNode,
    ) -> CodexReviewAnalysisNode | None:
        """
        Run FFI review for the change from `n_old_code` to `n_new_code`.  If no
        FFI functions were modified, this returns `None`.
        """
        cfg, mvir = self.cfg, self.mvir

        old_defs = self.extract_ffi_defs(n_old_code).defs
        new_defs = self.extract_ffi_defs(n_new_code).defs
        if old_defs == new_defs:
            return None

        cargo_dir = cfg.relative_path(cfg.transpile.output_dir)
        prompt = prompts.ffi_review(cargo_dir_path = cargo_dir)
        prompt = FileNode.new(mvir, prompt)
        return analysis.ffi_review(cfg, mvir,
                n_old_code, n_new_code, prompt)

    @step
    def do_ffi_review(
        self,
        n_old_code: TreeNode,
        n_new_code: TreeNode,
    ) -> tuple[bool, str | None]:
        """
        Diff-triggered FFI review: if the change touched any FFI entry point,
        have a reviewer agent check it against the FFI entry point rules.
        Returns `(passed, report)`; `report` is the reviewer's findings when
        the change is rejected, or `None` if there is no usable report.
        """
        n_op = self.ffi_review_op(n_old_code, n_new_code)

        if n_op is None:
            # No change to FFI defs
            return True, None

        if n_op.passed:
            return True, None
        else:
            report = self.mvir.node(n_op.report).body_str()
            return False, report if report.strip() else None

    @step
    def agent_safety_no_tests(
        self,
        n_code: TreeNode,
        n_plans: TreeNode,
    ) -> tuple[TreeNode, TreeNode]:
        return self.agent_safety(n_code, None, n_plans, provide_test_cmd = False)


    @step
    def do_validate_and_repair(
        self,
        n_old_code: TreeNode,
        n_new_code: TreeNode,
        n_test_code: TreeNode,
    ) -> TreeNode | None:
        """
        Validate `n_new_code`.  If it fails validation, try to repair it.
        Returns a version that passes validation (after zero or more repair
        attempts), or `None` if no passing version was found.
        """
        for repair_try in range(3):
            try:
                n_op_unsafe = self.compare_unsafe2_op(n_old_code, n_new_code)
                if n_op_unsafe.exit_code != 0:
                    # Unsafe check failed, so try to repair it.  If repair
                    # succeeds, we proceed to the next check; otherwise, we try
                    # again from the start of the loop.
                    n_new_code = self.llm_repair_safety(n_new_code, n_op_unsafe)

                    n_op_unsafe = self.compare_unsafe2_op(n_old_code, n_new_code)
                    if n_op_unsafe.exit_code != 0:
                        # If we failed to fix the unsafety, don't bother trying to
                        # build or run tests.  This still counts as a repair
                        # attempt.
                        continue

                n_op_check = self.cargo_check_json_op(n_new_code)
                if not n_op_check.passed:
                    n_new_code = self.llm_repair_compile(n_new_code, n_op_check)

                    n_op_check = self.cargo_check_json_op(n_new_code)
                    if not n_op_check.passed:
                        continue

                n_op_test = self.test_op(n_new_code, n_test_code)
                if n_op_test.exit_code != 0:
                    n_new_code = self.llm_repair(n_new_code, n_op_test)

                    n_op_test = self.test_op(n_new_code, n_test_code)
                    if n_op_test.exit_code != 0:
                        continue

                # All validation steps passed, so return the new version.
                return n_new_code

            except CrispError as e:
                print(f'repair attempt {repair_try} failed: {e}')
                traceback.print_exc()

        # None of the new versions passed the checks.
        return None

    @step
    def do_safety_step_llm(
        self,
        n_code: TreeNode,
        n_test_code: TreeNode,
        no_ffi: bool = False,
    ) -> TreeNode | None:
        """
        Run one LLM safety rewriting step.  Returns a new version that passes
        validation (as in `do_validate_and_repair`), or `None` if no passing
        version was found.
        """
        self.fuel.use()

        if no_ffi:
            n_new_code = self.llm_safety_no_ffi(n_code)
        else:
            n_new_code = self.llm_safety(n_code)

        return self.do_validate_and_repair(n_code, n_new_code, n_test_code)

    @step
    def do_safety_plan_agent(
        self,
        n_code: TreeNode,
        n_test_code: TreeNode,
    ) -> tuple[TreeNode | None, TreeNode | None]:
        cfg, mvir = self.cfg, self.mvir
        cargo_dir = cfg.relative_path(cfg.transpile.output_dir)

        extra_code = {}
        if n_test_code is not None:
            # In planning mode, we do provide the entire C code to the planner
            # since that might increase the quality of the plan. However, if
            # we later run the safety loop in `agent_sim_no_tests` mode the
            # safety agent will not have access to the C code, and the plan
            # might contain references to it. This might confuse the agent and
            # break the `agent_sim_no_tests` mode.
            # TODO: un-break that mode somehow (without hiding the C code).
            extra_code['c_code'] = n_test_code

        prompt = prompts.agent_plan(cargo_dir_path = cargo_dir)
        return agent.run_rewrite(cfg, mvir, prompt, self.cfg.models.agent_plan, n_code,
            extra_code = extra_code,
            unsafe_json = self.find_unsafe2_json(n_code),
            planning_files = None,
            effort = 'high',
            codex_agents=agent.PLANNING_CODEX_AGENTS,
            clean_cmds = [
                ['cargo', 'clean', '--manifest-path', os.path.join(cargo_dir, 'Cargo.toml')],
            ],
            find_unsafe2_json_dir = analysis.UNSAFE_JSON_DIR,
            find_unsafe2_src_dir = cargo_dir,
        )

    @step
    def do_safety_step_agent(
        self,
        n_code: TreeNode,
        n_test_code: TreeNode,
        n_plans: TreeNode,
        prompt_suffix: str | None = None,
        target_goal: AgentTarget = AgentTargetOther(),
    ) -> tuple[TreeNode | None, TreeNode | None, str | None]:
        self.fuel.use()

        n_new_code, n_plans = self.agent_safety(n_code, n_test_code, n_plans,
            prompt_suffix = prompt_suffix,
            target_goal = target_goal)
        # The change must pass tests, must not regress any unsafe count, and
        # must not break the FFI entry point rules.
        n_op_test = self.test_op(n_new_code, n_test_code)
        n_op_diff_test = self.compare_observation_tests_op(n_code, n_new_code, n_test_code)
        n_op_unsafe = self.compare_unsafe2_op(n_code, n_new_code)
        if (n_op_test.exit_code != 0 or n_op_diff_test.exit_code != 0
                or n_op_unsafe.exit_code != 0):
            return None, None, None
        ffi_ok, ffi_report = self.do_ffi_review(n_code, n_new_code)
        if not ffi_ok:
            # Surface the reviewer's report so the caller can feed it back
            # into the next attempt's prompt.
            return None, None, ffi_report
        return n_new_code, n_plans, None

    @step
    def do_safety_step_agent_sim_no_tests(
        self,
        n_code: TreeNode,
        n_test_code: TreeNode,
        n_plans: TreeNode,
    ) -> tuple[TreeNode | None, TreeNode | None]:
        self.fuel.use()

        # Don't provide the test code, so the agent can't
        # accidentally find the tests.  Note this has the side
        # effect of not providing the original C code, since we
        # don't currently distinguish test code from the rest of
        # the C code.
        n_new_code, n_plans = self.agent_safety_no_tests(n_code, n_plans)
        n_op_check = self.cargo_check_json_op(n_new_code)
        n_op_unsafe = self.compare_unsafe2_op(n_code, n_new_code)
        if not (n_op_check.passed and n_op_unsafe.exit_code == 0):
            return None, None
        if not self.do_ffi_review(n_code, n_new_code)[0]:
            return None, None

        # `agent_sim_no_tests` simulates the mode where no tests are
        # available and the only success criteria that CRISP can
        # check are whether the code builds or not.  We actually do
        # run the tests here, but if the accepted `n_code` ever
        # fails the tests, we bail out, on the assumption that
        # actually running CRISP with no tests on this input would
        # cause it to produce non-working code.
        n_op_test = self.test_op(n_new_code, n_test_code)
        assert n_op_test.exit_code == 0, \
            f'agent output failed tests: {n_op_test}'

        return n_new_code, n_plans

    def http_build_app_for_plan_step(
        self,
        n_code: TreeNode,
        accepted_plans: list[list[StepPlan]],
    ):
        cfg, mvir = self.cfg, self.mvir

        def parse_plans(
            ec: ValidateErrorCollector,
            j_plans: list[dict],
        ) -> list[StepPlan] | None:
            if not isinstance(j_plans, list):
                ec.err_msg('expected `StepPlan[]` at top level')
                return None

            # Check basic validity of the filter
            plans = []
            plans_ok = True
            for i, j_plan in enumerate(j_plans):
                with ec.context(lambda: f'in plan {i}'):
                    # Before parsing the whole plan, parse each goal in
                    # isolation.  This lets us give a more specific error if
                    # one of them fails.
                    goals_ok = True
                    if 'goals' not in j_plan:
                        ec.err_msg('missing key `goals`')
                        plans_ok = False
                        continue
                    for j, j_goal in enumerate(j_plan['goals']):
                        with ec.context(lambda: f'in goal {j}'):
                            try:
                                goal = StepGoal.from_cbor(j_goal)
                            except KeyError as e:
                                ec.err(e)
                                goals_ok = False
                            # If `goal.validate` fails, the goal JSON can
                            # still be parsed (so we don't set `goals_ok` to
                            # false, and go ahead with parsing `j_plan`), but
                            # it has some other issues that should be reported.
                            goal.validate(ec)
                    if goals_ok:
                        plans.append(StepPlan.from_cbor(j_plan))
                    else:
                        plans_ok = False

            if not plans_ok:
                # Don't continue.  `plans` indices may not match the indices
                # from the original JSON at this point.
                return None

            unsafe_json = self.find_unsafe2_json_dicts(n_code)
            for i, plan in enumerate(plans):
                with ec.context(lambda: f'in plan {i}'):
                    for j, goal in enumerate(plan.goals):
                        with ec.context(lambda: f'in goal {j}'):
                            try:
                                next(goal._iter_matching_items(unsafe_json))
                            except StopIteration:
                                ec.err_msg('goal filters matched no items')

                            try:
                                next(goal._iter_matching_items_with_cost(unsafe_json))
                            except StopIteration:
                                ec.err_msg(f'no matching items had key {goal.key!r}')

                            count = goal.count(unsafe_json)
                            if count <= goal.max_count:
                                ec.err_msg('goal is already achieved (count <= max_count)')

            return plans

        def build_app(asb, app):
            from fastapi import Request, Response

            @app.post('/crisp/submit_step_plan')
            async def submit_step_plan(request: Request):
                ec = ValidateErrorCollector()
                try:
                    plans = parse_plans(ec, await request.json())
                except (ValidateError, TypeError) as e:
                    ec.err(e)
                errs = ec.errors
                if len(errs) == 0:
                    assert plans is not None
                    accepted_plans.append(plans)
                    return Response('Plan accepted.\n', media_type = 'text/plain')
                else:
                    return Response('\n'.join(errs) + '\n',
                        status_code = 400, media_type = 'text/plain')

        return build_app

    def plan_step_common(
        self,
        n_code: TreeNode,
        n_c_code: TreeNode,
        prompt: str,
    ) -> tuple[FileNode, list[StepPlan]]:
        cfg, mvir = self.cfg, self.mvir

        all_items = set()
        for j in self.find_unsafe2_json_dicts(n_code):
            all_items.update(j['fns'].keys())
            all_items.update(j['types'].keys())
        all_items_input = agent.Input(
            '\n'.join(sorted(all_items)) + '\n',
            path = 'ALL_ITEMS.txt',
            git_ignore = True,
        )

        accepted_plans = []

        n_op, outputs = agent.run_agent_for_workflow(
            cfg, mvir, prompt,
            inputs = {
                'code': agent.Input(n_code),
                # Provided so the planner can consult the original C if needed.
                'c_code': agent.Input(n_c_code),
                'unsafe_json': agent.Input(self.find_unsafe2_json(n_code), git_ignore = True),
                'all_items': all_items_input,
            },
            output_filters = {
                'plan': lambda p: p in ('SAFETY_PLAN.md',),
            },
            model = cfg.models.agent_plan,
            codex_agents = agent.PLANNING_CODEX_AGENTS,
            env = {
                'FIND_UNSAFE2_JSON_DIR':
                    os.path.join('%%SANDBOX_ROOT%%', analysis.UNSAFE_JSON_DIR),
            },
            http_build_app = self.http_build_app_for_plan_step(
                n_code, accepted_plans),
        )

        plan_files = outputs['plan'].files
        if 'SAFETY_PLAN.md' not in plan_files:
            raise CrispError('planner failed to produce SAFETY_PLAN.md')
        n_detail = mvir.node(plan_files['SAFETY_PLAN.md'])

        if len(accepted_plans) == 0:
            raise CrispError('planner never successfully submitted a step plan')

        return (n_detail, accepted_plans[-1])

    @step
    def plan_step_init(
        self,
        n_code: TreeNode,
        n_c_code: TreeNode,
        prev_step_blockers: list[tuple[str, str]],
    ) -> tuple[FileNode, list[StepPlan]]:
        cfg, mvir = self.cfg, self.mvir
        cargo_dir = cfg.relative_path(cfg.transpile.output_dir)
        prompt = prompts.plan_step_init(
            cargo_dir_path = cargo_dir,
            prev_step_blockers = prev_step_blockers,
        )

        return self.plan_step_common(n_code, n_c_code, prompt)

    @step
    def plan_step_subdivide(
        self,
        n_code: TreeNode,
        n_c_code: TreeNode,
        plan: StepPlan,
        relevant_code: dict,
        prev_step_blockers: list[tuple[str, str]],
    ) -> tuple[FileNode, list[StepPlan]]:
        cfg, mvir = self.cfg, self.mvir

        cargo_dir = cfg.relative_path(cfg.transpile.output_dir)
        prompt = prompts.plan_step_subdivide(
            cargo_dir_path = cargo_dir,
            description = plan.description,
            goals = [g.to_cbor() for g in plan.goals],
            details = [mvir.node(n).body_str() for n in plan.details],
            relevant_code = relevant_code,
            prev_step_blockers = prev_step_blockers,
        )

        return self.plan_step_common(n_code, n_c_code, prompt)

