#!/usr/bin/env python3
"""PreToolUse hook: prompt before Bash commands that delete files, edit them in
place (sed -i), or run git commit / git push. Deletions and in-place edits whose
targets are all under /tmp, or under a tmp directory inside the starting one,
are exempt. Auto-approve a command line only when every command on it is in
APPROVE_CMDS. Stay silent on everything else so the auto-mode classifier still
decides.

Only the word in command position counts, so `echo rm` is ignored. Commands
nested in subshells, substitutions, `bash -c`, `eval`, `trap`, `find -exec` and
wrappers such as sudo, xargs or ssh are checked too. A command that cannot be
parsed is matched with loose regexes instead and is never auto-approved.

Targets are resolved through variables assigned on the same command line and
through `cd`, but only where the assignment or `cd` is certain to have run. A path
printed by `mktemp` counts as tmp, assuming that mktemp succeeds."""
import json
import os
import posixpath
import re
import sys
from collections import Counter
from functools import partial
from itertools import takewhile

# Non-destructive commands. A command line is auto-approved only when every
# command on it starts with one of these and has no expansions or file redirects.
APPROVE_CMDS = [
    "ls", "pwd", "echo", "which", "cat", "head", "tail", "grep", "wc",
    "git status", "git diff", "git log", "git show",
]

SIMPLE_DELETE_CMDS = {"rm", "rmdir", "unlink", "shred", "srm", "wipe", "truncate", "trash"}
DELETE_ARG_TAKING = {
    "truncate": {"-s", "--size", "-r", "--reference"},
    "shred": {"-n", "--iterations", "-s", "--size", "--random-source"},
}
GIT_ARG_TAKING = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path"}
GIT_ASK_SUBCMDS = {"commit", "push"}
GIT_DELETE_SUBCMDS = {"rm", "clean"}
FIND_EXEC = {"-exec", "-execdir", "-ok", "-okdir"}
SHELLS = {"bash", "sh", "zsh", "dash", "ksh", "fish"}
RESERVED_WORDS = {"if", "then", "elif", "else", "do", "while", "until", "!"}
BLOCK_OPENERS = {"if", "while", "until", "for", "select", "case"}
BLOCK_CLOSERS = {"fi", "done", "esac"}
# These run the next word in the current shell, so `command cd` changes directory.
SHELL_PREFIXES = {"command", "builtin", "time"}
DIR_CHANGERS = {"cd", "pushd", "popd"}
STATE_RESETS = {"eval", "source", "."}
VAR_WRITERS = {
    "read", "for", "select", "unset", "printf", "mapfile", "readarray", "getopts",
    "declare", "typeset", "local", "readonly", "let", "wait",
}
SHELL_SET_VARS = {"PWD", "OLDPWD", "REPLY", "OPTARG", "_"}
MKTEMP_SETTINGS = {"PATH", "TMPDIR"}
EXIT_SIGNALS = {"EXIT", "0"}
# Unlike DEBUG, ERR or CHLD, these arrive only when something interrupts the line.
INTERRUPT_SIGNALS = {"HUP", "INT", "QUIT", "TERM", "1", "2", "3", "15"}
DIR_REMOVERS = SIMPLE_DELETE_CMDS | {"mv", "-delete"}
PREFIX_WRAPPERS = {
    "sudo", "doas", "env", "nice", "ionice", "nohup", "time", "timeout",
    "command", "exec", "builtin", "stdbuf", "setsid", "flock", "strace",
    "pkexec", "busybox",
}
# The wrapped command's targets come from somewhere else (stdin, another host,
# a container), so its deletions are never exempt.
INDIRECT_WRAPPERS = {"xargs", "parallel", "watch", "su", "ssh", "chroot", "docker", "podman", "kubectl"}
SCRIPT_ARG_WRAPPERS = {"su", "ssh", "watch"}
STDIN_SCRIPT_CMDS = SHELLS | {"ssh"}
DISPATCHED = (
    SIMPLE_DELETE_CMDS | SHELLS | PREFIX_WRAPPERS | INDIRECT_WRAPPERS
    | {"git", "sed", "gio", "find", "eval"}
)

GIT, SED, DELETE = "git", "sed", "delete"
ASK_REASONS = (
    (GIT, "runs git commit/push"),
    (SED, "edits files in place (sed -i)"),
    (DELETE, "can delete files"),
)
LOOSE_RES = {
    GIT: re.compile(r"\bgit\b[^\n;|&]*\b(?:commit|push)\b"),
    SED: re.compile(r"\bsed\b[^\n;|&]*\s(?:-[A-Za-z]*i|--in-place)"),
    DELETE: re.compile(
        r"(?:^|[^\w.-])(?:rm|rmdir|unlink|shred|srm|wipe|truncate|trash)(?:\s|$)"
        r"|\bgit\s+clean\b|\bfind\b.*\s-delete\b"
    ),
}

ASSIGNMENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\+?=")
SHELL_COMMAND_FLAG_RE = re.compile(r"-[A-Za-z]*c[A-Za-z]*")
PLAIN_RE = re.compile(r"[^\s\\'\"$`#;&|()<>]+")
REDIRECT_RE = re.compile(r"<<<|<<-?|<>|[<>]&|>>|>\||[<>]")
FD_DUP_RE = re.compile(r"&(?:\d+|-)")
HEREDOC_DELIMITER_RE = re.compile(r"[ \t]*((?:[^\s;&|<>()'\"\\]|'[^']*'|\"[^\"]*\"|\\.)+)")
# Stands in for a substitution inside a word; the "$" keeps the word from
# passing as a literal tmp path.
SUBSTITUTION = "$()"
# Expansions that can turn a path under /tmp into one outside it: "..", "~",
# variables, braces such as /tmp/{.,}./x, and globs such as /tmp/.*/x.
NON_LITERAL_PATH_RE = re.compile(r"^~|\.\.|[$`{\[]|(?:^|/)\.[^/]*[*?]")

NAME = "[A-Za-z_][A-Za-z0-9_]*"
NAME_RE = re.compile(NAME)
VAR_WRITE_RE = re.compile(rf"({NAME})(?:\[|\+\+|--|[-+*/%]?=)")
# $NAME, ${NAME} or ${NAME:?message}. zsh reads ":" or "[" after a bare $NAME as
# a modifier or a subscript.
VAR_RE = re.compile(rf"\$(?:({NAME})(?![A-Za-z0-9_:\[])|\{{({NAME})(?::\?[\w .-]*)?\}})")
# The parser writes a variable reference as its name between two of these marks.
UNQUOTED_REF, QUOTED_REF = "\0", "\1"
REF_RE = re.compile(rf"([\x00\x01])({NAME})\1")
# "$@" and "${array[@]}" expand to several words even when quoted.
MULTI_WORD_RE = re.compile(r"\$@|\$\{[^}]*@")
# A value the shell cannot split, glob or expand further when it is unquoted.
SAFE_WORD_RE = re.compile(r"[A-Za-z0-9_./@%+,=\x02-]+")
# Starts the stand-in for a path that `mktemp` prints.
MKTEMP_ROOT = "/\2/"
MKTEMP_PATH_RE = re.compile(r"/\x02/[df]\d+-")
MKTEMP_DIR_RE = re.compile(r"/\x02/d\d+-")


class _Scope:
    def __init__(self, parent, separator):
        self.parent = parent
        self.separator = separator
        self.entered = False
        # "" is the directory the command line starts in, None is unknown.
        self.cwd = ""
        self.vars = {}
        self.start_list()

    def start_list(self):
        self.saved = self.cwd, dict(self.vars)
        # Whether everything so far in this && / || list is sure to succeed.
        self.certain = True
        self.cwd_uncertain = self.vars_uncertain = False

    def drop_uncertain(self):
        if self.cwd_uncertain:
            self.cwd = None
        if self.vars_uncertain:
            self.vars = dict(self.saved[1])
        self.cwd_uncertain = self.vars_uncertain = False


class _Command:
    def __init__(self, nested, scope):
        self.argv = []
        self.redirects = []
        self.moves_stdout = False
        self.heredocs = []
        self.nested = nested
        self.scope = scope
        self.literal = True
        self.may_split = False
        self.separator = None
        self.compound = False
        self.piped = False
        self.names_function = False


