#!/usr/bin/env python3
"""PreToolUse hook: prompt before Bash commands that delete files, edit them in
place (sed -i), or run git commit / git push. Plain rm-family deletions with
literal targets under /tmp or tmp/ are exempt. Auto-approve a command line only
when every command on it is in APPROVE_CMDS. Stay silent on everything else so
the auto-mode classifier still decides.

Only the word in command position counts, so `echo rm` is ignored. Commands
nested in subshells, substitutions, `bash -c`, `eval`, `find -exec` and wrappers
such as sudo, xargs or ssh are checked too. A command that cannot be parsed is
matched with loose regexes instead and is never auto-approved."""
import json
import posixpath
import re
import sys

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
SED_ARG_TAKING = {"-e", "-f", "-l"}
GIT_ARG_TAKING = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path"}
GIT_ASK_SUBCMDS = {"commit", "push"}
GIT_DELETE_SUBCMDS = {"rm", "clean"}
FIND_EXEC = {"-exec", "-execdir", "-ok", "-okdir"}
SHELLS = {"bash", "sh", "zsh", "dash", "ksh", "fish"}
RESERVED_WORDS = {"if", "then", "elif", "else", "do", "while", "until", "!"}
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

GIT, SED, DELETE, TMP_DELETE = "git", "sed", "delete", "tmp_delete"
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
# Expansions that can turn a path under /tmp into one outside it: "..",
# variables, braces such as /tmp/{.,}./x, and globs such as /tmp/.*/x.
NON_LITERAL_PATH_RE = re.compile(r"\.\.|[$`{\[]|(?:^|/)\.[^/]*[*?]")


class _Command:
    def __init__(self, nested):
        self.argv = []
        self.redirects = []
        self.heredocs = []
        self.nested = nested
        self.literal = True


class _Parser:
    def __init__(self, text):
        self.text = text
        self.pos = 0
        self.commands = []
        self.has_heredoc = False

    def parse(self):
        self._commands(closed_by=None, nested=False)
        return self.commands

    def _commands(self, closed_by, nested):
        text, n = self.text, len(self.text)
        command = _Command(nested)
        word, quoted, is_redirect_target = None, False, False
        heredocs = []

        def add(piece, quote=False):
            nonlocal word, quoted
            word = (word or "") + piece
            quoted = quoted or quote

        def flush():
            nonlocal command
            if command.argv or command.redirects:
                self.commands.append(command)
            command = _Command(nested)

        def end_word():
            nonlocal word, quoted, is_redirect_target
            if word is None:
                return
            if is_redirect_target:
                command.redirects.append(word)
            elif word in ("{", "}") and not quoted:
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
                self.pos += 2
                self._commands(")", nested=True)
                add(SUBSTITUTION)
            elif c == "`":
                self.pos += 1
                self._backticks()
                add(SUBSTITUTION)
            elif c == "#" and word is None:
                end = text.find("\n", self.pos)
                self.pos = n if end < 0 else end
            elif c == "&" and following == ">":
                end_word()
                self.pos += 1
            elif c in ";&|":
                end_command()
                while self.pos < n and text[self.pos] in ";&|":
                    self.pos += 1
            elif c == "(":
                end_command()
                self.pos += 1
                self._commands(")", nested)
            elif c == ")":
                end_command()
                self.pos += 1
            elif c in "<>":
                if word is not None and not quoted and word.isdigit():
                    word = None
                end_word()
                operator = REDIRECT_RE.match(text, self.pos).group()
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
                self.pos += 1
        end_command()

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
                self.pos += 2
                self._commands(")", nested=True)
                parts.append(SUBSTITUTION)
            elif c == "`":
                self.pos += 1
                self._backticks()
                parts.append(SUBSTITUTION)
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

    def _backticks(self):
        text, n = self.text, len(self.text)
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


def _basename(word):
    return word.rsplit("/", 1)[-1]


