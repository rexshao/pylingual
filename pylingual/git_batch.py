from __future__ import annotations

import multiprocessing
import os
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from git import Repo

from pylingual.decompiler import decompile
from pylingual.utils.version import PythonVersion


@dataclass(frozen=True)
class BatchDecompileResult:
    source_path: Path
    output_path: Path
    success: bool
    success_rate: float | None = None
    error: str | None = None


def _terminate_executor(executor: ProcessPoolExecutor):
    processes = getattr(executor, "_processes", None)
    manager_thread = getattr(executor, "_executor_manager_thread", None)
    active_processes = [process for process in (
        processes or {}).values() if process is not None]

    executor.shutdown(wait=False, cancel_futures=True)

    if not active_processes:
        return

    for process in active_processes:
        if process.is_alive():
            process.terminate()

    if manager_thread is not None:
        manager_thread.join(timeout=5)

    for process in active_processes:
        if process.is_alive():
            process.kill()

    if manager_thread is not None and manager_thread.is_alive():
        manager_thread.join(timeout=5)

    for process in active_processes:
        process.join(timeout=1)


def _iter_pending_diff_paths(repo: Repo) -> Iterable[Path]:
    seen: set[Path] = set()

    for diff in repo.index.diff(None):
        for candidate in (diff.b_path, diff.a_path):
            if candidate is not None:
                path = Path(candidate)
                if path not in seen:
                    seen.add(path)
                    yield path

    for untracked in repo.untracked_files:
        path = Path(untracked)
        if path not in seen:
            seen.add(path)
            yield path


def _resolve_repo(input_dir: Path) -> tuple[Repo, Path, Path]:
    repo = Repo(input_dir, search_parent_directories=True)
    repo_root = Path(repo.working_tree_dir).resolve()
    input_dir = input_dir.resolve()

    try:
        input_dir.relative_to(repo_root)
    except ValueError as exc:
        raise ValueError(
            f"Input directory {input_dir} is not inside git repository {repo_root}") from exc

    return repo, repo_root, input_dir


def _collect_changed_pyc_files(input_dir: Path) -> list[Path]:
    repo, repo_root, input_dir = _resolve_repo(input_dir)

    changed_files: list[Path] = []
    for relative_path in _iter_pending_diff_paths(repo):
        absolute_path = (repo_root / relative_path).resolve()
        if not absolute_path.is_file() or absolute_path.suffix != ".pyc":
            continue
        try:
            absolute_path.relative_to(input_dir)
        except ValueError:
            continue
        changed_files.append(absolute_path)

    return sorted(set(changed_files))


def _stage_decompile_success(repo: Repo, repo_root: Path, source_path: Path, output_path: Path):
    paths_to_add: list[str] = []
    for path in (source_path, output_path):
        resolved_path = path.resolve()
        try:
            relative_path = resolved_path.relative_to(repo_root)
        except ValueError:
            continue
        paths_to_add.append(relative_path.as_posix())

    if paths_to_add:
        repo.index.add(paths_to_add)


def _decompile_changed_file(
    source_path: Path,
    output_path: Path,
    config_file: Path | None,
    version: str | PythonVersion | None,
    top_k: int,
    trust_lnotab: bool,
    pycdc: bool
) -> BatchDecompileResult:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        print('[decompile]', pycdc,source_path)
        
        if pycdc:
            import subprocess
            process = subprocess.Popen(['./pycdc', source_path, '-o', output_path], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            stdout, stderr = process.communicate()
            if process.returncode != 0:
                print(stdout)
                return BatchDecompileResult(source_path=source_path, output_path=output_path, success=False, error=stderr)
            return BatchDecompileResult(
                source_path=source_path,
                output_path=output_path,
                success=True,
                success_rate=1,
            )
        else:
            result = decompile(
                pyc=source_path,
                save_to=output_path,
                config_file=config_file,
                version=version,
                top_k=top_k,
                trust_lnotab=trust_lnotab,
            )
    except Exception as exc:
        print(exc)
        return BatchDecompileResult(source_path=source_path, output_path=output_path, success=False, error=str(exc))

    return BatchDecompileResult(
        source_path=source_path,
        output_path=output_path,
        success=True,
        success_rate=result.calculate_success_rate(),
    )


def decompile_git_changes(
    input_dir: str | Path,
    output_dir: str | Path,
    *,
    max_workers: int | None = None,
    config_file: str | Path | None = None,
    version: str | PythonVersion | None = None,
    top_k: int = 10,
    trust_lnotab: bool = False,
    pycdc: bool = False
) -> list[BatchDecompileResult]:
    """
    Decompile all changed or newly added .pyc files under a git-tracked input directory.

    Files are discovered from unstaged diffs plus untracked files, then written
    to output_dir while preserving their relative paths from input_dir. After a
    successful decompilation, the source .pyc and output .py are staged when
    they are inside the repository so reruns skip files with no new changes.
    """
    input_path = Path(input_dir).resolve()
    output_path = Path(output_dir).resolve()
    config_path = Path(config_file).resolve(
    ) if config_file is not None else None
    repo, repo_root, input_path = _resolve_repo(input_path)

    if not input_path.is_dir():
        raise NotADirectoryError(
            f"Input directory does not exist: {input_path}")

    output_path.mkdir(parents=True, exist_ok=True)

    changed_files = _collect_changed_pyc_files(input_path)
    if not changed_files:
        return []

    worker_count = max_workers or os.cpu_count() or 1
    if worker_count < 1:
        raise ValueError(f"max_workers must be at least 1, got {worker_count}")

    tasks = [
        (
            source_path,
            output_path /
            source_path.relative_to(input_path).with_suffix(".py"),
            config_path,
            version,
            top_k,
            trust_lnotab,
            pycdc,
        )
        for source_path in changed_files
    ]

    if worker_count == 1:
        results = []
        for task in tasks:
            result = _decompile_changed_file(*task)
            if result.success:
                _stage_decompile_success(
                    repo, repo_root, result.source_path, result.output_path)
            results.append(result)
        return results

    ctx = multiprocessing.get_context("spawn")
    results: list[BatchDecompileResult] = []
    executor = ProcessPoolExecutor(max_workers=worker_count, mp_context=ctx)
    try:
        futures = [executor.submit(_decompile_changed_file, *task)
                   for task in tasks]
        for future in as_completed(futures):
            result = future.result()
            if result.success:
                _stage_decompile_success(
                    repo, repo_root, result.source_path, result.output_path)
            results.append(result)
    except KeyboardInterrupt:
        _terminate_executor(executor)
        raise
    finally:
        executor.shutdown(wait=True, cancel_futures=False)

    return sorted(results, key=lambda item: item.source_path)