class _Parser:
    def __init__(self, text):
        self.text = text
        self.pos = 0
        self.commands = []
        self.has_heredoc = False

    def parse(self):
        self._commands(closed_by=None, nested=False)
        return self.commands

    def _commands(self, closed_by, nested, parent=None, parent_separator=None):
        text, n = self.text, len(self.text)
        scope = _Scope(parent, parent_separator)
        command = _Command(nested, scope)
        word, quoted, is_redirect_target = None, False, False
        heredocs = []
        # The operator before the next command, tracked only outside of blocks:
        # `cd a && { b; c; } &` is a single list that runs in the background.
        separator, depth = ";", 0

        def add(piece, quote=False):
            nonlocal word, quoted
            word = (word or "") + piece
            quoted = quoted or quote

        def flush():
            nonlocal command, separator, depth
            if command.argv or command.redirects:
                command.compound = depth > 0
                for keyword in command.argv:
                    if keyword in BLOCK_OPENERS:
                        depth += 1
                    elif keyword in BLOCK_CLOSERS:
                        depth = max(0, depth - 1)
                    elif keyword not in RESERVED_WORDS:
                        break
                command.compound = command.compound or depth > 0
                command.piped = separator in ("|", "|&")
                command.separator, separator = separator, None
                self.commands.append(command)
            command = _Command(nested, scope)

        def end_word():
            nonlocal word, quoted, is_redirect_target, depth
            if word is None:
                return
            if is_redirect_target:
                command.redirects.append(word)
            elif word in ("{", "}") and not quoted:
                if word == "{":
                    depth += 1
                elif not command.argv:
                    depth = max(0, depth - 1)
                # After a command word the shell passes a brace as an argument.
                if command.argv:
                    command.literal = False
                flush()
            else:
                command.argv.append(word)
            word, quoted, is_redirect_target = None, False, False

        def end_command():
            nonlocal is_redirect_target
            end_word()
            is_redirect_target = False
            flush()

        while self.pos < n:
            c = text[self.pos]
            following = text[self.pos + 1:self.pos + 2]
            plain = PLAIN_RE.match(text, self.pos)
            if plain:
                add(plain.group())
                self.pos = plain.end()
            elif c == closed_by:
                self.pos += 1
                break
            elif c == "\n":
                self.pos += 1
                end_command()
                if depth == 0 and separator is None:
                    separator = ";"
                for owner, strip_tabs, delimiter, expands in heredocs:
                    body = self._heredoc_body(delimiter, strip_tabs)
                    owner.heredocs.append(body)
                    if expands:
                        self._substitutions_in(body)
                heredocs = []
            elif c.isspace():
                self.pos += 1
                end_word()
            elif c == "\\":
                if following != "\n":
                    add(following, quote=True)
                self.pos += 2
            elif c == "'":
                end = text.find("'", self.pos + 1)
                if end < 0:
                    raise ValueError("unterminated single quote")
                add(text[self.pos + 1:end], quote=True)
                self.pos = end + 1
            elif c == '"':
                self.pos += 1
                add(self._double_quoted(), quote=True)
            elif c == "$" and following == "'":
                self.pos += 2
                add(self._ansi_c_quoted(), quote=True)
                # Escapes such as \x2e are not decoded, so the word may differ
                # from what the shell sees.
                command.literal = False
            elif c == "$" and following == "(":
                output = self._substitution()
                add(output)
                command.may_split = command.may_split or output == SUBSTITUTION
            elif c == "`":
                output = self._backticks()
                add(output)
                command.may_split = command.may_split or output == SUBSTITUTION
            elif c == "$" and VAR_RE.match(text, self.pos):
                add(self._variable(UNQUOTED_REF))
            elif c == "#" and word is None:
                end = text.find("\n", self.pos)
                self.pos = n if end < 0 else end
            elif c == "&" and following == ">":
                end_word()
                self.pos += 1
            elif c in ";&|":
                end_command()
                start = self.pos
                while self.pos < n and text[self.pos] in ";&|":
                    self.pos += 1
                operator = text[start:self.pos]
                if operator in ("|", "|&") and self.commands:
                    self.commands[-1].piped = True
                if depth == 0:
                    separator = operator
            elif c == "(":
                end_command()
                self.pos += 1
                if self.commands and re.match(r"\s*\)", text[self.pos:]):
                    self.commands[-1].names_function = True
                group_separator, separator = separator, None
                self._commands(")", nested, scope, group_separator)
            elif c == ")":
                end_command()
                self.pos += 1
            elif c in "<>":
                fd = None
                if word is not None and not quoted and word.isdigit():
                    fd, word = word, None
                end_word()
                operator = REDIRECT_RE.match(text, self.pos).group()
                if ">" in operator and fd != "2":
                    command.moves_stdout = True
                self.pos += len(operator)
                if operator in ("<", ">") and text[self.pos:self.pos + 1] == "(":
                    self.pos += 1
                    self._commands(")", nested=True)
                    add(SUBSTITUTION)
                elif operator in ("<<", "<<-"):
                    self.has_heredoc = True
                    heredocs.append((command, operator == "<<-") + self._heredoc_delimiter())
                else:
                    is_redirect_target = True
                    if operator in (">&", "<&"):
                        add("&")
            else:
                add(c)
                command.may_split = command.may_split or c == "$"
                self.pos += 1
        end_command()

    def _variable(self, mark):
        match = VAR_RE.match(self.text, self.pos)
        self.pos = match.end()
        return mark + (match[1] or match[2]) + mark

    def _double_quoted(self, closing='"'):
        text, n = self.text, len(self.text)
        parts = []
        while self.pos < n:
            c = text[self.pos]
            if c == closing:
                self.pos += 1
                return "".join(parts)
            if c == "\\":
                parts.append(text[self.pos + 1:self.pos + 2])
                self.pos += 2
            elif text.startswith("$(", self.pos):
                parts.append(self._substitution())
            elif c == "`":
                parts.append(self._backticks())
            elif c == "$" and VAR_RE.match(text, self.pos):
                parts.append(self._variable(QUOTED_REF))
            else:
                parts.append(c)
                self.pos += 1
        if closing is None:
            return "".join(parts)
        raise ValueError("unterminated double quote")

    def _substitutions_in(self, heredoc_body):
        # The shell expands an unquoted heredoc body like a double-quoted
        # string, except that a double quote does not end it.
        inner = _Parser(heredoc_body)
        inner._double_quoted(closing=None)
        self.commands.extend(inner.commands)

    def _ansi_c_quoted(self):
        text, n = self.text, len(self.text)
        parts = []
        while self.pos < n:
            c = text[self.pos]
            if c == "'":
                self.pos += 1
                return "".join(parts)
            if c == "\\":
                parts.append(text[self.pos + 1:self.pos + 2])
                self.pos += 2
            else:
                parts.append(c)
                self.pos += 1
        raise ValueError("unterminated $'...' quote")

    def _substitution(self):
        self.pos += 2
        first = len(self.commands)
        self._commands(")", nested=True)
        return self._output_of(self.commands[first:])

    def _output_of(self, commands):
        kind = _mktemp_kind(commands[0]) if len(commands) == 1 else None
        return f"{MKTEMP_ROOT}{kind}{self.pos}-" if kind else SUBSTITUTION

    def _backticks(self):
        text, n = self.text, len(self.text)
        self.pos += 1
        end = self.pos
        while end < n and text[end] != "`":
            end += 2 if text[end] == "\\" else 1
        if end >= n:
            raise ValueError("unterminated backtick")
        inner = _Parser(text[self.pos:end].replace("\\`", "`"))
        inner._commands(closed_by=None, nested=True)
        self.commands.extend(inner.commands)
        self.has_heredoc = self.has_heredoc or inner.has_heredoc
        self.pos = end + 1
        return self._output_of(inner.commands)

    def _heredoc_delimiter(self):
        match = HEREDOC_DELIMITER_RE.match(self.text, self.pos)
        if not match:
            raise ValueError("heredoc without a delimiter")
        self.pos = match.end()
        delimiter = re.sub(r"['\"\\]", "", match.group(1))
        return delimiter, delimiter == match.group(1)

    def _heredoc_body(self, delimiter, strip_tabs):
        text, n = self.text, len(self.text)
        start = self.pos
        while self.pos < n:
            line_start = self.pos
            end = text.find("\n", self.pos)
            if end < 0:
                end = n
            line = text[self.pos:end]
            self.pos = min(end + 1, n)
            if (line.lstrip("\t") if strip_tabs else line) == delimiter:
                return text[start:line_start]
        return text[start:]


