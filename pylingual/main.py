from typing import TYPE_CHECKING
import click
import logging
import platform
import subprocess
import os
import shutil
from pathlib import Path

from pylingual.equivalence_check import TestResult
import pylingual.utils.ascii_art as ascii_art
from pylingual.utils.generate_bytecode import CompileError
from pylingual.utils.version import PythonVersion, supported_versions
from pylingual.utils.tracked_list import TrackedList, SEGMENTATION_STEP, TRANSLATION_STEP, CFLOW_STEP, CORRECTION_STEP
from pylingual.utils.lazy import lazy_import
from pylingual.decompiler import decompile
from pylingual.git_batch import decompile_git_changes

import rich
from rich.align import Align
from rich.console import Group
from rich.live import Live
from rich.logging import RichHandler
from rich.progress import Progress, TextColumn, BarColumn, TaskProgressColumn, TimeElapsedColumn
from rich.rule import Rule
from rich.status import Status
from rich.theme import Theme
from rich.table import Table

if TYPE_CHECKING:
    import transformers
else:
    lazy_import("transformers")

logger = logging.getLogger(__name__)


class DefaultDecompileGroup(click.Group):
    def resolve_command(self, ctx: click.Context, args: list[str]):
        if args:
            cmd = self.get_command(ctx, args[0])
            if cmd is None and not args[0].startswith("-"):
                fallback = self.get_command(ctx, "decompile")
                if fallback is not None:
                    return "decompile", fallback, args
        return super().resolve_command(ctx, args)


def configure_console(quiet: bool):
    rich.reconfigure(markup=False, emoji=False, quiet=quiet,
                     theme=Theme({"logging.keyword": "yellow not bold"}))
    console = rich.get_console()
    log_handler = RichHandler(console=console, rich_tracebacks=True)
    logging.basicConfig(level="INFO", format="%(message)s",
                        datefmt="[%X]", handlers=[log_handler], force=True)
    return console, log_handler


def print_header():
    console = rich.get_console()
    console.rule()
    console.print(Align(ascii_art.PYLINGUAL_ART, "center"),
                  style="royal_blue1", highlight=False)
    console.print(ascii_art.PYLINGUAL_SUBHEADER, justify="center")
    console.rule()


def print_result(title: str, results: list[TestResult]):
    table = Table(title=title)
    table.add_column("Code Object")
    table.add_column("Success")
    table.add_column("Message")
    for r in results:
        if isinstance(r, CompileError):
            continue
        table.add_row(r.names(), "Success" if r.success else "Failure",
                      r.message, style="red" if not r.success else "")
    if table.rows:
        rich.get_console().print(table, justify="center")


@click.group(
    cls=DefaultDecompileGroup,
    invoke_without_command=True,
    context_settings={"help_option_names": [
        "-h", "--help"], "ignore_unknown_options": True, "allow_extra_args": True},
)
@click.pass_context
def main(ctx: click.Context):
    if ctx.invoked_subcommand is not None:
        return
    if not ctx.args:
        click.echo(ctx.get_help())
        return
    decompile_command.main(
        args=ctx.args, prog_name=ctx.info_name, standalone_mode=False)


@main.command(name="decompile", help="End to end pipeline to decompile Python bytecode into source code.")
@click.argument("files", nargs=-1)
@click.option("-o", "--out-dir", default=None, type=Path, help="The directory to export results to.", metavar="PATH")
@click.option("-c", "--config-file", default=None, type=Path, help="Config file for model information.", metavar="PATH")
@click.option("-v", "--version", default=None, type=PythonVersion, help="Python version of the .pyc, default is auto detection.", metavar="VERSION")
@click.option("-k", "--top-k", default=10, type=int, help="Maximum number of additional segmentations to consider.", metavar="INT")
@click.option("-q", "--quiet", is_flag=True, default=False, help="Suppress console output.")
@click.option("--trust-lnotab", is_flag=True, default=False, help="Use the lnotab for segmentation instead of the segmentation model.")
@click.option("--init-pyenv", is_flag=True, default=False, help="Install pyenv before decompiling.")
def decompile_command(files: list[str], out_dir: Path | None, config_file: Path | None, version: PythonVersion | None, top_k: int, trust_lnotab: bool, init_pyenv: bool, quiet: bool):
    console, log_handler = configure_console(quiet)

    if not init_pyenv and not files:
        click.echo(click.get_current_context().get_help())
        return

    print_header()

    if init_pyenv and (not install_pyenv() or not files):
        return

    if out_dir:
        Path(out_dir).mkdir(parents=True, exist_ok=True)

    progress = Progress(
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TaskProgressColumn(),
        TimeElapsedColumn(),
    )
    status = Status("Initializing...")

    # extend TrackedList to update progress bars
    def init(self):
        self.task = next(
            x for x in progress.tasks if x.description == self.name)
        self.task.total = len(self.x) + 1
        progress.start_task(self.task.id)

    TrackedList.init = init
    TrackedList.progress = lambda self, i: progress.advance(self.task.id, i)
    # the step is not done until the TrackedList is deleted
    TrackedList.__del__ = lambda self: progress.advance(self.task.id, 9e999)

    n = len(files)
    with Live(Group(Rule(), status, progress), transient=True, console=console, refresh_per_second=12.5) as live:
        transformers.logging.disable_default_handler()
        transformers.logging.add_handler(log_handler)
        progress.add_task(SEGMENTATION_STEP, start=False)
        progress.add_task(TRANSLATION_STEP, start=False)
        progress.add_task(CFLOW_STEP, start=False)
        progress.add_task(CORRECTION_STEP, start=False)
        for i, file in enumerate(files):
            for task in progress.tasks:
                progress.reset(task.id, start=False)
            pyc_path = Path(file)
            log_handler.keywords = [file, pyc_path.name, pyc_path.with_suffix(
                ".py").name, "decompiled_" + pyc_path.with_suffix(".py").name]
            status.update(f"Decompiling {pyc_path} ({i + 1} / {n})")
            if not pyc_path.exists():
                raise FileNotFoundError(f"pyc file {pyc_path} does not exist")

            try:
                result = decompile(
                    pyc=pyc_path,
                    save_to=Path(
                        f"{out_dir}/{pyc_path.with_suffix('.py').name}" if out_dir else f"decompiled_{pyc_path.with_suffix('.py').name}"),
                    config_file=Path(config_file) if config_file else None,
                    version=version,
                    top_k=top_k,
                    trust_lnotab=trust_lnotab,
                )
                pyc = result.original_pyc
                print_result(
                    f"Equivalence Results for {pyc.pyc_path.name if pyc.pyc_path else repr(pyc)}", result.equivalence_results)
            except Exception:
                live.stop()
                logger.exception(f"Failed to decompile {pyc_path}")
            console.rule()


