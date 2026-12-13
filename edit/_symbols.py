"""语法层：符号结构解析（12 种语言）+ 骨架渲染 + 编辑后校验。

Python 走标准库 ast；C/Java/Kotlin/C#/Go/Rust/PHP/Swift/JS/TS/Shell 走基于
正则+括号配对的 BraceParser。对外只暴露 get_parser() / build_skeleton() /
render_skeleton() / validate_source()，不涉及文件 IO。
"""

from dataclasses import dataclass
from dataclasses import field
import ast
import io
import re
import tokenize

from typing import Dict, List, Optional, Set, Tuple


@dataclass
class SymbolRange:
    """一个可定位符号的范围（1-based，含装饰器/注解）"""
    name: str
    kind: str          # function | class | method | interface | enum | type | ...
    start: int
    end: int
    signature: str     # 单行签名，用于骨架输出
    indent: str = ""       # 符号自身缩进
    body_start: int = 0    # 符号体首行（1-based）；无体则等于 start
    body_end: int = 0      # 符号体末行（1-based）；无体则等于 end


@dataclass
class ParseResult:
    language: str
    lines: int
    imports: List[str]
    globals: List[str]
    symbols: List[SymbolRange]
    calls: Dict[str, Set[str]] = field(default_factory=dict)
    warnings: List[str] = field(default_factory=list)