def _can_create_in(directory):
    return os.path.isdir(directory) and os.access(directory, os.W_OK | os.X_OK)


def _mktemp_kind(command):
    # "d" or "f" if the command makes a new directory or file in the temp directory
    # and prints its path. If mktemp fails, $T is empty and `rm -rf $T/x` removes /x.
    argv = command.argv
    flags = [arg for arg in argv[1:] if arg.startswith("-")]
    templates = [arg for arg in argv[1:] if not arg.startswith("-")]
    if (
        argv[:1] != ["mktemp"] or not command.literal or command.may_split
        or command.moves_stdout or any(target != "/dev/null" for target in command.redirects)
        or not all(re.fullmatch(r"-[dqt]+|--directory|--quiet", flag) for flag in flags)
        or len(templates) > 1
    ):
        return None
    in_temp_dir = any(re.fullmatch(r"-[dq]*t[dq]*", flag) for flag in flags)
    for template in templates:
        if not SAFE_WORD_RE.fullmatch(template) or "XXX" not in _basename(template):
            return None
        parent = posixpath.dirname(template)
        # Without -t, a template that names no directory is created in the current one.
        if parent if in_temp_dir else not (
            parent.startswith("/") and _is_tmp(template) and _can_create_in(parent)
        ):
            return None
    makes_dir = any(flag == "--directory" or re.match("-[a-z]*d", flag) for flag in flags)
    return "d" if makes_dir else "f"


def _command_words(argv):
    i = 0
    while i < len(argv) and (
        argv[i] in RESERVED_WORDS or argv[i] in SHELL_PREFIXES or ASSIGNMENT_RE.match(argv[i])
    ):
        i += 1
    return argv[i:]


