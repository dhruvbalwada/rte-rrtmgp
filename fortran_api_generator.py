"""Generate an API-only Fortran module from a kernel implementation file.

Sibling of ``cbind_generator.py``. For a kernel module containing
subroutines declared with ``bind(C, name="...")``, produce an API-only
module containing interface stubs only (no bodies, no helpers, no
``contains``). The generated module is what downstream code compiles
against when the real implementation lives in another language (e.g.,
CUDA), and is kept in sync with the source by regenerating at build time.

See issue #357.
"""

import argparse
import re
import sys
from pathlib import Path


MODULE_START_RE = re.compile(
    r"^\s*module\s+(\w+)\s*$", re.IGNORECASE | re.MULTILINE
)
MODULE_END_RE = re.compile(
    r"^\s*end\s+module\b", re.IGNORECASE | re.MULTILINE
)
CONTAINS_RE = re.compile(r"^\s*contains\s*$", re.IGNORECASE | re.MULTILINE)

USE_LINE_RE = re.compile(r"^\s*use\b", re.IGNORECASE)
USE_MO_RTE_KIND_RE = re.compile(
    r"^\s*use\s+mo_rte_kind\b[^\n]*$", re.IGNORECASE | re.MULTILINE
)

PUBLIC_LINE_RE = re.compile(r"^\s*public\s*::\s*(.*)$", re.IGNORECASE)

# interface <Name>
#   module procedure A, B, C
#   [module procedure D]
# end interface [<Name>]
GENERIC_INTERFACE_RE = re.compile(
    r"^\s*interface\s+(\w+)\s*\n"
    r"((?:\s*(?:module\s+procedure[^\n]*|!.*)\n)+)"
    r"\s*end\s+interface(?:\s+\w+)?\s*\n",
    re.IGNORECASE | re.MULTILINE,
)

BARE_PUBLIC_RE = re.compile(r"^\s*public\s*$", re.IGNORECASE | re.MULTILINE)

SUBROUTINE_START_RE = re.compile(
    r"^(\s*)((?:pure\s+|elemental\s+)*)subroutine\s+(\w+)\b",
    re.IGNORECASE | re.MULTILINE,
)

BIND_C_RE = re.compile(r"bind\s*\(\s*C\s*,\s*name\s*=", re.IGNORECASE)


def extract_module_name(source):
    m = MODULE_START_RE.search(source)
    if not m:
        raise ValueError("No `module <name>` declaration found.")
    return m.group(1), m.start(), m.end()


def extract_copyright_header(source, module_start):
    return source[:module_start]


def extract_module_use_statements(source, module_header_end):
    """Collect module-level `use ...` lines before `implicit none` / `private` / `public`.

    Returns them as a list of raw source lines (newline-terminated).
    """
    lines = source[module_header_end:].splitlines(keepends=True)
    collected = []
    for line in lines:
        stripped = line.strip().lower()
        if not stripped:
            continue
        if stripped.startswith("implicit") or stripped.startswith("private") \
                or stripped.startswith("public") or stripped.startswith("interface") \
                or stripped.startswith("contains"):
            break
        if USE_LINE_RE.match(line):
            collected.append(line)
    return collected


def extract_mo_rte_kind_use(source):
    """Return the module-level `use mo_rte_kind, only: ...` line (or a default)."""
    m = USE_MO_RTE_KIND_RE.search(source)
    if m:
        return m.group(0).strip()
    return "use mo_rte_kind, only: wp, wl"


def extract_public_list(source):
    """Parse `public :: a, b, c` across line continuations.

    Returns ``(names, bare_public)`` where ``bare_public`` is True if the
    module instead uses a standalone ``public`` declaration (which makes
    every symbol public by default).
    """
    if BARE_PUBLIC_RE.search(source):
        return [], True
    lines = source.splitlines()
    collected = []
    in_public = False
    for line in lines:
        if not in_public:
            m = PUBLIC_LINE_RE.match(line)
            if not m:
                continue
            in_public = True
            content = m.group(1)
        else:
            content = line
        # Strip trailing comment.
        content = re.sub(r"\s*!.*$", "", content).strip()
        if content.endswith("&"):
            collected.append(content[:-1].strip())
        else:
            collected.append(content)
            break
    raw = ", ".join(collected)
    return [n.strip() for n in raw.split(",") if n.strip()], False