class PythonParser:
    """Python 解析器：使用 ast，得到最精确的符号范围与调用关系"""

    def __init__(self, code: str):
        self.code = code
        self.lines = code.splitlines()
        self.tree = ast.parse(code)

    def parse(self) -> ParseResult:
        imports: List[str] = []
        globals_: List[str] = []
        symbols: List[SymbolRange] = []
        calls: Dict[str, Set[str]] = {}

        for node in self.tree.body:
            if isinstance(node, ast.Import):
                imports += [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                imports.append(f"{mod}({','.join(a.name for a in node.names)})")
            elif isinstance(node, ast.Assign):
                for t in node.targets:
                    if isinstance(t, ast.Name):
                        globals_.append(t.id)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                symbols.append(self._func_sym(node, ""))
                calls[node.name] = self._calls_of(node)
            elif isinstance(node, ast.ClassDef):
                self._collect_class(node, "", symbols, calls)

        return ParseResult("python", len(self.lines), imports, globals_, symbols, calls)

    def _collect_class(self, node: ast.ClassDef, prefix: str,
                       symbols: List[SymbolRange], calls: Dict[str, Set[str]]) -> None:
        """登记类，并递归内部方法与嵌套类（Outer.Inner），避免嵌套结构丢失。"""
        name = f"{prefix}.{node.name}" if prefix else node.name
        symbols.append(self._class_sym(node, name))
        for child in node.body:
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                symbols.append(self._func_sym(child, name, kind="method"))
                calls[f"{name}.{child.name}"] = self._calls_of(child)
            elif isinstance(child, ast.ClassDef):
                self._collect_class(child, name, symbols, calls)

    @staticmethod
    def _start_line(node: ast.AST) -> int:
        decos = getattr(node, "decorator_list", None)
        if decos:
            return min(d.lineno for d in decos)
        return node.lineno

    def _indent_of(self, lineno: int) -> str:
        if 1 <= lineno <= len(self.lines):
            return re.match(r"[ \t]*", self.lines[lineno - 1]).group(0)
        return ""

    @staticmethod
    def _body_bounds(node: ast.AST) -> Tuple[int, int]:
        body = getattr(node, "body", None)
        if not body:
            return node.lineno, node.end_lineno
        return PythonParser._start_line(body[0]), body[-1].end_lineno

    def _func_sym(self, node: ast.AST, cls: str, kind: str = "function") -> SymbolRange:
        args = ast.unparse(node.args) if getattr(node, "args", None) else ""
        ret = f" -> {ast.unparse(node.returns)}" if node.returns else ""
        name = f"{cls}.{node.name}" if cls else node.name
        sig = f"{name}({args}){ret}"
        start = self._start_line(node)
        bs, be = self._body_bounds(node)
        return SymbolRange(name, kind, start, node.end_lineno, sig,
                           indent=self._indent_of(node.lineno), body_start=bs, body_end=be)

    def _class_sym(self, node: ast.ClassDef, name: str = None) -> SymbolRange:
        bases = ", ".join(ast.unparse(b) for b in node.bases)
        sig = f"class {node.name}" + (f"({bases})" if bases else "")
        bs, be = self._body_bounds(node)
        # 与函数一致：装饰器行属于符号范围，整段替换时不能漏掉
        return SymbolRange(name or node.name, "class", self._start_line(node),
                           node.end_lineno, sig, indent=self._indent_of(node.lineno),
                           body_start=bs, body_end=be)

    @staticmethod
    def _calls_of(node: ast.AST) -> Set[str]:
        out: Set[str] = set()
        for n in ast.walk(node):
            if isinstance(n, ast.Call):
                if isinstance(n.func, ast.Name):
                    out.add(n.func.id)
                elif isinstance(n.func, ast.Attribute):
                    out.add(n.func.attr)
        out.discard(getattr(node, "name", None))
        return out


class BraceParser:
    """大括号语言通用解析器基类：正则匹配签名 + 括号深度感知扫描求结束行

    子类覆盖 LANG / TYPE_PATTERNS / FUNC_PATTERNS / MEMBER_PATTERNS / IMPORT_PATTERNS。

    扫描规则（避免「无体声明吞掉下一个函数」）：
    - 从签名行起按字符扫描，圆括号深度归零后遇到的第一个 '{' 视为体开始，配对到 '}'；
    - 深度为零时遇到 ';'，或签名闭合后下一非空行不以 '{' 开头（表达式体 / 声明），
      则按单行符号处理；
    - '{' 在下一行（Allman 风格，C#/Java 常见）也能正确配对。
    """

    LANG = "text"
    TYPE_PATTERNS: List[Tuple[str, str]] = []
    FUNC_PATTERNS: List[str] = []
    MEMBER_PATTERNS: List[str] = []
    IMPORT_PATTERNS: List[str] = []
    CONTROL = {"if", "elif", "else", "for", "foreach", "while", "do", "switch", "case",
               "catch", "try", "finally", "return", "throw", "throws", "new", "delete",
               "using", "lock", "with", "await", "yield", "var", "sizeof", "typedef",
               "namespace", "echo", "local", "readonly", "super", "this",
               "then", "fi", "done", "esac", "eval", "exec", "exit", "shift"}

    def __init__(self, code: str):
        self.code = code
        self.lines = code.splitlines()
        # 屏蔽注释与字符串，避免 "// class Foo" 之类误匹配；保持行号不变
        self.clean = self._mask_comments_and_strings(code)
        self.clean = self._mask_preprocessor(self.clean)
        self.clean_lines = self.clean.splitlines()

    @staticmethod
    def _blank(segment: str) -> str:
        """把一段源码替换为等长的空白（保留换行），行号与列号都不漂移。"""
        return "".join("\n" if c == "\n" else " " for c in segment)

    @staticmethod
    def _mask_preprocessor(code: str) -> str:
        """只保留 `#if` 的第一分支，屏蔽 `#else/#elif` 分支，避免条件编译的
        两套花括号互相干扰。指令行自身也替换为空白，保持行号。"""
        lines = code.split("\n")
        out: List[str] = []
        stack: List[bool] = []          # True = 当前处于被屏蔽的第二分支
        continued = False
        for line in lines:
            stripped = line.lstrip()
            m = re.match(r"#\s*(if|ifdef|ifndef|elif|else|endif)\b", stripped)
            if m:
                kind = m.group(1)
                if kind in ("if", "ifdef", "ifndef"):
                    stack.append(False)
                elif kind in ("else", "elif") and stack:
                    stack[-1] = True
                elif kind == "endif" and stack:
                    stack.pop()
                out.append(" " * len(line))
                continued = line.rstrip().endswith("\\")
                continue
            # 其余预处理指令（#include/#define/#[attr] 等）与续行也整体屏蔽，
            # 避免宏定义里的括号参与配对。
            if stripped.startswith("#") or continued:
                out.append(" " * len(line))
                continued = line.rstrip().endswith("\\")
                continue
            continued = False
            out.append(" " * len(line) if any(stack) else line)
        return "\n".join(out)

    @classmethod
    def _mask_comments_and_strings(cls, code: str) -> str:
        out: List[str] = []
        i, n = 0, len(code)
        in_line = in_block = False
        quote: Optional[str] = None
        while i < n:
            c = code[i]
            nxt = code[i + 1] if i + 1 < n else ""
            if in_line:
                if c == "\n":
                    in_line = False
                    out.append(c)
                else:
                    out.append(" ")
                i += 1
                continue
            if in_block:
                if c == "*" and nxt == "/":
                    in_block = False
                    out.append("  ")
                    i += 2
                    continue
                out.append("\n" if c == "\n" else " ")
                i += 1
                continue
            if quote:
                # JS/TS 模板字符串：${...} 里是代码，必须继续参与符号扫描/重命名，
                # 只屏蔽字面量文本；否则 `x ${f()}` 里的调用会被漏改。
                if quote == "`" and c == "$" and nxt == "{":
                    end = cls._find_interp_end(code, i + 2)
                    if end is not None:
                        out.append("$ ")
                        out.append(cls._mask_comments_and_strings(code[i + 2:end]))
                        out.append(" ")
                        i = end + 1
                        continue
                if c == "\\":
                    out.append("  ")
                    i += 2
                    continue
                if c == quote:
                    quote = None
                out.append("\n" if c == "\n" else " ")
                i += 1
                continue
            # 三引号原始字符串（Kotlin/Swift/C# `"""`、Python 风格 `'''`）：
            # 必须先于单引号处理，否则第二、三个引号会被当成开/闭各一次，
            # 把后面的代码整体吞进字符串。
            if c in ('"', "'") and code.startswith(c * 3, i):
                term = code.find(c * 3, i + 3)
                end = n if term < 0 else term + 3
                out.append(cls._blank(code[i:end]))
                i = end
                continue
            if c == "/" and nxt == "/":
                in_line = True
                out.append("  ")
                i += 2
                continue
            if c == "/" and nxt == "*":
                in_block = True
                out.append("  ")
                i += 2
                continue
            # JS/TS 正则字面量：把 `/[}{()]/g` 当代码会让括号配平整个错位。
            # 仅在表达式起始位置（= ( , : ; [ ! & | ? { } return 等之后）识别，
            # 除法 `a / b` 不受影响。
            if c == "/" and cls.LANG in ("javascript", "typescript"):
                rx = cls._consume_regex(code, i)
                if rx is not None:
                    end, segment = rx
                    out.append(cls._blank(segment))
                    i = end
                    continue
            # Rust / C++ 原始字符串：转义规则不同，必须整段吞掉
            if c in "rRbB":
                prev = code[i - 1] if i > 0 else ""
                if not (prev.isalnum() or prev in "_."):
                    raw = cls._consume_raw_string(code, i)
                    if raw is not None:
                        end, segment = raw
                        out.append(cls._blank(segment))
                        i = end
                        continue
            # Rust 生命周期（'a / 'static / '_）不是字符字面量；否则会把
            # `&'a Response` 到下一个 `'` 之间的代码全部当成字符串屏蔽，
            # 导致函数体花括号被吞、块结束行滑到文件尾。
            if c == "'" and cls.LANG == "rust":
                j = i + 1
                if j < n and (code[j].isalpha() or code[j] == "_"):
                    k = j
                    while k < n and (code[k].isalnum() or code[k] == "_"):
                        k += 1
                    if k >= n or code[k] != "'":
                        out.append(" " * (k - i))
                        i = k
                        continue
            if c in ('"', "'", "`"):
                quote = c
                out.append(" ")
                i += 1
                continue
            out.append(c)
            i += 1
        return "".join(out)

    @staticmethod
    def _find_interp_end(code: str, start: int):
        """从 `${` 之后开始找匹配的 `}`（跳过内嵌字符串），返回下标或 None。"""
        n = len(code)
        depth = 1
        j = start
        quote = None
        while j < n:
            c = code[j]
            if quote:
                if c == "\\":
                    j += 2
                    continue
                if c == quote:
                    quote = None
            else:
                if c in ('"', "'", "`"):
                    quote = c
                elif c == "{":
                    depth += 1
                elif c == "}":
                    depth -= 1
                    if depth == 0:
                        return j
            j += 1
        return None

    @staticmethod
    def _consume_regex(code: str, i: int):
        """尝试消费 JS/TS 正则字面量；不是正则（除法）时返回 None。"""
        n = len(code)
        j = i - 1
        while j >= 0 and code[j] in " \t":
            j -= 1
        if j >= 0 and code[j] not in "=(,:;[!&|?{}~+-*%<>":
            k = j
            while k >= 0 and (code[k].isalnum() or code[k] == "_"):
                k -= 1
            word = code[k + 1:j + 1]
            if word not in ("return", "case", "typeof", "instanceof", "delete",
                            "void", "in", "of", "yield", "await"):
                return None
        k = i + 1
        in_class = False
        while k < n:
            ch = code[k]
            if ch == "\n":
                return None
            if ch == "\\":
                k += 2
                continue
            if ch == "[":
                in_class = True
            elif ch == "]":
                in_class = False
            elif ch == "/" and not in_class:
                k += 1
                while k < n and code[k].isalpha():
                    k += 1
                return k, code[i:k]
            k += 1
        return None

    @staticmethod
    def _consume_raw_string(code: str, i: int):
        """尝试在 i 处消费 Rust `r#"..."#` / C++ `R"delim(...)delim"` 原始字符串。"""
        n = len(code)
        # C++ 原始串优先：R"delim(...)delim"，内部允许出现普通双引号。
        cpp = re.match(r'R"(?P<d>[^(){}\\/\s]{0,16})\(', code[i:])
        if cpp:
            delim = cpp.group("d")
            body_start = i + cpp.end()
            term = ")" + delim + '"'
            end = code.find(term, body_start)
            end = n if end < 0 else end + len(term)
            return end, code[i:end]
        rust = re.match(r'(?:br|rb|b?r)(?P<h>#{0,})"', code[i:], re.IGNORECASE)
        if rust:
            hashes = rust.group("h")
            body_start = i + rust.end()
            term = '"' + hashes
            end = code.find(term, body_start)
            end = n if end < 0 else end + len(term)
            return end, code[i:end]
        return None

    # ---------------- 扫描 ----------------

    def _next_nonblank(self, i: int) -> Optional[int]:
        for j in range(i + 1, len(self.clean_lines)):
            if self.clean_lines[j].strip():
                return j
        return None

    def _scan(self, i: int) -> Tuple[int, bool, Optional[int]]:
        """从第 i 行（0-based）扫描签名与体，返回 (结束行, 是否有块, '{' 所在行)"""
        n = len(self.clean_lines)
        depth = 0
        seen_paren = False
        j = i
        while j < n:
            line = self.clean_lines[j]
            for k, c in enumerate(line):
                if c == "(":
                    depth += 1
                    seen_paren = True
                elif c == ")":
                    depth -= 1
                elif depth <= 0:
                    if c == "{":
                        return self._pair(j, k)
                    if c == ";":
                        return j, False, None
            if seen_paren and depth <= 0:
                nxt = self._next_nonblank(j)
                if nxt is None or not self.clean_lines[nxt].lstrip().startswith("{"):
                    return j, False, None
                j = nxt
                continue
            j += 1
        return n - 1, False, None

    def _pair(self, j: int, k: int) -> Tuple[int, bool, Optional[int]]:
        depth = 0
        for i in range(j, len(self.clean_lines)):
            start = k if i == j else 0
            for c in self.clean_lines[i][start:]:
                if c == "{":
                    depth += 1
                elif c == "}":
                    depth -= 1
                    if depth == 0:
                        return i, True, j
        return len(self.clean_lines) - 1, True, j

    def _is_control(self, stripped: str) -> bool:
        head = re.match(r"[A-Za-z_]\w*", stripped)
        return bool(head) and head.group(0) in self.CONTROL

    def _indent_of(self, i: int) -> str:
        if 0 <= i < len(self.lines):
            return re.match(r"[ \t]*", self.lines[i]).group(0)
        return ""

    def _anchor_start(self, i: int) -> int:
        """把紧邻的注解/装饰器行（@Override 等）并入符号起点"""
        j = i
        while j - 1 >= 0 and self.clean_lines[j - 1].lstrip().startswith("@"):
            j -= 1
        return j

    @staticmethod
    def _clean_sig(line: str) -> str:
        return re.sub(r"\s*\{?\s*$", "", line.strip())[:120]

    def _collect_calls(self, start: int, end: int) -> Set[str]:
        out: Set[str] = set()
        text = "\n".join(self.clean_lines[start:end + 1])
        for m in re.finditer(r"\b([A-Za-z_]\w*)\s*\(", text):
            name = m.group(1)
            if name not in self.CONTROL:
                out.add(name)
        return out

    # ---------------- 解析 ----------------

    def parse(self) -> ParseResult:
        imports: List[str] = []
        symbols: List[SymbolRange] = []
        calls: Dict[str, Set[str]] = {}

        i, n = 0, len(self.clean_lines)
        while i < n:
            stripped = self.clean_lines[i].strip()
            if not stripped or self._is_control(stripped):
                i += 1
                continue
            for pat in self.IMPORT_PATTERNS:
                m = re.match(pat, self.lines[i].strip())
                if m:
                    imports.append(m.group(1))
                    break
            end, has_block, brace = self._match_at(i, "", symbols, calls)
            if end is None:
                i += 1
                continue
            i = end + 1 if has_block else i + 1
        warnings: List[str] = []
        # 屏蔽注释/字符串/预处理器之后，花括号应当配平；不配平说明有宏、模板或
        # 语法错误，符号边界可能被截断，明确告知而不是静默返回半截范围。
        net = self.clean.count("{") - self.clean.count("}")
        if net:
            warnings.append(f"花括号未配平（差 {net} 个），符号范围可能不完整")
        return ParseResult(self.LANG, len(self.lines), imports, [], symbols, calls, warnings)

    def _match_at(self, i: int, prefix: str, symbols: List[SymbolRange],
                  calls: Dict[str, Set[str]], outer_end: Optional[int] = None):
        """尝试把第 i 行解析为类型/函数符号；成功则登记并返回 (结束行, 是否有块)"""
        stripped = self.clean_lines[i].strip()
        hit = None
        for pat, kind in self.TYPE_PATTERNS:
            m = re.match(pat, stripped)
            if m:
                hit = (m, kind)
                break
        if hit is None:
            pats = (self.MEMBER_PATTERNS or self.FUNC_PATTERNS) if prefix else self.FUNC_PATTERNS
            for pat in pats:
                m = re.match(pat, stripped)
                if m:
                    hit = (m, "method" if prefix else "function")
                    break
        if hit is None:
            return None, False, None

        m, kind = hit
        end, has_block, brace = self._scan(i)
        if outer_end is not None and end > outer_end:
            return None, False, None
        start = self._anchor_start(i)
        raw_name = m.group("name")
        name = f"{prefix}.{raw_name}" if prefix else raw_name
        if has_block and brace == end:      # 单行块：体与符号同行
            body_start = body_end = i + 1
        elif has_block:
            body_start, body_end = brace + 2, end
        else:
            body_start = body_end = end + 1
        symbols.append(SymbolRange(
            name=name, kind=kind, start=start + 1, end=end + 1,
            signature=self._signature(raw_name, prefix, kind, self.lines[i].strip()),
            indent=self._indent_of(start), body_start=body_start, body_end=body_end))
        if kind in ("function", "method"):
            cs = self._collect_calls(i, end)
            cs -= {name, raw_name, raw_name.split("::")[-1]}
            calls[name] = cs
        if has_block and kind not in ("function", "method"):
            self._parse_members(i, end, name, symbols, calls)
        return end, has_block, brace

    def _signature(self, raw_name: str, prefix: str, kind: str, stripped: str) -> str:
        sig = self._clean_sig(stripped)
        if not prefix:
            return sig
        if kind not in ("function", "method"):
            return f"{prefix}.{raw_name}"
        pm = re.search(r"\(([^)]*)\)", sig)
        args = pm.group(1).strip() if pm else ""
        return f"{prefix}.{raw_name}({args})"

    def _parse_members(self, start: int, end: int, cls_name: str,
                       symbols: List[SymbolRange], calls: Dict[str, Set[str]]) -> None:
        """在类型体内扫一遍，把成员登记为 ClassName.member（跳过嵌套块）"""
        i = start + 1
        while i < end:
            stripped = self.clean_lines[i].strip()
            if not stripped or self._is_control(stripped):
                i += 1
                continue
            m_end, has_block, _ = self._match_at(i, cls_name, symbols, calls, outer_end=end)
            if m_end is None:
                i += 1
                continue
            i = m_end + 1 if has_block else i + 1


class JavaParser(BraceParser):
    LANG = "java"
    IMPORT_PATTERNS = [r"^import\s+(?:static\s+)?([\w\.\*]+)\s*;"]
    TYPE_PATTERNS = [
        (r"^(?:(?:public|private|protected|static|final|abstract|sealed|non-sealed|strictfp)\s+)*"
         r"(?:class|interface|enum|record|@interface)\s+(?P<name>\w+)", "class"),
    ]
    FUNC_PATTERNS = [
        r"^(?:(?:public|private|protected|static|final|synchronized|abstract|native|default|\s)*"
        r"[\w<>\[\],\?\.\s]+?)\s+(?P<name>\w+)\s*(?:<[^>]*>)?\s*\(",
        r"^(?:(?:public|private|protected)\s+)*(?P<name>[A-Z]\w*)\s*\(",   # 构造器
    ]


class KotlinParser(BraceParser):
    LANG = "kotlin"
    IMPORT_PATTERNS = [r"^import\s+([\w\.\*]+)"]
    TYPE_PATTERNS = [
        (r"^(?:(?:public|private|internal|protected|open|abstract|sealed|data|inner|value|"
         r"annotation|enum|actual|expect|companion)\s+)*"
         r"(?:class|interface|object)\s+(?P<name>\w+)", "class"),
    ]
    FUNC_PATTERNS = [
        r"^(?:(?:public|private|internal|protected|open|override|suspend|inline|operator|infix|"
        r"tailrec|external|actual|expect|abstract)\s+)*"
        r"fun\s+(?:<[^>]*>\s*)?(?:[\w\.]+\.)?(?P<name>\w+)\s*\(",
    ]


class CppParser(BraceParser):
    LANG = "cpp"
    IMPORT_PATTERNS = [r"^[ \t]*#[ \t]*include\s*[<\"]([^>\"]+)[>\"]"]
    TYPE_PATTERNS = [
        (r"^(?:template\s*<[^>]*>\s*)?(?:class|struct|union)\s+(?P<name>\w+)(?!\s*;)", "class"),
    ]
    FUNC_PATTERNS = [
        r"^(?:template\s*<[^>]*>\s*)?(?:[\w:<>,\*&\s~]+?)\s+(?P<name>~?\w+(?:::\w+)*)\s*\(",
    ]
    MEMBER_PATTERNS = FUNC_PATTERNS + [
        r"^(?:(?:explicit|constexpr|virtual|inline)\s+)*(?P<name>~?[A-Z]\w*)\s*\(",   # 构造/析构
    ]


class CSharpParser(BraceParser):
    LANG = "csharp"
    IMPORT_PATTERNS = [r"^using\s+([\w\.]+)\s*;"]
    TYPE_PATTERNS = [
        (r"^(?:(?:public|private|protected|internal|abstract|sealed|static|partial|readonly|"
         r"unsafe|ref|file|scoped)\s+)*"
         r"(?:class|interface|struct|enum|record|namespace)\s+(?P<name>[\w\.]+)", "class"),
    ]
    FUNC_PATTERNS = [
        r"^(?:(?:public|private|protected|internal|static|virtual|override|abstract|async|sealed|"
        r"partial|extern|unsafe|readonly|new|const|\s)*"
        r"[\w<>\[\],\?\.\s]+?)\s+(?P<name>\w+)\s*(?:<[^>]*>)?\s*\(",
        r"^(?:(?:public|private|protected|internal|static)\s+)*(?P<name>[A-Z]\w*)\s*\(",   # 构造器
    ]
    CONTROL = BraceParser.CONTROL - {"namespace", "using", "readonly"}


class GoParser(BraceParser):
    LANG = "go"
    IMPORT_PATTERNS = [r'^\s*["`]([^"`]+)["`]\s*$', r'^import\s+(?:\(\s*)?["`]([^"`]+)["`]']
    TYPE_PATTERNS = [
        (r"^type\s+(?P<name>\w+)\s+(?:struct|interface)\b", "class"),
        (r"^type\s+(?P<name>\w+)\b", "type"),
    ]
    FUNC_PATTERNS = [
        r"^func\s+(?:\([^)]*\)\s*)?(?P<name>\w+)\s*\(",
    ]


class RustParser(BraceParser):
    LANG = "rust"
    IMPORT_PATTERNS = [r"^use\s+([\w:]+)"]
    TYPE_PATTERNS = [
        (r"^(?:pub(?:\([^)]*\))?\s+)?(?:unsafe\s+)?impl(?:<[^>]*>)?\s+[\w:<>]+\s+for\s+(?P<name>\w+)",
         "class"),
        (r"^(?:pub(?:\([^)]*\))?\s+)?(?:unsafe\s+)?impl(?:<[^>]*>)?\s+(?P<name>\w+)", "class"),
        (r"^(?:pub(?:\([^)]*\))?\s+)?(?:struct|enum|trait|union|type)\s+(?P<name>\w+)", "type"),
    ]
    FUNC_PATTERNS = [
        r'^(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:const\s+)?(?:unsafe\s+)?'
        r'(?:extern\s+"[^"]*"\s+)?fn\s+(?P<name>\w+)',
    ]


class PhpParser(BraceParser):
    LANG = "php"
    IMPORT_PATTERNS = [r"^use\s+([\w\\]+)"]
    TYPE_PATTERNS = [
        (r"^(?:(?:abstract|final|readonly)\s+)*(?:class|interface|trait|enum)\s+(?P<name>\w+)",
         "class"),
    ]
    FUNC_PATTERNS = [
        r"^(?:(?:public|private|protected|static|final|abstract)\s+)*function\s+&?\s*"
        r"(?P<name>\w+)\s*\(",
    ]
    CONTROL = BraceParser.CONTROL - {"using", "readonly"}


class SwiftParser(BraceParser):
    LANG = "swift"
    IMPORT_PATTERNS = [r"^import\s+(?:\w+\s+)?(\w+)"]
    TYPE_PATTERNS = [
        (r"^(?:(?:public|private|fileprivate|internal|open|final|indirect)\s+)*"
         r"(?:class|struct|enum|protocol|extension|actor)(?!\s+func\b)\s+(?P<name>\w+)", "class"),
    ]
    FUNC_PATTERNS = [
        r"^(?:(?:public|private|fileprivate|internal|open|static|class|final|override|mutating|"
        r"nonmutating|async|convenience|required|dynamic)\s+)*func\s+(?P<name>\w+)",
    ]


class JavaScriptParser(BraceParser):
    LANG = "javascript"
    IMPORT_PATTERNS = [
        r"^import\s+.*?from\s+['\"]([^'\"]+)['\"]",
        r"^import\s+['\"]([^'\"]+)['\"]",
        r"^(?:const|let|var)\s+\w+\s*=\s*require\(['\"]([^'\"]+)['\"]\)",
    ]
    TYPE_PATTERNS = [
        (r"^(?:export\s+)?(?:default\s+)?(?:declare\s+)?(?:abstract\s+)?"
         r"(?:class|interface)\s+(?P<name>\w+)", "class"),
        (r"^(?:export\s+)?(?:declare\s+)?(?:const\s+)?enum\s+(?P<name>\w+)", "enum"),
        (r"^(?:export\s+)?(?:declare\s+)?type\s+(?P<name>\w+)\s*[=<]", "type"),
    ]
    FUNC_PATTERNS = [
        r"^(?:export\s+)?(?:declare\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s*(?P<name>\w+)\s*\(",
        r"^(?:export\s+)?(?:const|let|var)\s+(?P<name>\w+)\s*(?::[^=]+)?=\s*(?:async\s*)?"
        r"(?:\([^)]*\)|[\w$]+)\s*(?::[^=]+)?=>",
        r"^(?:export\s+)?(?:const|let|var)\s+(?P<name>\w+)\s*(?::[^=]+)?=\s*(?:async\s+)?function",
    ]
    MEMBER_PATTERNS = FUNC_PATTERNS + [
        r"^(?:(?:public|private|protected|static|readonly|async|override|abstract|declare|"
        r"get|set|\*)\s+)*(?P<name>\w+)\s*(?:<[^>]*>)?\s*\(",
    ]
    CONTROL = BraceParser.CONTROL - {"readonly"}


class TypeScriptParser(JavaScriptParser):
    LANG = "typescript"


class ShellParser(BraceParser):
    LANG = "shell"
    IMPORT_PATTERNS = [
        r"^source\s+(\S+)",
        r"^\.\s+(\S+)",
    ]
    TYPE_PATTERNS: List[Tuple[str, str]] = []
    FUNC_PATTERNS = [
        r"^(?:function\s+)?(?P<name>[A-Za-z_]\w*)\s*\(\s*\)",
        r"^function\s+(?P<name>[A-Za-z_]\w*)",
    ]
    CONTROL = {"if", "then", "elif", "else", "fi", "for", "while", "until", "do", "done",
               "case", "esac", "return", "echo", "export", "source", "local",
               "declare", "readonly", "set", "shift", "exit", "eval", "exec", "trap", "cd"}

    def _collect_calls(self, start: int, end: int) -> Set[str]:
        """只取每条命令的首个词（管道/&&/; 分段），过滤关键字、赋值与变量"""
        out: Set[str] = set()
        for i in range(start, min(end + 1, len(self.lines))):
            line = self.lines[i].strip()
            if not line or line.startswith("#"):
                continue
            for seg in re.split(r"\|\||&&|[|;]", line):
                seg = seg.strip()
                if not seg:
                    continue
                while re.match(r"^[A-Za-z_]\w*=\S*\s", seg + " "):
                    seg = seg.split(None, 1)[1] if " " in seg else ""
                tok = seg.split(None, 1)[0] if seg else ""
                tok = tok.strip('"\'`$(){}')
                if re.fullmatch(r"[A-Za-z_][\w\.\-]*", tok) and tok not in self.CONTROL:
                    out.add(tok)
        return out


PARSERS = {
    "python": PythonParser, "py": PythonParser,
    "java": JavaParser,
    "kotlin": KotlinParser, "kt": KotlinParser, "kts": KotlinParser,
    "c": CppParser, "cpp": CppParser, "cc": CppParser, "cxx": CppParser,
    "h": CppParser, "hpp": CppParser,
    "csharp": CSharpParser, "cs": CSharpParser,
    "go": GoParser,
    "rust": RustParser, "rs": RustParser,
    "php": PhpParser,
    "swift": SwiftParser,
    "javascript": JavaScriptParser, "js": JavaScriptParser, "jsx": JavaScriptParser,
    "mjs": JavaScriptParser, "cjs": JavaScriptParser,
    "typescript": TypeScriptParser, "ts": TypeScriptParser, "tsx": TypeScriptParser,
    "shell": ShellParser, "sh": ShellParser, "bash": ShellParser, "zsh": ShellParser,
}

_C_LIKE = {"c", "cpp", "csharp", "java", "kotlin", "go", "rust", "php", "swift",
           "javascript", "typescript"}


_LANG_ALIAS = {
    "py": "python", "kt": "kotlin", "kts": "kotlin", "cc": "cpp", "cxx": "cpp",
    "h": "c", "hpp": "cpp", "cs": "csharp", "js": "javascript", "jsx": "javascript",
    "mjs": "javascript", "cjs": "javascript", "ts": "typescript", "tsx": "typescript",
    "sh": "shell", "bash": "shell", "zsh": "shell", "rs": "rust",
}


def _normalize_language(language: str) -> str:
    key = (language or "").strip().lower().lstrip(".")
    return _LANG_ALIAS.get(key, key)


def get_parser(code: str, language: str):
    key = _normalize_language(language)
    cls = PARSERS.get(key) or PARSERS.get(language or "")
    if not cls:
        supported = ", ".join(sorted({_LANG_ALIAS.get(k, k) for k in PARSERS} - set(_LANG_ALIAS)))
        raise ValueError(f"不支持的语言 {language}（可用: {supported}）")
    return cls(code)


def _rename_python(code: str, old: str, new: str):
    lines = code.splitlines(keepends=True)

    def offset(pos):
        row, col = pos
        return sum(len(line) for line in lines[:row - 1]) + col

    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(code).readline))
    except (tokenize.TokenError, IndentationError):
        return None, 0
    spans = [(offset(t.start), offset(t.end)) for t in tokens
             if t.type == tokenize.NAME and t.string == old]
    for start, end in reversed(spans):
        code = code[:start] + new + code[end:]
    return code, len(spans)