def _trap_parts(argv):
    words = _command_words(argv)
    args = words[1:] if words[:1] == ["trap"] else []
    if args[:1] == ["--"]:
        args = args[1:]
    elif args and args[0].startswith("-"):
        args = []
    # A single argument is a signal to reset.
    return (args[0], args[1:]) if len(args) > 1 else (None, [])


def _may_exit_early(command, later_commands):
    # A subshell runs its EXIT trap while the rest of the command line goes on.
    list_end = next((
        later.separator for later in later_commands
        if later.scope is command.scope and later.separator in (";", "&")
    ), None)
    return bool(
        command.scope.parent or command.nested or command.piped or command.compound
        or list_end == "&"
    )


def _writes_hidden_name(name, args):
    # `declare -n R=S` makes R write to S. `read $R` and `export $(cat .env)`
    # write to names that are not visible here.
    if name in ("declare", "typeset", "local") and any(re.match("-[A-Za-z]*n", a) for a in args):
        return True
    if name in ("for", "select", "wait") or (name == "printf" and "-v" not in args):
        return False
    return (name in VAR_WRITERS or name == "export") and any(_has_expansion([a[:1]]) for a in args)


class _Tracker:
    def __init__(self, commands, start_dir=None):
        self.start_dir = start_dir
        self.first_cwd, self.first_vars = "", {}
        self.follow_cwd = self.follow_vars = True
        self.has_resets = False
        self.writes = Counter()
        self.made_dirs = []
        self.trust_disk = True
        self.removing_in_background = False
        temp_dir = os.environ.get("TMPDIR") or "/tmp"
        self.trust_mktemp = bool(SAFE_WORD_RE.fullmatch(temp_dir)) and _can_create_in(temp_dir)
        self._scan(commands)

    def _scan(self, commands, moves_shell=False, removes_early=False):
        for i, command in enumerate(commands):
            words = _command_words(command.argv)
            name = words[0] if words else None
            written = [m[1] for m in map(VAR_WRITE_RE.match, command.argv) if m]
            if name in VAR_WRITERS:
                written += [m[0] for m in map(NAME_RE.match, words[1:]) if m]
            self.writes.update(written)
            # A block may run later, repeatedly or never, so a change made inside
            # one makes the state unknown everywhere, not only after it.
            compound = command.compound or moves_shell
            resets = compound and name in STATE_RESETS
            self.has_resets = self.has_resets or name in STATE_RESETS
            if resets or (compound and name in DIR_CHANGERS) or "CDPATH" in written:
                self.follow_cwd = False
            if removes_early and any(_basename(word) in DIR_REMOVERS for word in command.argv):
                self.trust_disk, self.removing_in_background = False, True
            defines_function = command.names_function or name == "function"
            if defines_function:
                self.follow_cwd = False
            if (
                name == "alias" or name in STATE_RESETS or not MKTEMP_SETTINGS.isdisjoint(written)
                or (defines_function and "mktemp" in command.argv)
            ):
                self.trust_mktemp = False
            if resets or ("IFS" in written and name in (None, "export")):
                self.follow_vars = False
            if _writes_hidden_name(name, words[1:]):
                self.follow_vars = False
            trap_body, signals = _trap_parts(command.argv)
            if trap_body is not None:
                signals = {signal.upper().removeprefix("SIG") for signal in signals}
                self._scan(
                    _Parser(trap_body).parse(),
                    moves_shell or not signals <= EXIT_SIGNALS,
                    removes_early or not signals <= EXIT_SIGNALS | INTERRUPT_SIGNALS
                    or _may_exit_early(command, commands[i + 1:]),
                )

    def for_trap(self, commands, scope):
        # The body runs later, from an unknown directory. Its variables still have
        # the values known now, because each of those is assigned only once.
        inner = _Tracker(commands, self.start_dir)
        inner.writes = self.writes
        inner.follow_cwd = inner.follow_cwd and self.follow_cwd
        inner.follow_vars = inner.follow_vars and self.follow_vars
        inner.trust_mktemp = inner.trust_mktemp and self.trust_mktemp
        inner.trust_disk = False
        inner.first_cwd = None
        inner.first_vars = {} if self.has_resets else scope.vars
        return inner

    def enter(self, command):
        words = _command_words(command.argv)
        exits = words[:1] == ["exit"] and not command.piped
        self._enter_scope(command.scope, command.separator, exits)

    def _enter_scope(self, scope, separator, exits=False):
        if not scope.entered:
            scope.entered = True
            if scope.parent:
                self._enter_scope(scope.parent, scope.separator)
                scope.parent.certain = False
                scope.cwd, scope.vars = scope.parent.cwd, dict(scope.parent.vars)
            else:
                scope.cwd, scope.vars = self.first_cwd, dict(self.first_vars)
            scope.start_list()
        if separator in (None, "&&", "|", "|&"):
            return
        if separator == "||":
            if exits:
                # Getting past `a && cd b || exit` means that a and cd worked.
                scope.cwd_uncertain = scope.vars_uncertain = False
            scope.drop_uncertain()
            scope.certain = False
            return
        if separator == "&":
            self.removing_in_background = not self.trust_disk
            scope.cwd, scope.vars = scope.saved
        else:
            scope.drop_uncertain()
        scope.start_list()

    def cwd(self, command):
        return command.scope.cwd if self.follow_cwd else None

    def expand(self, command):
        known = command.scope.vars if self.follow_vars else {}
        may_split = command.may_split or any(map(MULTI_WORD_RE.search, command.argv))

        def value(ref):
            nonlocal may_split
            if ref[2] in known:
                return known[ref[2]]
            may_split = may_split or ref[1] == UNQUOTED_REF
            return SUBSTITUTION

        argv = [REF_RE.sub(value, word) for word in command.argv]
        redirects = [REF_RE.sub(value, target) for target in command.redirects]
        if not (self.follow_vars and self.trust_mktemp) and any(
            MKTEMP_ROOT in word for word in argv + redirects
        ):
            argv = [word.replace(MKTEMP_ROOT, SUBSTITUTION) for word in argv]
            may_split = True
        return argv, redirects, may_split

    def leave(self, command, argv):
        scope, words = command.scope, _command_words(argv)
        name = words[0] if words else None
        if any(_basename(word) in DIR_REMOVERS for word in argv):
            self.trust_disk, self.made_dirs = False, []
        for word in command.argv:
            self.made_dirs += MKTEMP_DIR_RE.findall(word)
        if command.compound:
            scope.certain = False
        elif name in (None, "export"):
            self._assign(command, words[1:] if words else argv)
        elif name == "cd":
            self._change_dir(command, words[1:])
        elif name == "mkdir":
            self._make_dirs(command, words[1:])
        else:
            if name in DIR_CHANGERS or name in STATE_RESETS:
                scope.cwd = None
            if name in STATE_RESETS:
                scope.vars = {}
                scope.saved = None, {}
            scope.certain = False

    def _may_not_apply(self, command):
        # A pipeline runs in subshells. In `a || cd b && c`, c runs without the cd
        # when a succeeds.
        return command.piped or command.separator == "||"

    def _assign(self, command, assignments):
        scope = command.scope
        scope.certain = scope.certain and not command.piped
        for assignment in assignments:
            name, equals, value = assignment.partition("=")
            if not (equals and command.literal and SAFE_WORD_RE.fullmatch(value)):
                # A failing substitution makes the assignment fail.
                scope.certain = False
            elif name in SHELL_SET_VARS or self.writes[name] != 1:
                continue
            elif not self._may_not_apply(command):
                scope.vars[name] = value
                scope.vars_uncertain = scope.vars_uncertain or not scope.certain

    def _resolve(self, scope, path):
        if not SAFE_WORD_RE.fullmatch(path) or (scope.cwd is None and path[0] != "/"):
            return None
        joined = posixpath.join(scope.cwd or "", path)
        resolved = posixpath.normpath(joined)
        # What lies above the directory that mktemp made depends on TMPDIR.
        left_mktemp_dir = MKTEMP_ROOT in joined and not MKTEMP_PATH_RE.match(resolved)
        return None if left_mktemp_dir else resolved

    def _change_dir(self, command, args):
        scope = command.scope
        if args[:1] == ["--"]:
            args = args[1:]
        is_plain = len(args) == 1 and not args[0].startswith("-") and command.literal
        if not is_plain or self._may_not_apply(command):
            scope.cwd = None
        else:
            scope.cwd = self._resolve(scope, args[0])
        scope.certain = scope.certain and scope.cwd is not None and self._exists(scope.cwd)
        scope.cwd_uncertain = scope.cwd_uncertain or not scope.certain

    def _exists(self, path):
        if self.removing_in_background:
            return False
        full_path = posixpath.normpath(posixpath.join(self.start_dir or "", path))
        on_disk = self.trust_disk and full_path.startswith("/") and os.path.isdir(full_path)
        return on_disk or any(
            made == path or made.startswith(path + "/") for made in self.made_dirs
        )

    def _make_dirs(self, command, args):
        scope = command.scope
        makes_parents = any(re.match(r"-[a-z]*p|--parents$", arg) for arg in args)
        scope.certain = scope.certain and makes_parents and not command.piped
        if scope.certain:
            made = [self._resolve(scope, arg) for arg in args if not arg.startswith("-")]
            self.made_dirs += filter(None, made)