def extract_generic_interfaces(source):
    """Return [(name, [procedure_names])] in source order."""
    results = []
    for m in GENERIC_INTERFACE_RE.finditer(source):
        name = m.group(1)
        body = m.group(2)
        procs = []
        for line in body.splitlines():
            stripped = re.sub(
                r"^\s*module\s+procedure\s+", "", line, flags=re.IGNORECASE
            )
            stripped = re.sub(r"\s*!.*$", "", stripped)
            for n in stripped.split(","):
                n = n.strip().strip("&").strip()
                if n:
                    procs.append(n)
        results.append((name, procs))
    return results


def find_subroutine_blocks(source):
    """Yield (name, full_block_text) for each `subroutine NAME ... end subroutine NAME`.

    Only looks inside the `contains` section of the module, so that the
    `module procedure` references inside generic interfaces aren't mistaken
    for subroutine bodies.
    """
    contains = CONTAINS_RE.search(source)
    if not contains:
        return
    end_mod = MODULE_END_RE.search(source, pos=contains.end())
    body_end = end_mod.start() if end_mod else len(source)
    body = source[contains.end():body_end]
    offset = contains.end()

    for start in SUBROUTINE_START_RE.finditer(body):
        name = start.group(3)
        end_pat = re.compile(
            rf"^\s*end\s+subroutine\s+{re.escape(name)}\b.*\n",
            re.IGNORECASE | re.MULTILINE,
        )
        end_m = end_pat.search(body, pos=start.end())
        if not end_m:
            continue
        yield name, body[start.start():end_m.end()], offset + start.start()


def block_is_bind_c(block):
    # Limit to text before first `end subroutine` (signature + body header).
    return bool(BIND_C_RE.search(block))


_BIND_OPEN_RE = re.compile(r"bind\s*\(", re.IGNORECASE)


def _signature_is_complete(text):
    """True when `text` contains bind(...) with a balanced closing `)`."""
    no_comments = re.sub(r"!.*$", "", text, flags=re.MULTILINE)
    matches = list(_BIND_OPEN_RE.finditer(no_comments))
    if not matches:
        return False
    open_end = matches[-1].end()  # position right after `bind(`
    depth = 1
    for ch in no_comments[open_end:]:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return True
    return False


def extract_signature(block):
    """Return (signature_lines, remaining_lines) for a subroutine block."""
    lines = block.splitlines(keepends=True)
    start_idx = None
    for i, line in enumerate(lines):
        if SUBROUTINE_START_RE.match(line):
            start_idx = i
            break
    if start_idx is None:
        return [], lines

    sig = [lines[start_idx]]
    i = start_idx
    while not _signature_is_complete("".join(sig)):
        i += 1
        if i >= len(lines):
            break
        sig.append(lines[i])
    return sig, lines[i + 1:]


_TYPE_DECL_RE = re.compile(
    r"^\s*(integer|real|logical|character|complex|double\s+precision|class|type)\b",
    re.IGNORECASE,
)


def _fold_continuations(lines):
    """Group input lines into logical lines, respecting `&` continuations.

    Returns a list of strings, each being one logical line (possibly
    containing embedded newlines).
    """
    logical = []
    buf = []
    for line in lines:
        buf.append(line)
        # Strip trailing comment from the line for continuation detection.
        no_comment = re.sub(r"!.*$", "", line).rstrip()
        if no_comment.endswith("&"):
            continue
        logical.append("".join(buf))
        buf = []
    if buf:
        logical.append("".join(buf))
    return logical


def extract_arg_declarations(rest_lines):
    """Pick argument-declaration logical lines (those with `intent(...)`),
    preserving interleaved doc-comment-only logical lines. Stop at the first
    non-declaration logical line (e.g., a local variable or a statement)."""
    result = []
    for logical in _fold_continuations(rest_lines):
        stripped = logical.strip()
        # Fully blank.
        if not stripped:
            if result:
                result.append(logical)
            continue
        # Entirely comment lines (each non-blank sub-line starts with `!`).
        is_comment_only = all(
            (not l.strip()) or l.lstrip().startswith("!")
            for l in logical.splitlines()
        )
        if is_comment_only:
            if result:
                result.append(logical)
            continue
        # Argument declaration: starts with a Fortran type AND contains intent.
        if _TYPE_DECL_RE.match(stripped) and re.search(
            r"\bintent\s*\(", logical, re.IGNORECASE
        ):
            result.append(logical)
            continue
        # Anything else (local var, executable statement) ends the arg block.
        break
    while result and not result[-1].strip():
        result.pop()
    return result


