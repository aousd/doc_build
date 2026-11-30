#! /usr/bin/env python3
import argparse
import copy
import contextlib
import inspect
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import types
from pathlib import Path
from datetime import date
from typing import Dict, Optional, Union

from doc_build.ast_diff import diff_ast_files
from doc_build.diff_colors import (
    DIFF_SECTION_DEL_PALE_RED,
    DIFF_SECTION_INS_PALE_GREEN,
    DIFF_WORD_DEL_RED,
    DIFF_WORD_INS_GREEN,
)
from doc_build.utils import git as git_utils

try:
    import yaml
except ImportError:
    sys.exit("Please install the PyYAML package: pip install PyYAML")


# Allow Python3.10
@contextlib.contextmanager
def contextlib_chdir(path):
    old_dir = os.getcwd()
    try:
        os.chdir(path)
        yield
    finally:
        os.chdir(old_dir)

# The output format for the published aousd_core_spec.md file.  We want it to be
# in a widely / known format, that still has a decent set of extensions to
# enable features used in these documents, so we again go with `gfm`.
MARKDOWN_OUTPUT_FORMAT = "gfm"

MARKDOWN_FORMAT = "markdown-hard_line_breaks"
COMBINED_SPEC_BASENAME = "combined_spec"
COMBINED_SPEC_FILENAME = f"{COMBINED_SPEC_BASENAME}.md"

DIFF_BEFORE_FILENAME_TEMPLATE = "{base}.before_{from_short}"
DIFF_AFTER_FILENAME_TEMPLATE = "{base}.after_{to_short}"
DIFF_DIFF_FILENAME_TEMPLATE = "{base}.diff_{from_short}_to_{to_short}"

# PDF quality-gate defaults (aousd/doc_build#100). Single source of truth shared
# by the CLI (argparse `default=`) and programmatic callers that don't go through
# argparse (e.g. the diff self-test passes a SimpleNamespace), so the two paths
# cannot drift apart.
# Table-of-contents depth. Same single-source-of-truth pattern as the gate
# defaults above, so the CLI and programmatic callers cannot drift apart.
DEFAULT_TOC_DEPTH = 6

# Multiple of an SVG's intrinsic pixel size at which it is rasterised for the DOCX.
DEFAULT_DOCX_SVG_SCALE = 3

GATE_DEFAULT_NO_CHECK_GLYPHS = False
GATE_DEFAULT_CHECK_OVERFLOW = False
GATE_DEFAULT_OVERFLOW_THRESHOLD_PT = 1.0