def rename_in_source(code: str, language: str, old: str, new: str):
    """按词边界重命名（单个文件内）；Python 用 tokenize，其余复用屏蔽文本。

    返回 (new_code, count)。Python 无法 tokenize 时返回 (None, 0)。
    """
    if _normalize_language(language) == "python":
        return _rename_python(code, old, new)
    parser = get_parser(code, language)
    clean = parser.clean
    if len(clean) != len(code):          # 理论上等长；不等长时退回正则直接替换
        return re.sub(r"\b" + re.escape(old) + r"\b", new, code), \
            len(re.findall(r"\b" + re.escape(old) + r"\b", code))
    spans = [m.span() for m in re.finditer(r"\b" + re.escape(old) + r"\b", clean)]
    for start, end in reversed(spans):
        code = code[:start] + new + code[end:]
    return code, len(spans)


def _brace_balance(clean: str) -> Tuple[bool, Optional[str]]:
    """编辑后校验：括号是否配对（输入需已屏蔽注释/字符串）。"""
    pairs = {")": "(", "]": "[", "}": "{"}
    stack: List[str] = []
    for ch in clean:
        if ch in "([{":
            stack.append(ch)
        elif ch in ")]}":
            if not stack or stack[-1] != pairs[ch]:
                return False, f"括号不匹配：多余的 '{ch}'"
            stack.pop()
    if stack:
        return False, f"括号未闭合：'{stack[-1]}'"
    return True, None