def _basename(word):
    return word.rsplit("/", 1)[-1]


def _is_tmp(path, cwd=None, start_dir=None):
    if NON_LITERAL_PATH_RE.search(path):
        return False
    if posixpath.normpath(path).split("/")[0] == "tmp":
        return True
    if cwd is None and path[:1] != "/":
        return False
    path = posixpath.normpath(posixpath.join(cwd or "", path))
    if path == "/tmp" or path.startswith("/tmp/") or MKTEMP_PATH_RE.match(path):
        return True
    if start_dir and path.startswith(start_dir + "/"):
        path = path[len(start_dir) + 1:]
    return path[:1] != "/" and path[:3] != "../" and "tmp" in path.split("/")


def _never_tmp(path):
    return False


def _is_harmless_redirect(target, in_tmp):
    return target == "/dev/null" or bool(FD_DUP_RE.fullmatch(target)) or in_tmp(target)


def _has_expansion(words):
    marks = ("$", "`", UNQUOTED_REF, QUOTED_REF, MKTEMP_ROOT)
    return any(mark in word for word in words for mark in marks)


def _delete_targets(name, args):
    arg_taking = DELETE_ARG_TAKING.get(name, ())
    targets, i = [], 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            targets.extend(args[i + 1:])
            break
        if arg.startswith("-") and len(arg) > 1:
            if arg in arg_taking:
                i += 1
        else:
            targets.append(arg)
        i += 1
    return targets