def _is_tmp(path):
    if NON_LITERAL_PATH_RE.search(path):
        return False
    p = posixpath.normpath(path)
    return p in ("/tmp", "tmp") or p.startswith(("/tmp/", "tmp/"))


def _is_harmless_redirect(target):
    return target == "/dev/null" or bool(FD_DUP_RE.fullmatch(target)) or _is_tmp(target)


def _has_expansion(words):
    return any("$" in word or "`" in word for word in words)


def _never_exempt(found):
    return {DELETE if key == TMP_DELETE else key for key in found}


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


def _sed_inplace(args):
    i = 0
    while i < len(args):
        opt = args[i]
        if opt == "--":
            break
        if opt.startswith("--"):
            if opt == "--in-place" or opt.startswith("--in-place="):
                return True
        elif opt.startswith("-") and len(opt) > 1:
            cluster = opt[1:]
            pre_i = cluster.split("i", 1)[0]
            if "i" in cluster and "e" not in pre_i and "f" not in pre_i:
                return True
            if opt in SED_ARG_TAKING:
                i += 1
        i += 1
    return False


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


def _inspect_find(args, found):
    if "-delete" in args:
        found.add(DELETE)
    for i, arg in enumerate(args):
        if arg in FIND_EXEC:
            nested = set()
            _inspect(args[i + 1:], nested)
            found |= _never_exempt(nested)


def _inspect_wrapped(name, args, found):
    if name == "command" and args[:1] in (["-v"], ["-V"]):
        return
    # An unrecognized command counts as a wrapper only when it runs a shell,
    # so that `echo rm` stays quiet.
    known = name in PREFIX_WRAPPERS or name in INDIRECT_WRAPPERS
    triggers = DISPATCHED if known else SHELLS
    nested = set()
    for i, arg in enumerate(args):
        if _basename(arg) in triggers:
            _inspect(args[i:], nested)
            break
        if name in SCRIPT_ARG_WRAPPERS and re.search(r"\s", arg):
            _inspect_script(arg, nested)
    found |= nested if name in PREFIX_WRAPPERS else _never_exempt(nested)


def _inspect(argv, found):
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
        if _sed_inplace(args):
            found.add(SED)
    elif name == "gio":
        if args[:1] == ["trash"]:
            found.add(DELETE)
    elif name == "find":
        _inspect_find(args, found)
    elif name in SIMPLE_DELETE_CMDS:
        targets = _delete_targets(name, args)
        # An unquoted variable can expand to extra targets, even inside an option.
        in_tmp = targets and all(map(_is_tmp, targets)) and not _has_expansion(args)
        found.add(TMP_DELETE if in_tmp else DELETE)
    elif name in SHELLS or name == "eval":
        script = " ".join(args) if name == "eval" else _shell_script_arg(args)
        if script is not None:
            nested = set()
            _inspect_script(script, nested)
            found |= _never_exempt(nested)
    else:
        _inspect_wrapped(name, args, found)


def _inspect_script(script, found):
    _inspect_commands(_Parser(script).parse(), found)


def _inspect_commands(commands, found):
    heredocs_are_scripts = any(
        _basename(word) in STDIN_SCRIPT_CMDS for command in commands for word in command.argv
    )
    for command in commands:
        nested = set()
        if heredocs_are_scripts:
            for body in command.heredocs:
                _inspect_script(body, nested)
            nested = _never_exempt(nested)
        _inspect(command.argv, nested)
        if not _is_plain(command):
            nested = _never_exempt(nested)
        found |= nested


def _is_plain(command):
    return (
        not command.nested
        and command.literal
        and all(map(_is_harmless_redirect, command.redirects))
    )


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


def decide(command):
    found = set()
    approved = False
    try:
        parser = _Parser(command)
        commands = parser.parse()
        _inspect_commands(commands, found)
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
        command = json.load(sys.stdin).get("tool_input", {}).get("command", "")
    except (json.JSONDecodeError, AttributeError, ValueError):
        command = ""
    if not isinstance(command, str) or not command:
        sys.exit(0)

    result = decide(command)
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