def validate_source(code: str, language: str) -> Tuple[bool, Optional[str]]:
    """写盘前语法校验。Python 用 ast；类 C 语言做括号配对；纯文本/未知语言跳过。"""
    key = _normalize_language(language)
    if not key or key not in PARSERS:
        return True, None
    if key == "python":
        try:
            ast.parse(code)
            return True, None
        except SyntaxError as e:
            return False, f"{e.msg}（第 {e.lineno} 行）"
    try:
        parser = get_parser(code, language)
    except Exception as e:
        return False, str(e)
    if key in _C_LIKE:
        return _brace_balance(parser.clean)
    return True, None


MAX_SYMBOLS = 200


def render_skeleton(parsed: ParseResult, limit: int = MAX_SYMBOLS, with_calls: bool = False,
                    start_line: Optional[int] = None):
    """渲染紧凑骨架，返回 (text, truncated, next_start_line)

    每个符号一行：`签名  L起-止`；成员缩进两格。超 limit 行截断并给出续看行号。
    """
    syms = parsed.symbols
    if start_line:
        syms = [s for s in syms if s.end >= start_line]
    head = [f"{parsed.language} | {parsed.lines} lines"]
    if parsed.imports:
        head.append(f"imports: {', '.join(parsed.imports[:40])}")
    if parsed.globals:
        head.append(f"globals: {', '.join(parsed.globals[:40])}")
    out: List[str] = list(head)
    truncated = False
    next_start = None
    for idx, s in enumerate(syms):
        if len(out) - len(head) >= limit:
            truncated = True
            next_start = s.start
            break
        indent = "  " if s.kind == "method" else ""
        out.append(f"{indent}{s.signature}  L{s.start}-{s.end}")
    if with_calls and parsed.calls:
        rows = [f"  {k} -> {', '.join(sorted(v)[:12])}" for k, v in parsed.calls.items() if v]
        if rows:
            out.append("calls:")
            out += rows[:limit]
            if len(rows) > limit:
                truncated = True
    return "\n".join(out), truncated, next_start