class _ZeroToTwoArgsAction(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        if values is not None and hasattr(values, "__len__") and len(values) > 2:
            raise argparse.ArgumentError(
                self, f"{option_string} takes 0 to 2 arguments, got {len(values)}"
            )
        setattr(namespace, self.dest, values)


class Logger:

    def __log(self, msg, *args, **kwargs):
        print(msg, *args, **kwargs)
        return self

    def __call__(self, msg, *args, **kwargs):
        return self.__log(msg, *args, **kwargs)

    def __lshift__(self, msg):
        return self.__log(msg)


log = Logger()


# --- PDF quality gate (aousd/doc_build#100) -------------------------------
# tectonic reports two classes of rendering defect that doc_build historically
# either suppressed (Overfull \hbox) or let scroll past unnoticed (Missing
# character). Both silently degrade the published PDF -- content runs off the
# right margin, or a glyph is dropped entirely with no error. These helpers
# surface them, and optionally fail the build.
_OVERFULL_RE = re.compile(r"Overfull \\hbox \(([0-9.]+)pt too wide\)")
# Codepoint as printed by tectonic/XeTeX: U+29F5, 0x302, or TeX hex "302.
_GLYPH_CP_RE = re.compile(r'(?:0x|U\+|")([0-9A-Fa-f]+)')


def _report_pdf_diagnostics(
    overflows,
    missing_glyphs,
    *,
    check_glyphs,
    check_overflow,
    overflow_threshold_pt,
):
    """Report (and optionally fail on) PDF rendering defects tectonic hides.

    ``overflows`` is a list of ``(pt, line)`` for "Overfull \\hbox (Xpt too
    wide)" warnings (content past the right text margin). ``missing_glyphs`` is
    a list of the raw "Missing character"/"could not represent" warning lines
    (characters silently dropped from the PDF).

    By default a missing glyph FAILS the build (silent, meaning-changing
    corruption) while margin overflow is only REPORTED -- pass
    ``check_overflow`` to make overflow fatal too. See aousd/doc_build#100.
    """
    over = sorted(
        ((pt, line) for pt, line in overflows if pt >= overflow_threshold_pt),
        reverse=True,
    )

    if over:
        log(
            f"\n[doc_build] Right-margin overflow: {len(over)} line(s) exceed the "
            f"text width by >= {overflow_threshold_pt}pt (worst {over[0][0]:.1f}pt):",
            file=sys.stderr,
        )
        for pt, line in over[:20]:
            log(f"    {pt:8.2f}pt  {line}", file=sys.stderr)
        if len(over) > 20:
            log(f"    ... and {len(over) - 20} more", file=sys.stderr)

    if missing_glyphs:
        counts = {}
        for line in missing_glyphs:
            m = _GLYPH_CP_RE.search(line)
            key = f"U+{int(m.group(1), 16):04X}" if m else "?"
            counts[key] = counts.get(key, 0) + 1
        summary = ", ".join(f"{k} x{v}" for k, v in sorted(counts.items()))
        log(
            f"\n[doc_build] Missing glyphs (silently dropped from the PDF): "
            f"{len(missing_glyphs)} warning(s) [{summary}]",
            file=sys.stderr,
        )
        for line in missing_glyphs[:20]:
            log(f"    {line}", file=sys.stderr)
        if len(missing_glyphs) > 20:
            log(f"    ... and {len(missing_glyphs) - 20} more", file=sys.stderr)

    failures = []
    if check_glyphs and missing_glyphs:
        failures.append(
            f"{len(missing_glyphs)} missing-glyph warning(s) -- characters were "
            "silently dropped from the PDF"
        )
    if check_overflow and over:
        failures.append(
            f"{len(over)} line(s) overflow the right margin by "
            f">= {overflow_threshold_pt}pt"
        )

    if failures:
        raise SystemExit(
            "[doc_build] PDF quality gate failed (aousd/doc_build#100):\n  - "
            + "\n  - ".join(failures)
            + "\n(pass --no-check-glyphs and/or omit --check-overflow to "
            "downgrade these to warnings)"
        )
    if over or missing_glyphs:
        log(
            "[doc_build] PDF diagnostics reported above (non-fatal).",
            file=sys.stderr,
        )


class ExecCommand:
    def __init__(self, binary_name):
        if binary := shutil.which(binary_name):
            self.binary = binary
        else:
            sys.exit(f"Please install {binary_name}")

    def __run(self, arguments, stderr_processor=None, *args, **kwargs):
        command = [self.binary] + arguments
        if stderr_processor:

            process = subprocess.Popen(
                command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, *args, **kwargs
            )
            std_out, std_err = process.communicate()

            if std_err := std_err.decode("utf-8"):
                stderr_processor(std_err)

            if std_out := std_out.decode("utf-8"):
                log(std_out)
        else:
            subprocess.check_call(command, *args, **kwargs)

        return self

    def __call__(self, arguments, *args, **kwargs):
        return self.__run(arguments, *args, **kwargs)

    def __lshift__(self, arguments):
        return self.__run(arguments)

    def get_output(self, arguments, *args, **kwargs):
        command = [self.binary] + arguments

        return subprocess.check_output(command, *args, **kwargs).decode("utf-8")


pandoc = ExecCommand("pandoc")
tectonic = ExecCommand("tectonic")
git = ExecCommand("git")


def _ensure_windows_wrapper_exe(capture_wrapper: Path, wrapper_exe: Path) -> None:
    """Build the tectonic.exe wrapper via PyInstaller if it does not exist or is stale.

    Rebuilds if wrapper_exe is older than capture_wrapper (the Python source).
    Uses `pixi exec pyinstaller` so PyInstaller need not be a permanent dependency.
    """
    if wrapper_exe.exists() and wrapper_exe.stat().st_mtime >= capture_wrapper.stat().st_mtime:
        return

    import tempfile

    log("Building tectonic.exe wrapper via PyInstaller (one-time setup)...")
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(
            [
                "pixi",
                "exec",
                "pyinstaller",
                "--onefile",
                "--name",
                "tectonic",
                "--distpath",
                str(wrapper_exe.parent),
                "--workpath",
                tmp,
                "--specpath",
                tmp,
                "--noconfirm",
                str(capture_wrapper),
            ],
            check=True,
        )


def _call_wrapped_tectonic(
    pandoc_cmd: list,
    capture_wrapper: Path,
    real_tectonic: str,
    base_env: dict,
    stderr_processor,
    tex_file: Path,
    media_dir: Path,
) -> None:
    """Run pandoc with the tectonic capture wrapper active.

    Constructs the capture environment (TEX_CAPTURE_PATH, TEX_MEDIA_DIR,
    REAL_TECTONIC_PATH) and invokes pandoc.

    On Unix, injects the wrapper directory at the front of PATH so pandoc finds
    our shebang wrapper before the real tectonic.

    On Windows, pandoc ignores PATH and uses the tectonic that ships in the
    same pixi environment directory.  The real tectonic.exe must be inside the
    pixi project (i.e. pixi-managed); we temporarily rename it and drop the
    pre-built wrapper exe in its place, restoring everything via try/finally.
    Raises RuntimeError if the real tectonic is outside the pixi project.
    """
    capture_env = {
        **base_env,
        "TEX_CAPTURE_PATH": str(tex_file),
        "TEX_MEDIA_DIR": str(media_dir),
    }

    if sys.platform != "win32":
        run_env = {
            **capture_env,
            "REAL_TECTONIC_PATH": real_tectonic,
            "PATH": f"{capture_wrapper.parent}{os.pathsep}{capture_env.get('PATH', '')}",
        }
        pandoc(pandoc_cmd, stderr_processor=stderr_processor, env=run_env)
        return

    # Windows: pandoc finds tectonic via its own install directory, not PATH.
    # Resolve both paths before comparing to normalize mixed slashes and case.
    # capture_wrapper is <scripts_root>/tools/tectonic; project root is two levels up.
    pixi_project_root = capture_wrapper.parent.parent.parent.resolve()
    real_path = Path(real_tectonic).resolve()
    try:
        real_path.relative_to(pixi_project_root)
    except ValueError:
        raise RuntimeError(
            f"tectonic binary is outside the pixi project:\n"
            f"  tectonic: {real_path}\n"
            f"  project:  {pixi_project_root}\n"
            "Cannot safely intercept it on Windows."
        )

    wrapper_exe = capture_wrapper.parent / "tectonic.exe"
    _ensure_windows_wrapper_exe(capture_wrapper, wrapper_exe)
    renamed = real_path.with_name("tectonic.original.exe")
    real_path.rename(renamed)
    try:
        shutil.copy2(wrapper_exe, real_path)
        run_env = {**capture_env, "REAL_TECTONIC_PATH": str(renamed)}
        pandoc(pandoc_cmd, stderr_processor=stderr_processor, env=run_env)
    finally:
        real_path.unlink(missing_ok=True)
        renamed.rename(real_path)


class DocBuilder:
    def __init__(self, *, repo_root: Optional[Union[Path, str]] = None):
        super().__init__()
        if repo_root is not None:
            self._repo_root = Path(repo_root)
        else:
            self._repo_root = git_utils.repo_root(cwd=self._get_class_file().parent)

    # MARK: Target Functions
    def build_docs(self, args):
        log(f"Building documentation in {args.output}...")
        if args.clean:
            self.clean_docs(args)

        if args.diff is not None:
            if len(args.diff) == 0:
                latest_tag = git_utils.get_latest_semver_tag(self.get_repo_root())
                if latest_tag is None:
                    raise ValueError(
                        "--diff given with no arguments, but no semver tags (vX.Y.Z) "
                        "were found in the history of HEAD"
                    )
                args.diff = [latest_tag, "HEAD"]
            elif len(args.diff) == 1:
                args.diff.append("HEAD")
            elif len(args.diff) > 2:
                raise ValueError(
                    f"At most 2 arguments for --diff - got {len(args.diff)}"
                )
        args.output.mkdir(parents=True, exist_ok=True)

        if args.heading_case_lint:
            from doc_build.iso_heading_case_lint import check_spec, format_report
            pn_path = args.heading_proper_nouns or self.get_heading_proper_nouns()
            spec_root = self.get_specification_root()
            log(f"\tChecking heading sentence case in {spec_root} ...")
            violations = check_spec(spec_root, proper_nouns_path=pn_path)
            report = format_report(violations, spec_root=spec_root)
            if report:
                log(report)
            else:
                log("\tNo heading case violations found.")

        if args.diff:
            from_ref, to_ref = args.diff[0], args.diff[1]
            diff_md, from_short, to_short = self.generate_combined_diff(
                args, from_ref, to_ref
            )
            base = self.get_file_base_name()
            from_pretty = git_utils.get_ref_pretty_str(from_ref, self.get_repo_root())
            to_pretty = git_utils.get_ref_pretty_str(to_ref, self.get_repo_root())

            # The before/after PDFs are rendered inside generate_combined_diff
            # by a child DocBuilder running against the ref's temporary worktree,
            # so their subtitles pick up the ref's commit hash rather than the
            # parent's working-tree hash. The diff itself is rendered here from
            # the parent because its content is the cross-ref comparison.
            return self._render_combined(
                args,
                combined=diff_md,
                filename=DIFF_DIFF_FILENAME_TEMPLATE.format(base=base, from_short=from_short, to_short=to_short),
                skip_docx=True,
                is_diff=True,
                output_dir=args.output / "diff",
                from_pretty=from_pretty,
                to_pretty=to_pretty,
            )
            # If everything succeeds, we should have an output tree like this
            # (not complete - other intermediate files will exist too...)
            # ├── build
            # │   ├── diff
            # │   │   ├── aousd_doc_build.diff_<fromhash>_to_<tohash>.html,
            # │   │   ├── aousd_doc_build.diff_<fromhash>_to_<tohash>.md
            # │   │   ├── aousd_doc_build.diff_<fromhash>_to_<tohash>.pdf
            # │   │   ├── images
            # │   │   │   ├── ...
            # │   ├── diff_from
            # │   │   ├── aousd_doc_build.before_<fromhash>.html
            # │   │   ├── aousd_doc_build.before_<fromhash>.md
            # │   │   ├── aousd_doc_build.before_<fromhash>.pdf
            # │   │   └── images
            # │   │       ├── ...
            # │   └── diff_to
            # │       ├── aousd_doc_build.after_<tohash>.html
            # │       ├── aousd_doc_build.after_<tohash>.md
            # │       ├── aousd_doc_build.after_<tohash>.pdf
            # │       └── images
            # │           ├── ...
        else:
            combined = self._setup_and_preprocess(args)
            return self._render_combined(args, combined, self.get_file_base_name())

    def _render_combined(
        self,
        args,
        combined,
        filename,
        *,
        skip_docx=False,
        is_diff=False,
        output_dir: Path | None = None,
        from_pretty: Optional[str] = None,
        to_pretty: Optional[str] = None,
    ):
        """Render HTML, PDF, Markdown, and optionally DOCX from a combined markdown file."""
        if output_dir is None:
            output_dir = args.output
        artifacts_dir = self.get_artifacts_dir(output_dir)
        artifacts_dir.mkdir(parents=True, exist_ok=True)

        spec = self.get_metadata_defaults_file()
        subtitle = self.get_subtitle(spec)

        front_page_dir = Path(__file__).resolve().parent / "front_page"
        fonts_dir = Path(__file__).resolve().parent / "fonts"

        # Use paths relative to artifacts_dir (the CWD when pandoc/tectonic
        # runs) so fontspec can locate fonts on any OS without drive-letter
        # issues in absolute paths.
        resolved_artifacts_dir = artifacts_dir.resolve()
        fontpath = Path(os.path.relpath(front_page_dir, resolved_artifacts_dir)).as_posix() + "/"
        dejavufontpath = Path(os.path.relpath(fonts_dir, resolved_artifacts_dir)).as_posix() + "/"

        all_filters = self.get_doc_build_filters()
        if not args.iso_xrefs:
            iso_filter = self.get_filter("iso_xrefs")
            all_filters = [f for f in all_filters if f != iso_filter]
        doc_build_filters = []
        for doc_filter in all_filters:
            doc_build_filters.extend(["-F", doc_filter])

        # Set the cwd to the artifacts dir because it's easier for some filters to work relatively to it.
        # contextlib.chdir restores the previous cwd on exit (even on exception), so on Windows the
        # process doesn't hold a handle to the directory and temp-dir cleanup succeeds.
        with contextlib_chdir(artifacts_dir):
            shared_command = [
                "--defaults",
                spec,
                combined,
                *doc_build_filters,
                "-V",
                f"date={self.get_publication_date(args).isoformat()}",
                "-V",
                f"fontpath={fontpath}",
                "-V",
                f"dejavufontpath={dejavufontpath}",
                "-V",
                f"subtitle={subtitle}",
                "-V",
                "geometry:margin=1in",
                # "geometry:margin=1cm",
                # "-V", "geometry:top=1cm", "-V", "geometry:bottom=2cm", "-V", "geometry:left=1cm", "-V", "geometry:right=1cm",
                "-V",
                # "linestretch=1.0",
                "linestretch=1.25",
                "-V",
                "fontsize=10pt",
                # "-V",
                # "mainfont=DejaVu Serif",
                # "-V",
                # "monofont=DejaVu Sans Mono",
                # "-V",
                # "monofontoptions=Scale=0.8",  # scale down a bit for better sizing of listings and PEG
                "-V",
                f"AOUSD_ARTIFACTS_ROOT={artifacts_dir}",
                "-V", f"diff-section-ins-pale-green={DIFF_SECTION_INS_PALE_GREEN}",
                "-V", f"diff-section-del-pale-red={DIFF_SECTION_DEL_PALE_RED}",
                "-V", f"diff-word-ins-green={DIFF_WORD_INS_GREEN}",
                "-V", f"diff-word-del-red={DIFF_WORD_DEL_RED}",
                "-V",
                "colorlinks=true",
                "-V",
                "linkcolor=OliveGreen",
                "-V",
                "toccolor=OliveGreen",
                "-V",
                "citecolor=OliveGreen",
                "-V",
                "urlcolor=blue",
                "--toc=true",
                "--toc-depth",
                str(getattr(args, "toc_depth", DEFAULT_TOC_DEPTH)),
                "--standalone",
                "--number-sections=true",
                "--from",
                MARKDOWN_FORMAT,
            ]

            if not args.no_draft:
                log("\tAdding Draft Watermark...")
                shared_command.extend(["-V", "draft=true"])

            if args.iso_xrefs:
                shared_command.extend(["-M", f"ISO_CLAUSE_MAP={self.get_iso_clause_map()}"])
            if from_pretty is not None and to_pretty is not None:
                shared_command.extend([
                    "-M", f"diff-from-pretty={from_pretty}",
                    "-M", f"diff-to-pretty={to_pretty}",
                ])

            pdf = None
            docx = None
            html = None
            md = None

            if not args.no_md:
                md = output_dir / f"{filename}.md"
                md_template = self.get_scripts_root() / "template" / "default.md"
                bundle_images_filter = self.get_filter("bundle_images")
                bundle_images_args = [
                    "-M", f"AOUSD_OUTPUT_DIR={output_dir}",
                    "-M", f"AOUSD_IMAGES_ROOT={artifacts_dir}",
                    "-F", bundle_images_filter,
                ]
                log(f"\tBuilding Markdown to {md}...")
                pandoc(shared_command + bundle_images_args + ["-o", md, "--to", MARKDOWN_OUTPUT_FORMAT, f"--template={md_template}"])

            if not args.no_html:
                html = output_dir / f"{filename}.html"
                html_template = self.get_scripts_root() / "template" / "default.html5"
                log(f"\tBuilding HTML to {html}...")
                pandoc(
                    shared_command
                    + [
                        "-o",
                        html,
                        "--toc",
                        "--standalone",
                        "--math-method=mathml",
                        "--embed-resources",
                        f"--template={html_template}",
                    ]
                )

            if not args.no_pdf:
                pdf = output_dir / f"{filename}.pdf"
                template_dir = self.get_scripts_root() / "template"
                latex_template = template_dir / "default.latex"
                latex_diff_preamble = template_dir / "latex_diff_preamble.tex"

                # Fix the build timestamp so repeated runs produce bit-for-bit
                # identical PDFs (affects embedded dates and pdf-trailer-id).
                source_date_epoch = os.environ.get("SOURCE_DATE_EPOCH") or str(int(time.time()))
                build_env = os.environ.copy()
                build_env["SOURCE_DATE_EPOCH"] = source_date_epoch

                def stderr_processor(std_err):
                    lines = std_err.splitlines()
                    overflows = []  # (pt: float, line: str)
                    missing_glyphs = []  # raw warning lines

                    for line in lines:
                        # Spurious warning: https://github.com/tectonic-typesetting/tectonic/discussions/1192#discussioncomment-9463365
                        if line.startswith(
                            "warning: Trying to include PDF file with version "
                        ):
                            continue
                        # Underfull boxes are cosmetic (loose inter-word spacing),
                        # never a margin overflow -- keep ignoring them.
                        # https://www.overleaf.com/learn/how-to/Understanding_underfull_and_overfull_box_warnings
                        if "Underfull " in line:
                            continue
                        # Can also be safely ignored
                        if line.startswith("warning: accessing absolute path "):
                            continue

                        # Just reporting fluff
                        if line.startswith("warning: warnings were issued"):
                            continue

                        # Overfull \hbox (Xpt too wide): content runs past the right
                        # text margin. Collect (don't silently drop) so it can be
                        # reported and optionally gated. See aousd/doc_build#100.
                        m = _OVERFULL_RE.search(line)
                        if m:
                            overflows.append((float(m.group(1)), line))
                            continue
                        # A character with no glyph in the chosen font is silently
                        # omitted from the PDF -- meaning-changing corruption.
                        if (
                            "Missing character:" in line
                            or "could not represent character" in line
                        ):
                            missing_glyphs.append(line)
                            continue

                        log(line, file=sys.stderr)

                    _report_pdf_diagnostics(
                        overflows,
                        missing_glyphs,
                        check_glyphs=not getattr(
                            args, "no_check_glyphs", GATE_DEFAULT_NO_CHECK_GLYPHS),
                        check_overflow=getattr(
                            args, "check_overflow", GATE_DEFAULT_CHECK_OVERFLOW),
                        overflow_threshold_pt=getattr(
                            args, "overflow_threshold_pt",
                            GATE_DEFAULT_OVERFLOW_THRESHOLD_PT),
                    )

                pdf_extra = [f"--include-in-header={latex_diff_preamble}"] if is_diff else []
                latex_cmd_base = shared_command + [
                    f"--template={latex_template}",
                ] + pdf_extra

                if not args.keep_pdf_latex:
                    # Standard path: pandoc pipes directly to tectonic via stdin.
                    log(f"\tBuilding PDF to {pdf}...")
                    pandoc(
                        latex_cmd_base + ["--pdf-engine=tectonic", "-o", pdf],
                        stderr_processor=stderr_processor,
                        env=build_env,
                    )
                else:
                    tex_file = output_dir / f"{filename}.tex"
                    recreate_script = output_dir / "recreate_pdf.py"

                    # A capture wrapper named "tectonic" intercepts the LaTeX pandoc
                    # pipes to tectonic, saves it to disk, then forwards to the real
                    # tectonic.  We use the bare engine name "--pdf-engine=tectonic" so
                    # pandoc applies its own SVG pre-conversion (only triggered by name,
                    # not a full path).  The wrapper is found first because its parent
                    # dir is prepended to PATH.
                    capture_wrapper = self.get_scripts_root() / "tools" / "tectonic"
                    # Ensure executable bit is set (can be lost when installed from git).
                    if sys.platform != "win32":
                        _mode = capture_wrapper.stat().st_mode
                        if not (_mode & stat.S_IXUSR):
                            capture_wrapper.chmod(_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

                    # casting to os-native path ensures consistent slashes - was getting paths like:
                    #    C:\\doc_build\\.pixi\\envs\\default\\Library/bin\\tectonic.EXE
                    tectonic_path = str(Path(tectonic.binary))

                    log(f"\tBuilding PDF to {pdf}...")
                    _call_wrapped_tectonic(
                        latex_cmd_base + ["--pdf-engine=tectonic", "-o", pdf],
                        capture_wrapper,
                        tectonic_path,
                        build_env,
                        stderr_processor,
                        tex_file=tex_file,
                        media_dir=output_dir / "images",
                    )

                    recreate_template = self.get_scripts_root() / "tools" / "recreate_pdf.py.template"
                    recreate_script.write_text(
                        recreate_template.read_text(encoding="utf-8").format(
                            source_date_epoch=source_date_epoch,
                            tectonic_path=tectonic_path,
                            tex_file_name=tex_file.name,
                            pdf_name=pdf.name,
                        ),
                        encoding="utf-8",
                    )
                    if sys.platform != "win32":
                        recreate_script.chmod(
                            recreate_script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
                        )

                    log(f"\tCaptured LaTeX: {tex_file}")
                    log(f"\tTo recreate PDF from .tex: {recreate_script}")

            if not args.no_docx and not skip_docx:
                docx = output_dir / f"{filename}.docx"
                log(f"\tBuilding DocX to {docx}...")
                svg_scale = getattr(args, "docx_svg_scale", DEFAULT_DOCX_SVG_SCALE)
                pandoc(shared_command + [
                    "-o", docx,
                    "-M", f"AOUSD_DOCX_SVG_SCALE={svg_scale}",
                    "-F", self.get_filter("convert_svg"),
                ])
                self.postprocess_docx(docx)

        return pdf, docx, html, md

    def postprocess_docx(self, docx_path):
        """Apply DOCX fixes that Pandoc does not emit correctly on its own.

        Two register items, both edited directly on the emitted file so they are
        template-agnostic and survive the ISO Word-template conversion at Stage 2:

          * item 3 - set <w:updateFields w:val="true"/> in word/settings.xml so
            Word rebuilds the (otherwise empty) Table of Contents field on open.
          * item 5 - give the numbered Heading styles a tab stop + hanging indent
            so the tab Pandoc already inserts between the clause number and the
            title has somewhere to stop. Without a tab stop the tab collapses and
            the number butts against the title, e.g. '5.7.1.1General'.

        The identical Heading-style change is also required in Rex's ISO Word
        template (which reapplies its own Heading styles), so this is noted for
        the editor as well.
        """
        import zipfile
        from xml.etree import ElementTree as ET

        docx_path = Path(docx_path)
        w_ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
        ET.register_namespace("w", w_ns)
        W = f"{{{w_ns}}}"
        settings_name = "word/settings.xml"
        styles_name = "word/styles.xml"

        with zipfile.ZipFile(docx_path) as zin:
            contents = {n: zin.read(n) for n in zin.namelist()}

        # --- item 3: updateFields on open -------------------------------------
        if settings_name in contents:
            root = ET.fromstring(contents[settings_name])
            tag = f"{W}updateFields"
            existing = root.find(tag)
            if existing is None:
                el = ET.Element(tag)
                el.set(f"{W}val", "true")
                root.insert(0, el)  # must be an early child of w:settings
            else:
                existing.set(f"{W}val", "true")
            contents[settings_name] = (
                b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
                + ET.tostring(root, encoding="utf-8")
            )
        else:
            contents[settings_name] = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                f'<w:settings xmlns:w="{w_ns}">'
                '<w:updateFields w:val="true"/>'
                '</w:settings>'
            ).encode("utf-8")

        # --- item 5: tab stop between clause number and heading title ---------
        if styles_name in contents:
            root = ET.fromstring(contents[styles_name])
            # A 720-twip (0.5in) left tab, with a matching hanging indent so a
            # wrapped title aligns under the title, not under the number.
            tab_pos = "720"
            for style in root.findall(f"{W}style"):
                sid = style.get(f"{W}styleId", "")
                if not sid.startswith("Heading"):
                    continue
                ppr = style.find(f"{W}pPr")
                if ppr is None:
                    ppr = ET.SubElement(style, f"{W}pPr")
                if ppr.find(f"{W}tabs") is None:
                    tabs = ET.Element(f"{W}tabs")
                    tab = ET.SubElement(tabs, f"{W}tab")
                    tab.set(f"{W}val", "left")
                    tab.set(f"{W}pos", tab_pos)
                    ppr.insert(0, tabs)
                if ppr.find(f"{W}ind") is None:
                    ind = ET.Element(f"{W}ind")
                    ind.set(f"{W}left", tab_pos)
                    ind.set(f"{W}hanging", tab_pos)
                    ppr.append(ind)
            contents[styles_name] = (
                b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
                + ET.tostring(root, encoding="utf-8")
            )

        tmp_path = docx_path.with_suffix(".docx.tmp")
        with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as zout:
            for n, data in contents.items():
                zout.writestr(n, data)
        tmp_path.replace(docx_path)

    def get_doc_build_filters(self):
        """Return a list of paths to the filters the build_doc method runs in the order they must run"""
        return [
            self.get_filter("render_diff"),
            self.get_filter("convert_mathblocks"),
            self.get_filter("header6"),
            self.get_filter("iso_xrefs"),
            self.get_filter("resolve_sections"),
            self.get_filter("sections_new_page"),
            self.get_filter("smaller_listings"),
        ]

    def get_file_base_name(self):
        tokens = ["aousd"]
        remote_url = git_utils.get_remote_url(self.get_repo_root())
        if remote_url is not None:
            result = remote_url.split("/")[-1].replace(".git", "")
            tokens.extend([d for d in result.split("-") if d != "wg"])
        filename = "_".join(tokens)
        return filename

    def preprocess_build(self, args, substitutions=None):
        artifacts = self.get_artifacts_dir(args.output)
        log(f"\tBuilding Preprocessing artifacts in {artifacts}...")

        entry_point = self.get_entry_point(args)
        combined = self.get_combined_file_name(args.output)

        self.flatten(args, entry_point, combined, substitutions=substitutions)

        if args.no_draft:
            if not self.has_explicit_publication_date(args):
                log(
                    "	WARNING: --no-draft without --publication-date: the cover date and "
                    "copyright year will be today's, not the publication date's"
                )
            self.add_publish_copyright(combined, self.get_publication_date(args))
        else:
            self.add_draft_copyright(combined)

        return combined

    def flatten(self, args, source, output, substitutions: Dict[str, str] = None):
        log(f"\tFlattening {source}...")
        substitutions = substitutions or {}
        artifacts = self.get_artifacts_dir(args.output)
        with open(source, "r", encoding="utf-8") as source_file:
            lines = source_file.readlines()
            with open(output, "w", encoding="utf-8") as out:
                for line in lines:
                    if res := re.search(r"\[(.*)]\((.*\.md)\)", line):
                        path = res.group(2)
                        tokens = path.split("/")
                        if len(tokens) > 1:
                            document = tokens[-2]
                        else:
                            document = os.path.splitext(tokens[-1])[0]
                        if not self.should_process(document, args):
                            continue

                        substituted_path = substitutions.get(path)
                        if substituted_path and os.path.exists(substituted_path):
                            path = substituted_path
                        else:
                            rel_path = os.path.join(os.path.dirname(source), path)
                            if os.path.exists(rel_path):
                                path = rel_path
                            else:
                                artifacts_path = os.path.join(artifacts, path)
                                if os.path.exists(artifacts_path):
                                    path = artifacts_path
                                else:
                                    raise IOError(f"Could not find {path}")
                        assert os.path.exists(path), f"Could not find {path}"

                        with open(path, "r", encoding="utf-8") as section:
                            out.write(section.read())
                            out.write("\n\n")

                    else:
                        out.write(line)

    def _setup_and_preprocess(self, args):
        """Copy specification into artifacts dir and run preprocess_build. Caller must ensure args.output exists."""
        shutil.copytree(
            self.get_specification_root(),
            self.get_artifacts_dir(args.output),
            dirs_exist_ok=True,
        )
        return self.preprocess_build(args)

    def _build_combined_for_ref(
        self, args, ref, worktree_path, output_subdir, render_filename
    ):
        """Build combined.md and render outputs for a given ref using a temporary worktree.

        The render is performed here, by a child DocBuilder rooted at the
        worktree, so DocBuilder.get_subtitle reads the ref's commit hash
        instead of the parent process's working-tree hash. Removes worktree
        on exit.
        """
        worktree_path = Path(worktree_path)
        output_dir = Path(args.output) / output_subdir
        with git_utils.temp_worktree(self.get_repo_root(), ref, worktree_path):
            builder = self.__class__(repo_root=worktree_path)
            ref_args = copy.copy(args)
            ref_args.output = output_dir
            output_dir.mkdir(parents=True, exist_ok=True)
            combined = builder._setup_and_preprocess(ref_args)
            builder._render_combined(
                ref_args,
                combined=combined,
                filename=render_filename,
                skip_docx=True,
            )
        return combined

    def generate_combined_diff(self, args, from_ref, to_ref):
        """Build combined diff markdown from two refs.

        Renders the before and after outputs as a side effect (via
        _build_combined_for_ref) so their subtitles use each ref's commit
        hash. Returns (diff_md, from_short, to_short).
        """
        from_short = git_utils.commit_hash(from_ref, self.get_repo_root(), short=True)
        to_short = git_utils.commit_hash(to_ref, self.get_repo_root(), short=True)
        base = self.get_file_base_name()
        before_filename = DIFF_BEFORE_FILENAME_TEMPLATE.format(
            base=base, from_short=from_short
        )
        after_filename = DIFF_AFTER_FILENAME_TEMPLATE.format(
            base=base, to_short=to_short
        )
        diff_basename = DIFF_DIFF_FILENAME_TEMPLATE.format(
            base=COMBINED_SPEC_BASENAME,
            from_short=from_short,
            to_short=to_short
        )
        diff_dir = args.output / "diff"
        diff_dir.mkdir(parents=True, exist_ok=True)
        worktree_from = diff_dir / "wt_from"
        worktree_to = diff_dir / "wt_to"
        combined_from = self._build_combined_for_ref(
            args, from_ref, worktree_from, "diff_from", before_filename
        )
        combined_to = self._build_combined_for_ref(
            args, to_ref, worktree_to, "diff_to", after_filename
        )
        ast_from = diff_dir / "ast_from.json"
        ast_to = diff_dir / "ast_to.json"

        # Convert markdown to JSON AST. Image paths are kept relative here so
        # that the LCS in ast_diff can match unchanged images between the two
        # versions (absolute paths would differ because the two worktrees are
        # in different directories). filter_diff_images resolves paths
        # relative to their respective artifacts dirs after diffing.
        for (md_input, ast_output) in [(combined_from, ast_from), (combined_to, ast_to)]:
            artifacts_dir = md_input.parent
            pandoc(
                [
                    md_input,
                    "-f",
                    MARKDOWN_FORMAT,
                    "-t",
                    "json",
                    "-o",
                    ast_output,
                    "-F",
                    self.get_filter("inject_image_hash"),
                    "-M",
                    f"AOUSD_ARTIFACTS_DIR={artifacts_dir}",
                ]
            )

        diff_ast_path = diff_dir / f"{diff_basename}.json"
        diff_ast_files(str(ast_from), str(ast_to), str(diff_ast_path))

        diff_from_artifacts = combined_from.parent
        diff_to_artifacts = combined_to.parent
        diff_artifacts = diff_dir / "artifacts"
        self._copy_diff_images(
            diff_ast_path, diff_from_artifacts, diff_to_artifacts, diff_artifacts
        )

        # Not strictly necessary (Pandoc can take JSON as input), but converting
        # to markdown unifies the pipeline with the non-diff path and eases debugging.
        combined_diff_md = diff_dir / f"{diff_basename}.md"
        pandoc(
            ["-f", "json", "-t", MARKDOWN_FORMAT, "-o", combined_diff_md, diff_ast_path]
        )
        return combined_diff_md, from_short, to_short


    def _copy_diff_images(
        self,
        diff_ast_path: Path,
        from_artifacts: Path,
        to_artifacts: Path,
        diff_artifacts: Path,
    ) -> None:
        """Copy images from the diff AST to diff_artifacts/images/.

        Classifies images as before/after/unchanged based on which diff
        Div they appear in, and copies to diff_artifacts/images/ using
        get_image_rel() for output paths.

        For substitution pairs where both images map to the same output
        path but have different content hashes, they are renamed to
        <stem>.before.<ext> / <stem>.after.<ext> and the diff AST paths
        are updated accordingly.

        Raises RuntimeError if two before (or two after) images map to
        the same output path.
        """
        from doc_build.filters.pandocfilters import walk, get_value
        from doc_build.filters.shared_filter_utils import get_image_rel

        HASH_ATTR_KEY = "data-image-hash"
        ORIGINAL_PATH_ATTR_KEY = "data-original-path"

        def _get_path(img_c: list) -> str:
            return img_c[2][0]

        def _set_path(img_c: list, new_path: str) -> None:
            img_c[2][0] = new_path

        def _get_hash(img_c: list) -> str | None:
            hash_val, _ = get_value(img_c[0][2], HASH_ATTR_KEY)
            return hash_val

        def _set_original_path(img_c: list, path: str) -> None:
            _, filtered = get_value(img_c[0][2], ORIGINAL_PATH_ATTR_KEY)
            filtered.append([ORIGINAL_PATH_ATTR_KEY, path])
            img_c[0][2] = filtered

        def _resolve_src(rel_path: str, base: Path) -> Path:
            p = Path(rel_path)
            return p if p.is_absolute() else base / p

        def _safe_copy(src: Path, dest: Path, seen: dict, context: str) -> None:
            rel_key = str(dest)
            if rel_key in seen:
                if seen[rel_key] != str(src):
                    raise RuntimeError(
                        f"{context}: image collision at {str(dest)!r}: "
                        f"already mapped from {seen[rel_key]!r}, "
                        f"cannot also map from {str(src)!r}"
                    )
                return
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)
            seen[rel_key] = str(src)

        def _collect_images(subtree) -> list:
            imgs: list = []
            def gather(k, v, fmt, meta):
                if k == "Image":
                    imgs.append(v)
            walk(subtree, gather, "", {})
            return imgs

        with open(diff_ast_path, "r", encoding="utf-8") as f:
            diff_ast = json.load(f)

        images_dir = diff_artifacts / "images"
        seen_before: dict[str, str] = {}
        seen_after: dict[str, str] = {}
        # Tracks id()s of Image content-arrays already handled by a containing
        # diff Div, so walk's depth-first descent does not re-process them as
        # "unchanged" when it later reaches the individual Image nodes.
        processed: set[int] = set()

        def _handle_single_image(
            img_c: list, base: Path, seen: dict, context: str
        ) -> None:
            rel_path = _get_path(img_c)
            src = _resolve_src(rel_path, base)
            if not src.exists():
                return
            image_rel = get_image_rel(src, base)
            dest = images_dir / image_rel
            _safe_copy(src, dest, seen, context)
            _set_path(img_c, (Path("images") / image_rel).as_posix())

        def _handle_substitution_image(del_c: list, ins_c: list) -> None:
            del_hash = _get_hash(del_c)
            ins_hash = _get_hash(ins_c)
            del_src = _resolve_src(_get_path(del_c), from_artifacts)
            ins_src = _resolve_src(_get_path(ins_c), to_artifacts)

            if not del_src.exists() or not ins_src.exists():
                if del_src.exists():
                    _handle_single_image(del_c, from_artifacts, seen_before, "deletion")
                if ins_src.exists():
                    _handle_single_image(ins_c, to_artifacts, seen_after, "insertion")
                return

            del_rel = get_image_rel(del_src, from_artifacts)
            ins_rel = get_image_rel(ins_src, to_artifacts)
            hashes_differ = del_hash != ins_hash
            paths_differ = del_rel != ins_rel

            if hashes_differ and not paths_differ:
                stem = del_rel.stem
                ext = del_rel.suffix
                parent = del_rel.parent
                before_rel = parent / f"{stem}.before{ext}"
                after_rel = parent / f"{stem}.after{ext}"
                _safe_copy(del_src, images_dir / before_rel, seen_before, "deletion")
                _safe_copy(ins_src, images_dir / after_rel, seen_after, "insertion")
                # Preserve original paths before renaming so filter_render_diff
                # can compare the user-visible source paths, not the renamed outputs.
                _set_original_path(del_c, _get_path(del_c))
                _set_original_path(ins_c, _get_path(ins_c))
                _set_path(del_c, (Path("images") / before_rel).as_posix())
                _set_path(ins_c, (Path("images") / after_rel).as_posix())
            else:
                _handle_single_image(del_c, from_artifacts, seen_before, "deletion")
                _handle_single_image(ins_c, to_artifacts, seen_after, "insertion")

        def action(key, value, fmt, meta):
            if key == "Image":
                if id(value) in processed:
                    return None
                _handle_single_image(value, to_artifacts, seen_after, "unchanged")
                processed.add(id(value))
                return None
            if key != "Div":
                return None
            attrs, children = value
            classes = attrs[1]
            if "substitution" in classes:
                # children is [deletion_div, insertion_div]; gather images from
                # the blocks inside each half and pair them up 1-to-1.
                del_imgs = _collect_images(children[0]["c"][1])
                ins_imgs = _collect_images(children[1]["c"][1])
                for di, ii in zip(del_imgs, ins_imgs):
                    _handle_substitution_image(di, ii)
                    processed.update((id(di), id(ii)))
                for img in del_imgs[len(ins_imgs):]:
                    _handle_single_image(img, from_artifacts, seen_before, "deletion")
                    processed.add(id(img))
                for img in ins_imgs[len(del_imgs):]:
                    _handle_single_image(img, to_artifacts, seen_after, "insertion")
                    processed.add(id(img))
            elif "deletion" in classes:
                for img in _collect_images(children):
                    if id(img) not in processed:
                        _handle_single_image(img, from_artifacts, seen_before, "deletion")
                        processed.add(id(img))
            elif "insertion" in classes:
                for img in _collect_images(children):
                    if id(img) not in processed:
                        _handle_single_image(img, to_artifacts, seen_after, "insertion")
                        processed.add(id(img))
            return None

        walk(diff_ast.get("blocks", []), action, "", {})

        diff_artifacts.mkdir(parents=True, exist_ok=True)
        with open(diff_ast_path, "w", encoding="utf-8") as f:
            json.dump(diff_ast, f, indent=2)

    def clean_docs(self, args):
        if args.output.exists():
            shutil.rmtree(args.output)

    def run_linter(self, args):
        combined = self.get_combined_file_name(args.output)
        log(f"Linting {combined} ...")
        assert combined.exists(), f"Could not find {combined}"

        linted = args.output / "linted.md"
        pandoc(
            ["-s", "-f", "markdown-smart", "--wrap=preserve", "-o", linted, combined]
        )

        log(f"\tLint output: {linted}")

    def iso_clause_lint(self, args):
        from doc_build.iso_clause_lint import check_spec, format_report

        spec_root = self.get_specification_root()
        log(f"Checking ISO clause structure in {spec_root} ...")
        violations = check_spec(spec_root)
        report = format_report(
            violations,
            context=args.context,
            spec_root=spec_root,
        )
        if report:
            log(report)
        else:
            log("No ISO clause structure violations found.")

    def heading_case_lint(self, args):
        from doc_build.iso_heading_case_lint import check_spec, format_report

        spec_root = self.get_specification_root()
        proper_nouns = args.proper_nouns or self.get_heading_proper_nouns()
        log(f"Checking heading sentence case in {spec_root} ...")
        violations = check_spec(
            spec_root,
            proper_nouns_path=proper_nouns,
        )
        report = format_report(violations, spec_root=spec_root)
        if report:
            log(report)
        else:
            log("No heading case violations found.")

    def heading_case_fix(self, args):
        from doc_build.iso_heading_case_lint import (
            check_spec, fix_spec, format_report,
        )

        spec_root = self.get_specification_root()
        proper_nouns = args.proper_nouns or self.get_heading_proper_nouns()
        log(f"Fixing heading sentence case in {spec_root} ...")
        violations = check_spec(spec_root, proper_nouns_path=proper_nouns)
        if not violations:
            log("No heading case violations found.")
            return

        report = format_report(violations, spec_root=spec_root)
        log(report)

        files_fixed, headings_fixed = fix_spec(
            spec_root, proper_nouns_path=proper_nouns, violations=violations,
        )
        log(f"Fixed {headings_fixed} heading(s) in {files_fixed} file(s).")

    def bold_table_lint(self, args):
        from doc_build.iso_bold_table_lint import check_spec, format_report

        spec_root = self.get_specification_root()
        log(f"Checking bold table headers in {spec_root} ...")
        violations = check_spec(spec_root)
        report = format_report(violations, spec_root=spec_root)
        if report:
            log(report)
        else:
            log("No bold-table-header violations found.")

    def bold_table_fix(self, args):
        from doc_build.iso_bold_table_lint import check_spec, fix_spec, format_report

        spec_root = self.get_specification_root()
        log(f"Fixing bold table headers in {spec_root} ...")
        violations = check_spec(spec_root)
        if not violations:
            log("No bold-table-header violations found.")
            return

        report = format_report(violations, spec_root=spec_root)
        log(report)

        files_fixed, rows_fixed = fix_spec(spec_root, violations=violations)
        log(f"Fixed {rows_fixed} header row(s) in {files_fixed} file(s).")

    def iso_lint_all(self, args):
        """Run all three ISO linters: clause structure, heading case, bold table headers."""
        from doc_build.iso_clause_lint import (
            check_spec as clause_check, format_report as clause_report,
        )
        from doc_build.iso_heading_case_lint import (
            check_spec as heading_check, format_report as heading_report,
        )
        from doc_build.iso_bold_table_lint import (
            check_spec as bold_check, format_report as bold_report,
        )

        spec_root = self.get_specification_root()
        proper_nouns = args.proper_nouns or self.get_heading_proper_nouns()

        linters = [
            ("ISO clause structure", "No ISO clause structure violations found.",
             lambda: clause_report(clause_check(spec_root), context=args.context, spec_root=spec_root)),
            ("heading sentence case", "No heading case violations found.",
             lambda: heading_report(heading_check(spec_root, proper_nouns_path=proper_nouns), spec_root=spec_root)),
            ("bold table headers", "No bold-table-header violations found.",
             lambda: bold_report(bold_check(spec_root), spec_root=spec_root)),
        ]

        failed = False
        for label, ok_msg, run in linters:
            log(f"\nChecking {label} in {spec_root} ...")
            report = run()
            if report:
                log(report)
                failed = True
            else:
                log(ok_msg)

        if failed:
            sys.exit(1)

    def iso_fix_all(self, args):
        """Auto-fix heading case and bold table headers across the spec."""
        from doc_build.iso_heading_case_lint import (
            check_spec as heading_check, fix_spec as heading_fix,
            format_report as heading_report,
        )
        from doc_build.iso_bold_table_lint import (
            check_spec as bold_check, fix_spec as bold_fix,
            format_report as bold_report,
        )

        spec_root = self.get_specification_root()
        proper_nouns = args.proper_nouns or self.get_heading_proper_nouns()

        fixers = [
            ("heading sentence case", "No heading case violations found.",
             lambda: heading_check(spec_root, proper_nouns_path=proper_nouns),
             lambda vs: heading_report(vs, spec_root=spec_root),
             lambda vs: heading_fix(spec_root, proper_nouns_path=proper_nouns, violations=vs),
             lambda f, n: f"Fixed {n} heading(s) in {f} file(s)."),
            ("bold table headers", "No bold-table-header violations found.",
             lambda: bold_check(spec_root),
             lambda vs: bold_report(vs, spec_root=spec_root),
             lambda vs: bold_fix(spec_root, violations=vs),
             lambda f, n: f"Fixed {n} header row(s) in {f} file(s)."),
        ]

        for label, ok_msg, check, report_fn, fix, summary_fn in fixers:
            log(f"\nFixing {label} in {spec_root} ...")
            violations = check()
            if violations:
                log(report_fn(violations))
                files_fixed, items_fixed = fix(violations)
                log(summary_fn(files_fixed, items_fixed))
            else:
                log(ok_msg)

    def export_git_archive(self, args):
        timestr = time.strftime("%Y%m%d-%H%M%S")
        filename = f"aousd_core_spec_{args.branch}_{timestr}.zip"
        filepath = args.output / filename
        log(f"Exporting archive to {filepath}...")
        git(["archive", "--format", "zip", "--output", filepath, args.branch])
        return filepath
      
    def _export_git_archive_from_args(self, args):
        return git_utils.export_git_archive(
            base_filename="aousd_core_spec",
            branch=args.branch,
            output=args.output,
        )

    def display_todos(self, args):
        log(f"Listing Todos under {args.output}...")
        # Configuration for exclusions
        EXCLUDE_DIRS = {"docs", ".git", ".idea"}
        EXCLUDE_FILES = {"Makefile"}
        EXCLUDE_PATHS = {"./filters/pegen", "./trash", "./build", "./tools"}
        TODO_PATTERN = "TODO"
        FIXME_PATTERN = "FIXME"

        for dirpath, dirnames, filenames in os.walk(args.output):
            # Remove excluded directories from traversal
            dirnames[:] = [d for d in dirnames if d not in EXCLUDE_DIRS]

            for filename in filenames:
                filepath = Path(dirpath) / filename

                # Skip excluded files and paths
                if filename in EXCLUDE_FILES or any(
                    filepath.resolve().as_posix().startswith(ep) for ep in EXCLUDE_PATHS
                ):
                    continue

                # Check for 'TODO' and 'FIXME' in each file
                try:
                    with filepath.open("r", encoding="utf-8") as file:
                        for lineno, line in enumerate(file, start=1):
                            if (TODO_PATTERN in line) or (FIXME_PATTERN in line):
                                relative_path = os.path.relpath(filepath, ".")
                                log(f"{relative_path}:{lineno}:{line.strip()}")
                except (UnicodeDecodeError, OSError):
                    # Skip files that can't be read
                    pass

    def build_index(self, args):
        log(f"Building index from {args.output}...")
        artifacts = self.get_artifacts_dir(args.output)
        source = artifacts / COMBINED_SPEC_FILENAME
        output_md = artifacts / "index.md"
        output_tsv = args.output / "index.tsv"

        index_yaml = artifacts / "build_index.yaml"
        self.write_yaml(index_yaml, {"OUTPUT": output_tsv.as_posix()})

        pandoc(
            [
                source,
                "--metadata-file",
                index_yaml,
                "-F",
                self.get_filter("generate_index"),
                "-o",
                output_md,
            ]
        )

        return output_tsv

    def display_spellcheck_issues(self, args):
        combined = self.get_combined_file_name(args.output)
        log(f"Checking spellings in {combined}...")
        assert combined.exists(), f"Could not find {combined}"

        fixed = args.output / "spellings_corrected.md"
        pandoc(["-F", self.get_filter("spellcheck"), combined, "-o", fixed])

        return fixed

    def display_style_issues(self, args):
        combined = self.get_combined_file_name(args.output)
        log(f"Checking styles in {combined}...")
        assert combined.exists(), f"Could not find {combined}"

        log(
            (
                "Legend:"
                "\n\t\033[91mWeasel Words\033[0m"
                "\n\t\033[95mIrregulars\033[0m"
                "\n\t\033[93mDuplicates\033[0m"
                "\n\n"
            )
        )

        # Define the default list of weasel words
        weasels = (
            "many|various|very|fairly|several|extremely|exceedingly|quite|remarkably|few|"
            "surprisingly|mostly|largely|huge|tiny|((are|is) a number)|excellent|"
            "interestingly|significantly|substantially|clearly|vast|relatively|completely"
        )
        weasel_pattern = re.compile(f"\\b({weasels})\\b", re.IGNORECASE)

        irregulars = (
            "awoken|been|born|beat|become|begun|bent|beset|bet|bid|bidden|bound|bitten|"
            "bled|blown|broken|bred|brought|broadcast|built|burnt|burst|bought|cast|"
            "caught|chosen|clung|come|cost|crept|cut|dealt|dug|dived|done|drawn|dreamt|"
            "driven|drunk|eaten|fallen|fed|felt|fought|found|fit|fled|flung|flown|"
            "forbidden|forgotten|foregone|forgiven|forsaken|frozen|gotten|given|gone|"
            "ground|grown|hung|heard|hidden|hit|held|hurt|kept|knelt|knit|known|laid|"
            "led|leapt|learnt|left|lent|let|lain|lighted|lost|made|meant|met|misspelt|"
            "mistaken|mown|overcome|overdone|overtaken|overthrown|paid|pled|proven|"
            "put|quit|read|rid|ridden|rung|risen|run|sawn|said|seen|sought|sold|sent|"
            "set|sewn|shaken|shaven|shorn|shed|shone|shod|shot|shown|shrunk|shut|sung|"
            "sunk|sat|slept|slain|slid|slung|slit|smitten|sown|spoken|sped|spent|spilt|"
            "spun|spit|split|spread|sprung|stood|stolen|stuck|stung|stunk|stridden|"
            "struck|strung|striven|sworn|swept|swollen|swum|swung|taken|taught|torn|"
            "told|thought|thrived|thrown|thrust|trodden|understood|upheld|upset|woken|"
            "worn|woven|wed|wept|wound|won|withheld|withstood|wrung|written"
        )
        irregular_pattern = re.compile(
            f"\\b(am|are|were|being|is|been|was|be)\\b[ ]*(\\w+ed|({irregulars}))\\b",
            re.IGNORECASE,
        )
        with open(combined, "r") as f:
            for lineno, line in enumerate(f.readlines(), start=1):
                if weasel_pattern.search(line):
                    highlighted_line = weasel_pattern.sub(
                        lambda m: f"\033[91m{m.group(0)}\033[0m", line
                    )
                    log(f"{lineno}: {highlighted_line.strip()}")
                if irregular_pattern.search(line):
                    highlighted_line = irregular_pattern.sub(
                        lambda m: f"\033[95m{m.group(0)}\033[0m", line
                    )
                    log(f"{lineno}: {highlighted_line.strip()}")

                last_word = ""
                words = re.split(r"(\W+)", line)

                for word in words:
                    # Skip spaces or empty strings
                    if not word.strip():
                        continue

                    # Skip punctuation
                    if re.match(r"^\W+$", word):
                        last_word = ""
                        continue

                    # Found a duplicate word?
                    if word.lower() == last_word.lower():
                        log(f"{lineno} \n\t\033[93m{word}\033[0m")

                    # Mark this as the last word
                    last_word = word

    # MARK: Path constants

    def _get_class_file(self) -> Path:
        return Path(inspect.getfile(self.__class__))

    def get_scripts_root(self) -> Path:
        return Path(__file__).resolve().parent

    def get_repo_root(self) -> Path:
        return self._repo_root

    def get_specification_root(self) -> Path:
        return self.get_repo_root() / "specification"

    def get_default_build_output_root(self) -> Path:
        return Path(os.getenv("AOUSD_BUILD", self.get_repo_root() / "build"))

    def get_artifacts_dir(self, output_path: Path) -> Path:
        if not isinstance(output_path, Path):
            if hasattr(output_path, "output"):
                output_path = output_path.output
            else:
                raise TypeError("Output Path should be a Path object")
        return output_path / "artifacts"

    def get_entry_point(self, args) -> Path:
        return self.get_artifacts_dir(args.output) / "README.md"

    # MARK: Utility Functions

    def get_subtitle(self, defaults_file_path: Path):
        with open(defaults_file_path, "r") as f:
            spec_data = yaml.load(f, Loader=yaml.SafeLoader)
            commit = git_utils.commit_hash("HEAD", self.get_repo_root(), short=True)
            subtitle = f"v{spec_data['metadata']['version']} ({commit})"
        return subtitle

    def get_combined_file_name(self, output_path: Path) -> Path:
        return self.get_artifacts_dir(output_path) / COMBINED_SPEC_FILENAME

    def get_filter(self, name: str) -> Path:
        path = self.get_scripts_root() / "filters" / f"filter_{name}.py"
        assert path.exists(), f"Could not find {path}"
        return path

    def write_yaml(self, output: Path, data: dict):
        if isinstance(output, str):
            output = Path(output)
        with output.open("w") as f:
            yaml.dump(data, f)

    def should_process(self, document, args):
        if args.exclude and document in args.exclude:
            return False
        if args.only and document not in args.only:
            return False

        return True

    def get_metadata_defaults_file(self) -> Path:
        this_path = self._get_class_file()
        this_spec = this_path.parent / "defaults.yaml"

        if this_spec.exists():
            return this_spec

        return self.get_scripts_root() / "defaults.yaml"

    def get_heading_proper_nouns(self) -> Path:
        """Return the heading proper-nouns YAML path.

        Checks for a specification-specific file first, then falls back
        to the builder-bundled default.
        """
        spec_specific = self.get_specification_root() / "iso_heading_proper_nouns.yaml"
        if spec_specific.exists():
            return spec_specific
        return self.get_scripts_root() / "iso_heading_proper_nouns.yaml"

    def get_iso_clause_map(self) -> Path:
        """Return the ISO clause map YAML path.

        Checks for a specification-specific file first
        (``<spec_root>/iso_clause_map.yaml``), then falls back to the
        builder-bundled default (``<scripts_root>/iso_clause_map.yaml``).
        """
        spec_specific = self.get_specification_root() / "iso_clause_map.yaml"
        if spec_specific.exists():
            return spec_specific
        return self.get_scripts_root() / "iso_clause_map.yaml"

    # MARK: Argparser builds

    def process_argparser(self):
        parser = argparse.ArgumentParser(description="Documentation Build Utilities")
        self.construct_subparsers(parser)

        parser.add_argument(
            "-o",
            "--output",
            help="Output directory",
            default=self.get_default_build_output_root(),
        )

        args = parser.parse_args()
        args.func(args)

    def construct_subparsers(self, parser):
        subparsers = parser.add_subparsers(dest="command", required=True)
        self.make_build_parser(subparsers)
        self.make_clean_parser(subparsers)
        self.make_lint_parser(subparsers)
        self.make_export_parser(subparsers)
        self.make_todo_parser(subparsers)
        self.make_index_parser(subparsers)
        self.make_spellcheck_parser(subparsers)
        self.make_style_parser(subparsers)
        self.make_iso_clause_lint_parser(subparsers)
        self.make_heading_case_lint_parser(subparsers)
        self.make_heading_case_fix_parser(subparsers)
        self.make_bold_table_lint_parser(subparsers)
        self.make_bold_table_fix_parser(subparsers)
        self.make_iso_lint_all_parser(subparsers)
        self.make_iso_fix_all_parser(subparsers)
        return subparsers

    def make_build_parser(self, subparsers):
        build_parser = subparsers.add_parser("build", help="Build documentation")

        build_parser.set_defaults(func=self.build_docs)

        build_parser.add_argument(
            "--no-html", help="Do not build HTML", action="store_true"
        )
        build_parser.add_argument(
            "--no-md", help="Do not build Markdown", action="store_true"
        )
        build_parser.add_argument(
            "--no-pdf", help="Do not build PDF", action="store_true"
        )
        build_parser.add_argument(
            "--no-docx", help="Do not build docx", action="store_true"
        )
        build_parser.add_argument(
            "--clean", help="Clean before building", action="store_true"
        )
        build_parser.add_argument(
            "--toc-depth",
            help="Heading depth shown in the table of contents",
            type=int,
            default=DEFAULT_TOC_DEPTH,
        )
        build_parser.add_argument(
            "--docx-svg-scale",
            help=(
                "Multiple of its intrinsic size at which each SVG is rasterised"
                " for the DOCX. Raises figure resolution; page layout is"
                " unaffected"
            ),
            type=int,
            default=DEFAULT_DOCX_SVG_SCALE,
        )
        build_parser.add_argument(
            "--only", help="Only build certain docs", nargs="*", default=[]
        )
        build_parser.add_argument(
            "--exclude", help="Exclude docs", nargs="*", default=[]
        )
        build_parser.add_argument(
            "--no-draft", help="Do not add draft watermark", action="store_true"
        )
        build_parser.add_argument(
            "--publication-date",
            help="Publication date (YYYY-MM-DD) for the cover, and whose year is the "
            "copyright year. Falls back to the DOC_BUILD_DATE environment variable, "
            "then today",
            type=date.fromisoformat,
        )
        build_parser.add_argument(
            "--iso-xrefs",
            help="Apply ISO cross-reference formatting (clause numbers, URL display, "
                 "citation expansion). Uses a specification-specific iso_clause_map.yaml "
                 "if present, otherwise falls back to the builder default.",
        )
        build_parser.add_argument(
            "--keep-pdf-latex",
            help="Capture the intermediate LaTeX when building PDF, alongside a "
            "script to recreate the PDF from the .tex (implies tectonic wrapper)",
            action="store_true",
        )
        # PDF quality gate (aousd/doc_build#100).
        build_parser.add_argument(
            "--no-check-glyphs",
            help="Do not fail the PDF build when characters are silently dropped "
                 "(missing-glyph warnings); report them only. Default: fail.",
            action="store_true",
            default=GATE_DEFAULT_NO_CHECK_GLYPHS,
        )
        build_parser.add_argument(
            "--check-overflow",
            help="Fail the PDF build when content overflows the right text margin "
                 "by >= --overflow-threshold-pt. Default: report only.",
            action="store_true",
            default=GATE_DEFAULT_CHECK_OVERFLOW,
        )
        build_parser.add_argument(
            "--overflow-threshold-pt",
            type=float,
            default=GATE_DEFAULT_OVERFLOW_THRESHOLD_PT,
            metavar="PT",
            help="Minimum right-margin overflow, in points, to report or gate on. "
                 "Default: 1.0 (ignores sub-point rounding noise).",
        )
        build_parser.add_argument(
            "--heading-case-lint",
            help="Run the ISO heading sentence-case linter before building and "
                 "print violations (does not block the build).",
            action="store_true",
        )
        build_parser.add_argument(
            "--heading-proper-nouns",
            type=Path,
            default=None,
            metavar="YAML",
            help="Path to a YAML file listing additional proper nouns for "
                 "heading-case enforcement. Defaults to iso_heading_proper_nouns.yaml "
                 "in the specification or builder root.",
        )
        build_parser.add_argument(
            "--diff",
            nargs="*",
            metavar=("from_commit", "to_commit"),
            action=_ZeroToTwoArgsAction,
            help="Generate a document showing a diff between the given commits; "
            "if `to_commit` is not given, it defaults to HEAD; if no commits "
            "are given at all, uses the most recent semver release tag (vX.Y.Z) "
            "as `from_commit` and HEAD as `to_commit`. Commits may be git "
            "hashes, branch names, tags, or any other valid git reference "
            "understood by `git rev-parse`",
        )

        return build_parser

    def make_clean_parser(self, subparsers):
        clean_parser = subparsers.add_parser("clean", help="Clean documentation")
        clean_parser.set_defaults(func=self.clean_docs)
        return clean_parser

    def make_lint_parser(self, subparsers):
        lint_parser = subparsers.add_parser("lint", help="Lint documentation")
        lint_parser.set_defaults(func=self.run_linter)
        return lint_parser

    def make_export_parser(self, subparsers):
        export_parser = subparsers.add_parser("export", help="Export the git archive")
        export_parser.add_argument("-b", "--branch", default="main")
        export_parser.set_defaults(func=self._export_git_archive_from_args)
        return export_parser

    def make_todo_parser(self, subparsers):
        todo_parser = subparsers.add_parser(
            "todo", help="List all TODO and FIXME items"
        )
        todo_parser.set_defaults(func=self.display_todos)
        return todo_parser

    def make_index_parser(self, subparsers):
        index_parser = subparsers.add_parser("index", help="Build documentation index")
        index_parser.set_defaults(func=self.build_index)
        return index_parser

    def make_spellcheck_parser(self, subparsers):
        spellcheck_parser = subparsers.add_parser(
            "spellcheck", help="Spellcheck documentation"
        )
        spellcheck_parser.set_defaults(func=self.display_spellcheck_issues)
        return spellcheck_parser

    def make_style_parser(self, subparsers):
        style_parser = subparsers.add_parser(
            "stylecheck", help="Checks the style of the documentation"
        )
        style_parser.set_defaults(func=self.display_style_issues)
        return style_parser

    def make_iso_clause_lint_parser(self, subparsers):
        p = subparsers.add_parser(
            "iso_clause_lint",
            help="Check specification source files for ISO clause structure violations",
        )
        p.add_argument(
            "--context",
            type=int,
            default=5,
            metavar="N",
            help="Number of body lines to show per violation (default: 5)",
        )
        p.set_defaults(func=self.iso_clause_lint)
        return p

    def make_heading_case_lint_parser(self, subparsers):
        p = subparsers.add_parser(
            "heading_case_lint",
            help="Check specification headings for ISO sentence-case compliance",
        )
        p.add_argument(
            "--proper-nouns",
            type=Path,
            default=None,
            metavar="YAML",
            help="Path to a YAML file listing additional proper nouns "
                 "(default: iso_heading_proper_nouns.yaml in the builder or spec root)",
        )
        p.set_defaults(func=self.heading_case_lint)
        return p

    def make_heading_case_fix_parser(self, subparsers):
        p = subparsers.add_parser(
            "heading_case_fix",
            help="Edit specification sources in-place to convert headings to sentence case",
        )
        p.add_argument(
            "--proper-nouns",
            type=Path,
            default=None,
            metavar="YAML",
            help="Path to a YAML file listing additional proper nouns "
                 "(default: iso_heading_proper_nouns.yaml in the builder or spec root)",
        )
        p.set_defaults(func=self.heading_case_fix)
        return p

    def make_bold_table_lint_parser(self, subparsers):
        p = subparsers.add_parser(
            "bold_table_lint",
            help="Check that table header cells in specification sources are bold",
        )
        p.set_defaults(func=self.bold_table_lint)
        return p

    def make_bold_table_fix_parser(self, subparsers):
        p = subparsers.add_parser(
            "bold_table_fix",
            help="Edit specification sources in-place to bold table header cells",
        )
        p.set_defaults(func=self.bold_table_fix)
        return p

    def make_iso_lint_all_parser(self, subparsers):
        p = subparsers.add_parser(
            "iso_lint_all",
            help="Run all ISO linters (clause structure, heading case, bold table headers)",
        )
        p.add_argument(
            "--proper-nouns",
            type=Path,
            default=None,
            metavar="YAML",
            help="Path to a YAML file listing additional proper nouns "
                 "(default: iso_heading_proper_nouns.yaml in the builder or spec root)",
        )
        p.add_argument(
            "--context",
            type=int,
            default=5,
            metavar="N",
            help="Number of body lines to show per clause-structure violation (default: 5)",
        )
        p.set_defaults(func=self.iso_lint_all)
        return p

    def make_iso_fix_all_parser(self, subparsers):
        p = subparsers.add_parser(
            "iso_fix_all",
            help="Auto-fix heading case and bold table headers across the spec",
        )
        p.add_argument(
            "--proper-nouns",
            type=Path,
            default=None,
            metavar="YAML",
            help="Path to a YAML file listing additional proper nouns "
                 "(default: iso_heading_proper_nouns.yaml in the builder or spec root)",
        )
        p.set_defaults(func=self.iso_fix_all)
        return p

    def has_explicit_publication_date(self, args):
        return bool(getattr(args, "publication_date", None) or os.environ.get("DOC_BUILD_DATE"))

    def get_publication_date(self, args) -> date:
        """The date on the cover, whose year is also the copyright year.

        Taken from --publication-date, else the DOC_BUILD_DATE environment
        variable (YYYY-MM-DD), else today.
        """
        if publication_date := getattr(args, "publication_date", None):
            return publication_date
        if env_date := os.environ.get("DOC_BUILD_DATE"):
            return date.fromisoformat(env_date)
        return date.today()

    def add_publish_copyright(self, combined, publication_date=None):
        year = (publication_date or date.today()).year
        intro_copyright = self.get_publish_intro_legalese().replace("{{year}}", str(year))
        outro = self.get_publish_outro_legalese()
        content = self._read_file(combined)

        with open(combined, "w", encoding="utf-8") as f:
            f.write(intro_copyright)
            f.write(content)
            f.write(outro)

    def get_publish_intro_legalese(self):
        path = self.get_scripts_root() / "legal/publish_intro.md"
        return self._read_file(path)

    def get_publish_outro_legalese(self):
        path = self.get_scripts_root() / "legal/publish_outro.md"
        return self._read_file(path)

    def add_draft_copyright(self, combined):
        intro_copyright = self.get_intro_legalese()
        outro = self.get_outro_legalese()
        content = self._read_file(combined)

        with open(combined, "w", encoding="utf-8") as f:
            f.write(intro_copyright)
            f.write(content)
            f.write(outro)

    def get_intro_legalese(self):
        path = self.get_scripts_root() / "legal/draft_intro.md"
        return self._read_file(path)

    def get_outro_legalese(self):
        path = self.get_scripts_root() / "legal/draft_outro.md"
        return self._read_file(path)

    def _read_file(self, filename):
        if not filename.exists():
            raise IOError(f"Could not find {filename}")

        with open(filename, encoding="utf-8") as f:
            return f.read()


if __name__ == "__main__":
    DocBuilder().process_argparser()