def _reindent(lines, source_indent_width, target_indent):
    """Strip up to ``source_indent_width`` leading spaces and prepend ``target_indent``."""
    out = []
    for line in lines:
        if not line.strip():
            out.append(line)
            continue
        stripped = line.lstrip(" ")
        lead = len(line) - len(stripped)
        drop = min(lead, source_indent_width)
        out.append(target_indent + line[drop:])
    return out


def build_interface_stub(block, mo_rte_kind_use, indent="    "):
    """Produce interface-stub text for a single subroutine block."""
    sig, rest = extract_signature(block)
    args = extract_arg_declarations(rest)

    # Normalize indentation: subroutine lives under `contains` at column 2;
    # target interface stub is indented to `indent` (default 4 spaces).
    source_indent = len(sig[0]) - len(sig[0].lstrip(" "))
    sig = _reindent(sig, source_indent, indent)
    args = _reindent(args, source_indent, indent)

    # Inner `use mo_rte_kind` goes inside the stub (interface-block scope).
    inner_use = f"{indent}  {mo_rte_kind_use}\n"

    name_m = SUBROUTINE_START_RE.match(sig[0])
    name = name_m.group(3) if name_m else "unknown"

    return "".join(sig) + inner_use + "".join(args) + f"{indent}end subroutine {name}\n"


def generate_api_module(source):
    module_name, mod_start, mod_end = extract_module_name(source)
    header = extract_copyright_header(source, mod_start)
    module_uses = extract_module_use_statements(source, mod_end)
    mo_rte_kind_use = extract_mo_rte_kind_use(source)
    public_list, bare_public = extract_public_list(source)
    generics = extract_generic_interfaces(source)

    blocks_by_name = {}
    block_order = []  # preserve source order for standalone stubs
    for name, block, _pos in find_subroutine_blocks(source):
        if block_is_bind_c(block):
            blocks_by_name[name] = block
            block_order.append(name)

    # Compute the set of publicly accessible names. A generic interface being
    # public exposes all of its procedures, so expand those.
    if bare_public:
        exposed = set(blocks_by_name)
    else:
        exposed = set(public_list)
        for name, procs in generics:
            if name in exposed:
                exposed.update(procs)

    covered = {p for _, procs in generics for p in procs}

    out = [header, f"module {module_name}\n"]
    out.extend(module_uses)
    out.append("  implicit none\n")
    if bare_public:
        out.append("  public\n")
    elif public_list:
        out.append(f"  public :: {', '.join(public_list)}\n")
    out.append("\n")

    # Named generic interfaces whose name is publicly exposed.
    for name, procs in generics:
        if not bare_public and name not in exposed:
            continue
        stubs = [
            build_interface_stub(blocks_by_name[p], mo_rte_kind_use)
            for p in procs
            if p in blocks_by_name
        ]
        if not stubs:
            continue
        out.append(f"  interface {name}\n")
        out.extend(stubs)
        out.append(f"  end interface {name}\n")
        out.append("\n")

    # Standalone bind(C) subroutines (each in its own anonymous interface),
    # limited to those that are publicly exposed.
    for name in block_order:
        if name in covered:
            continue
        if name not in exposed:
            continue
        out.append("  interface\n")
        out.append(build_interface_stub(blocks_by_name[name], mo_rte_kind_use))
        out.append("  end interface\n")
        out.append("\n")

    out.append(f"end module {module_name}\n")
    return "".join(out)


def main():
    parser = argparse.ArgumentParser(
        description="Generate an API-only Fortran module from a kernel impl.",
    )
    parser.add_argument(
        "-if", "--in-file", dest="input_file", type=str, required=True,
        help="Path to the Fortran kernel file.",
    )
    parser.add_argument(
        "-of", "--out-file", dest="output_file", type=str, required=True,
        help="Path where the generated API module will be written.",
    )
    args = parser.parse_args()

    src_path = Path(args.input_file)
    if not src_path.is_file():
        print(f"Error: input file not found: {src_path}", file=sys.stderr)
        sys.exit(1)

    source = src_path.read_text()
    generated = generate_api_module(source)

    out_path = Path(args.output_file)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(generated)
    print(f"Wrote {out_path}")


if __name__ == "__main__":
    main()
