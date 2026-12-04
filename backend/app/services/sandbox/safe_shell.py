from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
import shlex
import shutil
import zipfile

from ...errors import AppError
from .guard import MAX_OUTPUT_CHARS, truncate_text
from .workspace import SandboxWorkspace

FORBIDDEN_SHELL_TOKENS = ("&&", "||", ";", "`", "$(", "|", ">", "<", "\n", "\r")


@dataclass(frozen=True)
class SafeShellResult:
    exit_code: int
    stdout: str
    stderr: str
    handled: bool = True


def _reject_shell_metacharacters(command_line: str) -> str | None:
    try:
        tokens = shlex.split(command_line, posix=True)
    except ValueError as exc:
        return f"命令引号不匹配：{exc}"
    if not tokens:
        return "命令为空"
    for t in tokens:
        if t in {"&&", "||", ";", "|", ">", ">>", "<", "<<", "&"}:
            return f"本地沙盒不允许 shell 组合运算符 `{t}`；请拆分执行或改用 run_python 工具"
    if re.search(r'(?<!["\'])(\|\||&&|`|\$\(|;)', command_line):
        return "本地沙盒仅支持单条安全指令；复杂逻辑请改用 run_python 工具"
    return None


def parse_safe_argv(command_line: str) -> tuple[list[str] | None, str | None]:
    err = _reject_shell_metacharacters(command_line)
    if err:
        return None, err
    tokens = shlex.split(command_line, posix=True)
    return tokens, None