@main.command(name="batch", help="Decompile changed or newly added .pyc files under an input directory tracked by git.")
@click.argument("input_dir", type=Path)
@click.argument("output_dir", type=Path)
@click.option("-j", "--max-workers", default=None, type=int, help="Number of worker processes to run in parallel.", metavar="INT")
@click.option("-c", "--config-file", default=None, type=Path, help="Config file for model information.", metavar="PATH")
@click.option("-v", "--version", default=None, type=PythonVersion, help="Python version of the .pyc, default is auto detection.", metavar="VERSION")
@click.option("-k", "--top-k", default=10, type=int, help="Maximum number of additional segmentations to consider.", metavar="INT")
@click.option("-q", "--quiet", is_flag=True, default=False, help="Suppress console output.")
@click.option("--trust-lnotab", is_flag=True, default=False, help="Use the lnotab for segmentation instead of the segmentation model.")
@click.option("--init-pyenv", is_flag=True, default=False, help="Install pyenv before decompiling.")
@click.option('--pycdc', is_flag=True, default=False, help="use pycdc")
def batch_command(input_dir: Path, output_dir: Path, max_workers: int | None, config_file: Path | None, version: PythonVersion | None, top_k: int, trust_lnotab: bool, init_pyenv: bool, quiet: bool, pycdc: bool):
    configure_console(quiet)

    print_header()

    if init_pyenv and not install_pyenv():
        return

    results = decompile_git_changes(
        input_dir=input_dir,
        output_dir=output_dir,
        max_workers=max_workers,
        config_file=config_file,
        version=version,
        top_k=top_k,
        trust_lnotab=trust_lnotab,
        pycdc=pycdc
    )

    if not results:
        logger.info(
            f"No changed or newly added .pyc files found under {input_dir}")
        return

    success_count = sum(1 for result in results if result.success)
    failure_count = len(results) - success_count
    logger.info(
        f"Processed {len(results)} file(s) with {success_count} success(es) and {failure_count} failure(s)")

    failures = [result for result in results if not result.success]
    if not failures:
        return

    table = Table(title="Batch Failures")
    table.add_column("Source")
    table.add_column("Output")
    table.add_column("Error")
    for result in failures:
        table.add_row(str(result.source_path), str(
            result.output_path), result.error or "Unknown error", style="red")
    rich.get_console().print(table, justify="center")


def install_pyenv():
    if shutil.which("pyenv") is not None:
        logger.warning(
            "pyenv seems to already be installed, ignoring --init-pyenv...")
        return True
    cmd = "curl -fsSL https://pyenv.run | bash"
    if platform.system() == "Windows":
        cmd = r'''powershell.exe -Command "Invoke-WebRequest -UseBasicParsing -Uri 'https://raw.githubusercontent.com/pyenv-win/pyenv-win/master/pyenv-win/install-pyenv-win.ps1' -OutFile './install-pyenv-win.ps1'; &'./install-pyenv-win.ps1'"'''
    elif platform.system() not in ["Linux", "Darwin"] and not click.confirm("pyenv is probably not supported on your operating system. Continue?", default=False):
        return False
    if not click.confirm(f"pyenv will be installed with the following command:\n\n\t{cmd}\n\nContinue?", default=True):
        return False
    if subprocess.run(cmd, shell=True).returncode != 0:
        logger.error("pyenv install failed, exiting...")
        return False
    os.environ["PATH"] = f"{os.environ.get('PYENV_ROOT', os.path.expanduser('~/.pyenv'))}/bin:{os.environ['PATH']}"
    which_pyenv = shutil.which("pyenv")
    if which_pyenv is None:
        logger.error("Could not find pyenv, exiting...")
        return False
    versions = click.prompt(
        "Enter comma-separated Python versions to install (leave empty to install all supported versions)",
        value_proc=lambda s: [PythonVersion(x) for x in s.split(
            ",")] if isinstance(s, str) else s,
        default=supported_versions,
        show_default=False,
    )
    if subprocess.run([which_pyenv, "install", *map(str, versions)]).returncode != 0:
        logger.error("Error installing Python versions, exiting...")
        return False
    return True


if __name__ == "__main__":
    main()