def _sed_edits(args):
    # The file list is empty when it is not clear which files sed writes to.
    operands, in_place, has_script, clear = [], False, False, True
    i = 0
    while i < len(args):
        arg = args[i]
        i += 1
        if arg == "--":
            operands += args[i:]
            break
        if arg.startswith("--"):
            name, equals, value = arg.partition("=")
            if name == "--in-place":
                in_place = True
                clear = clear and "/" not in value
            elif name in ("--expression", "--file"):
                has_script = True
                i += not equals
            else:
                clear = False
        elif arg.startswith("-") and len(arg) > 1:
            for end, flag in enumerate(arg[1:], 2):
                if flag == "i":
                    in_place = True
                    # A backup suffix with a slash writes to another directory.
                    clear = clear and "/" not in arg[end:]
                    break
                if flag in "efl":
                    has_script = has_script or flag != "l"
                    i += end == len(arg)
                    break
        else:
            operands.append(arg)
    if operands[:1] == [""]:
        del operands[0]  # BSD sed takes an empty backup suffix as in `sed -i ''`
    files = operands if has_script else operands[1:]
    return in_place, files if clear else []


def _git_subcommand(args):
    i = 0
    while i < len(args):
        if not args[i].startswith("-"):
            return args[i]
        i += 2 if args[i] in GIT_ARG_TAKING else 1
    return None


def _shell_script_arg(args):
    for i, arg in enumerate(args[:-1]):
        if SHELL_COMMAND_FLAG_RE.fullmatch(arg):
            return args[i + 1]
    return None


def _inspect_find(args, found, in_tmp):
    starts = list(takewhile(lambda arg: arg[:1] not in ("-", "(", "!"), args))
    if not starts or "-follow" in args or not all(map(in_tmp, starts)):
        in_tmp = _never_tmp
    if "-delete" in args and in_tmp is _never_tmp:
        found.add(DELETE)
    for i, arg in enumerate(args):
        if arg in FIND_EXEC:
            argv = []
            for word in args[i + 1:]:
                if word == ";" or (word == "+" and argv[-1:] == ["{}"]):
                    break
                argv.append(word)
            if in_tmp is not _never_tmp:
                argv = [word.replace("{}", starts[0]) for word in argv]
            _inspect(argv, found, in_tmp)


def _inspect_wrapped(name, args, found, in_tmp):
    if name == "command" and args[:1] in (["-v"], ["-V"]):
        return
    # An unrecognized command counts as a wrapper only when it runs a shell,
    # so that `echo rm` stays quiet.
    known = name in PREFIX_WRAPPERS or name in INDIRECT_WRAPPERS
    triggers = DISPATCHED if known else SHELLS
    if name not in PREFIX_WRAPPERS:
        in_tmp = _never_tmp
    for i, arg in enumerate(args):
        if _basename(arg) in triggers:
            if any(option.startswith("-") for option in args[:i]):
                # An option such as `env -C dir` can change the directory.
                follows_cwd = in_tmp
                in_tmp = lambda path: _is_tmp(path) and follows_cwd(path)
            _inspect(args[i:], found, in_tmp)
            break
        if name in SCRIPT_ARG_WRAPPERS and re.search(r"\s", arg):
            _inspect_script(arg, found)