def build_skeleton(code: str, language: str, limit: int = MAX_SYMBOLS, with_calls: bool = False,
                   start_line: Optional[int] = None):
    """解析 code 并返回骨架（解析失败抛异常，由调用方转错误信封）"""
    parsed = get_parser(code, language).parse()
    parsed.language = _normalize_language(language) or parsed.language
    return render_skeleton(parsed, limit, with_calls, start_line)


MAX_CANDIDATES = 30


def _is_plain(language) -> bool:
    """语言为空或不在解析器表中时按纯文本处理（md/txt/json 等）"""
    key = _normalize_language(language)
    return not key or key not in PARSERS

_PY_BLOCK_TYPES = [ast.If, ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith,
                   ast.Try, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef]
if hasattr(ast, "Match"):
    _PY_BLOCK_TYPES.append(ast.Match)


def enclosing_block(code: str, language: str, line: int):
    """返回包含指定 1-based 行的最小语法块 (start, end, kind)；找不到返回 None。

    Python 优先选 if/for/while/with/try/def/class 等复合语句（至少 2 行），
    没有复合块时退化为最小语句；大括号语言用括号配对取最内层 {}。
    纯文本/解析失败返回 None（由调用方报 block_not_found）。
    """
    key = _normalize_language(language)
    if key == "python":
        try:
            tree = ast.parse(code)
        except SyntaxError:
            return None
        best = None
        fallback = None
        for node in ast.walk(tree):
            if not isinstance(node, ast.stmt):
                continue
            start = PythonParser._start_line(node)
            end = getattr(node, "end_lineno", None)
            if end is None or not (start <= line <= end):
                continue
            span = end - start
            kind = f"{type(node).__name__.lower()} block"
            if isinstance(node, tuple(_PY_BLOCK_TYPES)) and end > start:
                if best is None or span < best[0]:
                    best = (span, start, end, kind)
            if fallback is None or span < fallback[0]:
                fallback = (span, start, end, kind)
        chosen = best or fallback
        return (chosen[1], chosen[2], chosen[3]) if chosen else None

    try:
        parser = get_parser(code, language)
    except ValueError:
        return None
    stack: List[int] = []
    candidates: List[Tuple[int, int]] = []
    for row, text in enumerate(parser.clean.splitlines(), 1):
        for ch in text:
            if ch == "{":
                stack.append(row)
            elif ch == "}" and stack:
                start = stack.pop()
                if start <= line <= row:
                    candidates.append((start, row))
    if not candidates:
        return None
    start, end = min(candidates, key=lambda pair: pair[1] - pair[0])
    return start, end, "brace block"