def execute_builtin_command(
    workspace: SandboxWorkspace,
    argv: list[str],
) -> SafeShellResult:
    """Pure-Python jailed command implementations operating strictly within SandboxWorkspace."""
    cmd = Path(argv[0]).name.lower()
    args = argv[1:]

    try:
        if cmd == "pwd":
            return SafeShellResult(0, "/workspace", "")

        if cmd == "echo":
            return SafeShellResult(0, " ".join(args), "")

        if cmd in ("ls", "ll", "dir"):
            show_long = cmd == "ll"
            targets: list[str] = []
            for a in args:
                if a.startswith("-") and cmd != "dir":
                    if "l" in a:
                        show_long = True
                else:
                    targets.append(a)
            if not targets:
                targets = ["."]
            lines: list[str] = []
            for t in targets:
                p = workspace.resolve_path(t, write=False)
                if not p.exists():
                    return SafeShellResult(2, "", f"ls: 路径不存在: {t}")
                if p.is_file():
                    st = p.stat()
                    lines.append(f"- {st.st_size:>10}  {workspace.rel_posix(p)}" if show_long else workspace.rel_posix(p))
                else:
                    entries = sorted(p.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))
                    if len(targets) > 1:
                        lines.append(f"{workspace.rel_posix(p)}:")
                    for entry in entries[:200]:
                        if entry.name == ".tmp":
                            continue
                        if entry.is_dir():
                            lines.append(f"d          -  {entry.name}/" if show_long else f"{entry.name}/")
                        else:
                            lines.append(f"- {entry.stat().st_size:>10}  {entry.name}" if show_long else entry.name)
            return SafeShellResult(0, truncate_text("\n".join(lines)), "")

        if cmd == "find":
            target = "."
            name_pat: str | None = None
            idx = 0
            if idx < len(args) and not args[idx].startswith("-"):
                target = args[idx]
                idx += 1
            while idx < len(args):
                if args[idx] == "-name" and idx + 1 < len(args):
                    name_pat = args[idx + 1]
                    idx += 2
                else:
                    idx += 1
            root = workspace.resolve_path(target, write=False)
            if not root.exists():
                return SafeShellResult(1, "", f"find: 路径不存在: {target}")
            matches: list[str] = []
            for item in sorted(root.rglob(name_pat or "*")):
                rel = workspace.rel_posix(item)
                if rel == ".tmp" or rel.startswith(".tmp/"):
                    continue
                matches.append(rel + ("/" if item.is_dir() else ""))
                if len(matches) >= 300:
                    matches.append("... (结果超过 300 条已截断)")
                    break
            return SafeShellResult(0, "\n".join(matches), "")

        if cmd == "cat":
            files = [a for a in args if not a.startswith("-")]
            if not files:
                return SafeShellResult(1, "", "cat: 请指定文件路径")
            chunks: list[str] = []
            for f in files:
                p = workspace.resolve_path(f, write=False)
                if not p.is_file():
                    return SafeShellResult(1, "", f"cat: 不是有效文件: {f}")
                if p.stat().st_size > 2 * 1024 * 1024:
                    return SafeShellResult(1, "", f"cat: 文件 {f} 过大，请改用 head/tail 或 python 读取")
                chunks.append(p.read_text(encoding="utf-8", errors="replace"))
            return SafeShellResult(0, truncate_text("\n".join(chunks)), "")

        if cmd in ("head", "tail"):
            n = 20
            files: list[str] = []
            idx = 0
            while idx < len(args):
                if args[idx] == "-n" and idx + 1 < len(args) and args[idx + 1].isdigit():
                    n = min(500, int(args[idx + 1]))
                    idx += 2
                elif args[idx].startswith("-") and args[idx][1:].isdigit():
                    n = min(500, int(args[idx][1:]))
                    idx += 1
                else:
                    files.append(args[idx])
                    idx += 1
            if not files:
                return SafeShellResult(1, "", f"{cmd}: 请指定文件路径")
            out: list[str] = []
            for f in files:
                p = workspace.resolve_path(f, write=False)
                if not p.is_file():
                    return SafeShellResult(1, "", f"{cmd}: 文件不存在: {f}")
                lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
                picked = lines[:n] if cmd == "head" else lines[-n:]
                out.extend(picked)
            return SafeShellResult(0, truncate_text("\n".join(out)), "")

        if cmd == "wc":
            files = [a for a in args if not a.startswith("-")]
            if not files:
                return SafeShellResult(1, "", "wc: 请指定文件路径")
            out_lines: list[str] = []
            for f in files:
                p = workspace.resolve_path(f, write=False)
                if not p.is_file():
                    return SafeShellResult(1, "", f"wc: 文件不存在: {f}")
                raw = p.read_bytes()
                txt = raw.decode("utf-8", errors="replace")
                out_lines.append(f"{len(txt.splitlines())} {len(txt.split())} {len(raw)} {workspace.rel_posix(p)}")
            return SafeShellResult(0, "\n".join(out_lines), "")

        if cmd == "grep":
            flags = re.IGNORECASE if "-i" in args else 0
            positional = [a for a in args if not a.startswith("-")]
            if len(positional) < 2:
                return SafeShellResult(1, "", "grep: 用法 grep [-i] <pattern> <path>")
            pattern, target = positional[0], positional[1]
            rx = re.compile(pattern, flags)
            p = workspace.resolve_path(target, write=False)
            if not p.exists():
                return SafeShellResult(1, "", f"grep: 路径不存在: {target}")
            file_list = [p] if p.is_file() else [f for f in p.rglob("*") if f.is_file() and f.stat().st_size <= 1024 * 1024]
            hits: list[str] = []
            for fp in file_list[:100]:
                if workspace.rel_posix(fp).startswith(".tmp/"):
                    continue
                for lineno, line in enumerate(fp.read_text(encoding="utf-8", errors="replace").splitlines(), start=1):
                    if rx.search(line):
                        hits.append(f"{workspace.rel_posix(fp)}:{lineno}:{line}")
                        if len(hits) >= 200:
                            break
                if len(hits) >= 200:
                    break
            return SafeShellResult(0 if hits else 1, truncate_text("\n".join(hits)), "")

        if cmd == "stat":
            if not args:
                return SafeShellResult(1, "", "stat: 请指定路径")
            out: list[str] = []
            for f in args:
                p = workspace.resolve_path(f, write=False)
                if not p.exists():
                    return SafeShellResult(1, "", f"stat: 路径不存在: {f}")
                st = p.stat()
                kind = "directory" if p.is_dir() else "file"
                out.append(f"{workspace.rel_posix(p)}: {kind}, {st.st_size} bytes")
            return SafeShellResult(0, "\n".join(out), "")

        if cmd == "mkdir":
            dirs = [a for a in args if not a.startswith("-")]
            if not dirs:
                return SafeShellResult(1, "", "mkdir: 请指定目录名")
            for d in dirs:
                p = workspace.resolve_path(d, write=True)
                p.mkdir(parents=True, exist_ok=True)
            return SafeShellResult(0, "", "")

        if cmd == "touch":
            files = [a for a in args if not a.startswith("-")]
            if not files:
                return SafeShellResult(1, "", "touch: 请指定文件名")
            for f in files:
                p = workspace.resolve_path(f, write=True)
                p.parent.mkdir(parents=True, exist_ok=True)
                p.touch(exist_ok=True)
            return SafeShellResult(0, "", "")

        if cmd in ("cp", "mv"):
            paths = [a for a in args if not a.startswith("-")]
            if len(paths) != 2:
                return SafeShellResult(1, "", f"{cmd}: 请指定源路径和目标路径")
            src = workspace.resolve_path(paths[0], write=(cmd == "mv"))
            dst = workspace.resolve_path(paths[1], write=True)
            if not src.exists():
                return SafeShellResult(1, "", f"{cmd}: 源文件不存在: {paths[0]}")
            if dst.is_dir():
                dst = dst / src.name
            dst.parent.mkdir(parents=True, exist_ok=True)
            if cmd == "cp":
                if src.is_dir():
                    shutil.copytree(src, dst, dirs_exist_ok=True)
                else:
                    workspace.ensure_quota(src.stat().st_size)
                    shutil.copy2(src, dst)
            else:
                shutil.move(str(src), str(dst))
            return SafeShellResult(0, f"{workspace.rel_posix(src)} -> {workspace.rel_posix(dst)}", "")

        if cmd == "rm":
            targets = [a for a in args if not a.startswith("-")]
            recursive = any("r" in a.lower() for a in args if a.startswith("-"))
            if not targets:
                return SafeShellResult(1, "", "rm: 请指定路径")
            for t in targets:
                p = workspace.resolve_path(t, write=True)
                if p in (workspace.work_dir, workspace.outputs_dir):
                    return SafeShellResult(1, "", "rm: 禁止删除 work/ 或 outputs/ 根目录")
                if not p.exists():
                    continue
                if p.is_dir():
                    if not recursive:
                        return SafeShellResult(1, "", f"rm: {t} 是目录，请加 -r")
                    shutil.rmtree(p)
                else:
                    p.unlink()
            return SafeShellResult(0, "", "")

        if cmd == "zip":
            positional = [a for a in args if not a.startswith("-")]
            if len(positional) < 2:
                return SafeShellResult(1, "", "zip: 用法 zip <out.zip> <file_or_dir...>")
            out_zip = workspace.resolve_path(positional[0], write=True)
            out_zip.parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for src_arg in positional[1:]:
                    src = workspace.resolve_path(src_arg, write=False)
                    if src.is_file():
                        zf.write(src, arcname=src.name)
                    elif src.is_dir():
                        for fp in src.rglob("*"):
                            if fp.is_file():
                                zf.write(fp, arcname=str(fp.relative_to(src.parent).as_posix()))
            return SafeShellResult(0, f"Created {workspace.rel_posix(out_zip)}", "")

        if cmd == "unzip":
            if "-l" in args:
                positional = [a for a in args if not a.startswith("-")]
                if not positional:
                    return SafeShellResult(1, "", "unzip: 请指定 zip 文件")
                zpath = workspace.resolve_path(positional[0], write=False)
                with zipfile.ZipFile(zpath, "r") as zf:
                    names = [i.filename for i in zf.infolist()[:200]]
                return SafeShellResult(0, "\n".join(names), "")
            positional = [a for a in args if not a.startswith("-")]
            dest_dir = "work/extracted"
            if "-d" in args:
                d_idx = args.index("-d")
                if d_idx + 1 < len(args):
                    dest_dir = args[d_idx + 1]
                    positional = [a for i, a in enumerate(args) if not a.startswith("-") and i != d_idx + 1]
            if not positional:
                return SafeShellResult(1, "", "unzip: 请指定 zip 文件")
            zpath = workspace.resolve_path(positional[0], write=False)
            target_dir = workspace.resolve_path(dest_dir, write=True)
            target_dir.mkdir(parents=True, exist_ok=True)
            total_unpacked = 0
            extracted = 0
            with zipfile.ZipFile(zpath, "r") as zf:
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    total_unpacked += info.file_size
                    if total_unpacked > 80 * 1024 * 1024:
                        return SafeShellResult(1, "", "unzip: 解压体积超过安全上限 (80 MB)")
                    member_out = (target_dir / info.filename).resolve()
                    if target_dir != member_out and target_dir not in member_out.parents:
                        return SafeShellResult(403, "", f"unzip: 检测到 Zip Slip 路径穿越: {info.filename}")
                    member_out.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(info, "r") as src_fh:
                        member_out.write_bytes(src_fh.read())
                    extracted += 1
            return SafeShellResult(0, f"Extracted {extracted} files into {workspace.rel_posix(target_dir)}", "")

        return SafeShellResult(126, "", "", handled=False)

    except AppError as err:
        return SafeShellResult(126 if err.status == 403 else 1, "", err.message)
    except Exception as exc:
        return SafeShellResult(1, "", f"{cmd}: 执行失败 ({exc})")