def _inspect(argv, found, in_tmp):
    i = 0
    while i < len(argv) and (argv[i] in RESERVED_WORDS or ASSIGNMENT_RE.match(argv[i])):
        i += 1
    if i == len(argv):
        return
    name, args = _basename(argv[i]), argv[i + 1:]
    if name == "git":
        subcommand = _git_subcommand(args)
        if subcommand in GIT_ASK_SUBCMDS:
            found.add(GIT)
        elif subcommand in GIT_DELETE_SUBCMDS:
            found.add(DELETE)
    elif name == "sed":
        in_place, files = _sed_edits(args)
        if in_place and not (files and all(map(in_tmp, files))):
            found.add(SED)
    elif name == "gio":
        if args[:1] == ["trash"]:
            found.add(DELETE)
    elif name == "find":
        _inspect_find(args, found, in_tmp)
    elif name in SIMPLE_DELETE_CMDS:
        targets = _delete_targets(name, args)
        if not (targets and all(map(in_tmp, targets))):
            found.add(DELETE)
    elif name in SHELLS or name == "eval":
        script = " ".join(args) if name == "eval" else _shell_script_arg(args)
        if script is not None:
            _inspect_script(script, found)
    else:
        _inspect_wrapped(name, args, found, in_tmp)


def _inspect_script(script, found):
    commands = _Parser(script).parse()
    _inspect_commands(commands, found, _Tracker(commands), may_exempt=False)


def _inspect_commands(commands, found, tracker, may_exempt=True):
    heredocs_are_scripts = any(
        _basename(word) in STDIN_SCRIPT_CMDS for command in commands for word in command.argv
    )
    for command in commands:
        tracker.enter(command)
        argv, redirects, may_split = tracker.expand(command)
        in_tmp = partial(_is_tmp, cwd=tracker.cwd(command), start_dir=tracker.start_dir)
        # A word that may split can add targets that are not visible here.
        if (
            not may_exempt or command.nested or not command.literal or may_split
            or not all(_is_harmless_redirect(target, in_tmp) for target in redirects)
        ):
            in_tmp = _never_tmp
        if heredocs_are_scripts:
            for body in command.heredocs:
                _inspect_script(body, found)
        _inspect(argv, found, in_tmp)
        trap_body, _ = _trap_parts(argv)
        if trap_body is not None:
            body = _Parser(trap_body).parse()
            _inspect_commands(
                body, found, tracker.for_trap(body, command.scope),
                may_exempt=in_tmp is not _never_tmp,
            )
        tracker.leave(command, argv)


def _is_approved(command):
    argv = command.argv
    if not argv or command.nested or not command.literal or _has_expansion(argv):
        return False
    if not all(t == "/dev/null" or FD_DUP_RE.fullmatch(t) for t in command.redirects):
        return False
    # git diff, log and show write to a file when given --output.
    if any(word.startswith("--output") for word in argv):
        return False
    # Not the basename: ./ls or a PATH=... prefix can run a different program.
    words = [re.sub(r"^(?:/usr)?/bin/", "", argv[0])] + argv[1:]
    return any(words[:len(prefix)] == prefix for prefix in map(str.split, APPROVE_CMDS))


def decide(command, start_dir=None):
    found = set()
    approved = False
    try:
        if re.search(r"[\x00-\x02]", command):
            raise ValueError("control character that the parser uses as a mark")
        parser = _Parser(command)
        commands = parser.parse()
        _inspect_commands(commands, found, _Tracker(commands, start_dir))
        # Misjudging where a heredoc body ends would hide the commands after it.
        approved = (
            bool(commands) and not parser.has_heredoc and all(map(_is_approved, commands))
        )
    except Exception:
        # Fail towards asking: a parser bug must not let a command through.
        found.update(key for key, regex in LOOSE_RES.items() if regex.search(command))

    reasons = [reason for key, reason in ASK_REASONS if key in found]
    if reasons:
        return "ask", "Confirm before running: this command " + " and ".join(reasons) + "."
    if approved:
        return "allow", "Every command is on the auto-approve list."
    return None


def main():
    try:
        payload = json.load(sys.stdin)
        command, start_dir = payload.get("tool_input", {}).get("command", ""), payload.get("cwd")
    except (json.JSONDecodeError, AttributeError, ValueError):
        command = start_dir = ""
    if not isinstance(command, str) or not command:
        sys.exit(0)

    result = decide(command, start_dir)
    if result is None:
        sys.exit(0)  # nothing of interest -> defer to the classifier

    decision, reason = result
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": decision,
            "permissionDecisionReason": reason,
        }
    }))
    sys.exit(0)


if __name__ == "__main__":
    main()
