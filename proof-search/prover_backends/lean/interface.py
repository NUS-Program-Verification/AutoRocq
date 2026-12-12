from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
import re
import subprocess
import tempfile
from textwrap import indent

from prover_backends.types import CompletionStatus, Goal, GoalState
from .pantograph import Server
from .pantograph.utils import _get_proc_cwd, get_event_loop


# The first #find in a session indexes every imported lemma: minutes with all of
# Mathlib. A timeout would discard the index, so every retry would time out too.
FIND_TIMEOUT = 900
FIND_COMMAND = "Mathlib.Tactic.Find.findType"


class LeanSessionDesync(RuntimeError):
    pass


@dataclass(eq=False)
class _Checkpoint:
    state_id: int
    state: GoalState
    ready: bool
    command: str | None = None
    finalized: bool = False


class LeanInterface:
    """A single parsed Lean proof hole, with immutable native states for rollback.

    Source offsets are UTF-8 byte positions supplied by Lean. The original file
    is never edited; finalization checks the exported script against that file.
    """

    def __init__(self, file_path, project_path=None, timeout=60):
        source = Path(file_path).resolve()
        self.source_path = str(source)
        self._source = source.read_bytes()
        self._scratch = tempfile.TemporaryDirectory(prefix="autorocq-lean-")
        self.file_path = str(Path(self._scratch.name) / source.name)
        Path(self.file_path).write_bytes(self._source)
        self.project_path = str(Path(project_path).resolve() if project_path else next(
            (p for p in source.parents
             if (p / "lakefile.lean").exists() or (p / "lakefile.toml").exists()),
            _get_proc_cwd()))
        self.timeout = timeout
        self._server = None
        self._process = None
        self._nodes = []
        self._last_error = ""
        self._closed = False
        self._header_end = None
        self._header_ready = False

    @staticmethod
    def _errors(messages):
        return "\n".join(m.get("data", str(m)) for m in messages
                         if m.get("severity") == "error")

    def _run(self, command, payload):
        result = self._server.run(command, payload)
        if "error" in result:
            raise RuntimeError(result.get("desc", str(result)))
        return result

    def _parse(self, source, timeout=0, **kwargs):
        server = self._server
        server.timeout = max(self.timeout, timeout)
        try:
            result = self._run("frontend.process", {
                "file": self._without_header(source),
                "readHeader": False, "reuseHeader": self._header_ready, "inheritEnv": False,
                "newConstants": False, **kwargs,
            })
        finally:
            server.timeout = self.timeout
        messages = [m for u in result["units"] for m in u["messages"]]
        error = self._errors(messages)
        if error:
            raise ValueError(error)
        return result["units"]

    def _without_header(self, source):
        content = source.encode()
        # Preserve byte offsets and line numbers when reusing already imported modules.
        blank = bytes(10 if b == 10 else 32 for b in content[:self._header_end])
        return (blank + content[self._header_end:]).decode()

    def load(self):
        if self.is_loaded():
            return True
        if self._closed:
            self._last_error = "This Lean session is closed"
            return False
        try:
            self._header_ready = False
            self._start([])
            header = self._run("frontend.header", {"file": self._source.decode()})
            error = self._errors(header["messages"])
            if error:
                raise ValueError(error)
            self._header_end = header["headerEnd"]
            self._stop()
            # Mathlib initializers must run through Pantograph's startup import path.
            self._start(header["imports"])
            units = self._parse(self._source.decode(), collectSorrys=True)
            self._header_ready = True
            targets = [u for u in units if u.get("goalStateId") is not None]
            if len(targets) != 1 or len(targets[0]["goals"]) != 1:
                raise ValueError("Expected exactly one explicit sorry proof hole in the file")
            unit = targets[0]
            self._hole_start, self._hole_end = unit["goalSrcBoundaries"][0]
            self._tactic_hole = unit["sorryIsTactic"][0]
            self._declaration_start = max(unit["boundary"][0], self._header_end)
            self._declaration_end = unit["boundary"][1]
            initial = self._snapshot(unit["goalStateId"])
            if self._nodes:
                if initial.state != self._nodes[0].state:
                    raise LeanSessionDesync("Lean initial state changed during restart")
                self._nodes[0].state_id = initial.state_id
                previous = self._nodes[0]
                for node in self._nodes[1:]:
                    if node.command is None:
                        node.state_id = previous.state_id
                    else:
                        replayed = self._execute_from(previous, node.command)
                        if (replayed.state, replayed.ready) != (node.state, node.ready):
                            raise LeanSessionDesync("Lean tactic replay changed the saved state")
                        node.state_id = replayed.state_id
                    previous = node
            else:
                self._nodes = [initial]
            self._last_error = ""
            self._write()
            return True
        except Exception as error:
            self._last_error = str(error)
            self._stop()
            return False

    def is_loaded(self):
        return (self._server is not None and self._server.proc is not None
                and self._server.proc.returncode is None)

    def _start(self, imports):
        self._server = Server(imports=imports, project_path=self.project_path,
                              lean_path=self._lean_path(), _sync_init=False,
                              timeout=self.timeout, buffer_limit=16_000_000,
                              options={"automaticMode": True, "printDependentMVars": True})
        self._server.restart()
        self._process = self._server.proc

    def _lean_path(self):
        result = subprocess.run(["lake", "env", "printenv", "LEAN_PATH"], cwd=self.project_path,
                                capture_output=True, text=True)
        if result.returncode != 0:
            raise RuntimeError(f"`lake env` failed in {self.project_path}: "
                               f"{(result.stderr or result.stdout).strip()}")
        return result.stdout.strip()

    def _stop(self):
        process = self._process or (self._server.proc if self._server else None)
        if process is not None:
            if process.returncode is None:
                try:
                    process.terminate()
                except ProcessLookupError:
                    pass
            get_event_loop().run_until_complete(process.wait())
        if self._server is not None:
            self._server.proc = None
        self._server = self._process = None

    def close(self):
        self._stop()
        self._scratch.cleanup()
        self._closed = True

    def _current(self):
        if not self.is_loaded() or not self._nodes:
            raise LeanSessionDesync("Lean proof state is unavailable")
        return self._nodes[-1]

    def has_active_proof(self):
        return bool(self.is_loaded() and self._nodes and not self._nodes[-1].finalized)

    def get_step_count(self):
        return sum(node.command is not None for node in self._nodes)

    def checkpoint(self):
        return self._current()

    def matches_checkpoint(self, checkpoint):
        return bool(self.is_loaded() and self._nodes and self._nodes[-1] is checkpoint)

    def restore(self, checkpoint):
        self._current()
        if checkpoint not in self._nodes:
            raise LeanSessionDesync("Foreign or abandoned Lean checkpoint")
        retained = self._nodes[:self._nodes.index(checkpoint) + 1]
        discarded = {n.state_id for n in self._nodes} - {n.state_id for n in retained}
        if discarded:
            self._run("goal.delete", {"stateIds": sorted(discarded)})
        self._nodes = retained
        self._write()

    def extract_and_reset_tactics(self):
        commands = [node.command for node in self._nodes if node.command is not None]
        self.restore(self._nodes[0])
        return commands

    @staticmethod
    def _goal(raw):
        hypotheses = []
        for var in raw["vars"]:
            declaration = f'{var.get("userName", var["name"])} : {var["type"]["pp"]}'
            if "value" in var:
                declaration += f' := {var["value"]["pp"]}'
            hypotheses.append(declaration)
        return Goal(raw["name"], raw["target"]["pp"], "\n".join(hypotheses), raw.get("userName") or None)

    def _snapshot(self, state_id, previous=None, command=None):
        old = previous.state.goals + previous.state.shelved if previous else []
        result = self._run("goal.print", {"stateId": state_id, "goals": True,
                           "rootExpr": True, "extraMVars": [g.goal_id for g in old]})
        goals = [self._goal(g) for g in result["goals"]]
        active_ids = {g.goal_id for g in goals}
        given_up = list(previous.state.given_up) if previous else []
        given_up_ids = {g.goal_id for g in given_up}
        known_ids = {g.goal_id for g in old} | given_up_ids
        # Goals that an open goal mentions, such as a witness, are solved by unification.
        dependencies = {dep for g in result["goals"]
                        for expr in [g["target"], *(v["type"] for v in g["vars"])]
                        for dep in expr.get("dependentMVars", [])}
        shelved = []
        reported = active_ids | given_up_ids
        for raw in result["unassignedGoals"]:
            if raw["name"] in reported:
                continue
            goal = self._goal(raw)
            # A goal this step created and dropped, with nothing depending on it, is lost.
            lost = previous is not None and goal.goal_id not in known_ids | dependencies
            (given_up if lost else shelved).append(goal)
        for goal, has_sorry in zip(old, result["extraMVarHasSorry"]):
            if has_sorry and goal.goal_id not in active_ids:
                given_up.append(goal)
        ready = (not goals and not shelved and not given_up and "root" in result
                 and not any(result[k] for k in ("rootHasMVar", "rootHasSorry", "rootHasUnsafe")))
        return _Checkpoint(state_id, GoalState(goals, shelved, given_up), ready, command)

    def get_goal_state(self):
        return deepcopy(self._current().state)

    def get_goal_str(self):
        return "\n\n".join(f"{g.hypotheses}\n⊢ {g.conclusion}".strip()
                           for g in self.get_goal_state().goals)

    def get_hypothesis(self):
        goals = self.get_goal_state().goals
        return goals[0].hypotheses if goals else ""

    def _execute_from(self, previous, command):
        result = self._run("goal.tactic", {"stateId": previous.state_id, "tactic": command})
        if "nextStateId" not in result or self._errors(result.get("messages", [])):
            raise ValueError(result.get("parseError") or self._errors(result.get("messages", []))
                             or "Lean rejected the tactic")
        return self._snapshot(result["nextStateId"], previous, command)

    def _failed(self, error):
        if isinstance(error, (BrokenPipeError, ConnectionResetError)):
            self._stop()
        if not self.is_loaded():
            self._stop()
            if not self.load():
                raise LeanSessionDesync(f"Cannot recover Lean session: {self._last_error}") from error
        self._last_error = str(error)
        return False

    def execute(self, command):
        previous = self._current()
        if previous.finalized:
            self._last_error = "The proof is already finalized"
            return False
        try:
            node = self._execute_from(previous, command)
        except Exception as error:
            return self._failed(error)
        self._nodes.append(node)
        self._last_error = ""
        self._write()
        return True

    def execute_query(self, query):
        self._current()
        query = query.strip()
        is_find = re.match(r"#find\s", query)
        try:
            if query.startswith("search "):
                fragment = query[len("search "):].strip()
                matches = [name for name in self._user_names() if fragment in name]
                result = "\n".join(sorted(matches, key=lambda name: self._match_rank(name, fragment))
                                   ) or "No results found."
            else:
                if not is_find and not re.match(r"#(?:check|print)\s", query):
                    raise ValueError("Supported queries: #check, #print, #print axioms, #find <pattern>, "
                                     "search <name fragment>")
                prefix = self._source[:self._declaration_start].decode()
                start_line = prefix.count("\n") + 2
                content = prefix + "\n" + query + "\n" + self._source[self._declaration_start:].decode()
                units = self._parse(content, timeout=FIND_TIMEOUT if is_find else 0)
                result = "\n".join(m["data"] for u in units for m in u["messages"]
                                   if start_line <= m["pos"]["line"] <= start_line + query.count("\n"))
                if is_find:
                    # The blank line keeps Mathlib's cut-off notice out of the last lemma's statement.
                    result = result.replace("\nmaximum number of search results reached",
                                            "\n\nmaximum number of search results reached")
                    result = result or "No results found."
            self._last_error = ""
            return result
        except Exception as error:
            if is_find and self.is_loaded() and FIND_COMMAND not in self._user_names():
                error = ValueError("#find needs Mathlib, which this file does not import; "
                                   "use search <name fragment>")
            self._failed(error)
            return None

    @staticmethod
    def _match_rank(name, fragment):
        """Order hits: exact name, whole name component, component prefix, any substring."""
        dotted = "." + name + "."
        if dotted.endswith("." + fragment + "."):
            quality = 0
        elif "." + fragment + "." in dotted:
            quality = 1
        elif "." + fragment in dotted:
            quality = 2
        else:
            quality = 3
        return quality, len(name), name

    def _user_names(self):
        # Each catalog entry is a one-letter constant kind followed by the name.
        # Lean treats a name with any component starting with "_" as internal.
        for entry in self._server.env_catalog():
            name = entry[1:]
            if not any(part.startswith("_") for part in name.split(".")):
                yield name

    def get_last_error(self):
        return self._last_error

    def completion_status(self):
        current = self._current()
        return CompletionStatus(current.ready, current.finalized)

    def finalize(self):
        current = self._current()
        if current.finalized:
            return True
        if not current.ready:
            self._last_error = "Unresolved, admitted, or unsafe proof obligations remain"
            return False
        try:
            result = self._run("frontend.track", {
                "src": self._without_header(self._source.decode()),
                "dst": self._without_header(self.get_proof_file_content()),
                "reuseHeader": True,
            })
            error = result.get("failure") or self._errors(
                result.get("srcMessages", []) + result.get("dstMessages", []))
            if error:
                raise ValueError(error)
        except Exception as error:
            return self._failed(error)
        self._nodes.append(_Checkpoint(current.state_id, current.state, True, finalized=True))
        self._last_error = ""
        self._write()
        return True

    def get_proof_file_content(self):
        current = self._current()
        commands = [n.command for n in self._nodes if n.command is not None]
        if not commands:
            return self._source.decode()
        if not current.ready:
            commands.append("all_goals sorry")
        prefix = self._source[:self._hole_start].decode()
        line = prefix.rsplit("\n", 1)[-1]
        column = len(line) if self._tactic_hole else len(line) - len(line.lstrip())
        padding = " " * column
        body = indent("\n".join(commands), padding + "  ")
        replacement = ("exact " if self._tactic_hole else "") + f"(by\n{body}\n{padding})"
        return prefix + replacement + self._source[self._hole_end:].decode()

    def _write(self):
        Path(self.file_path).write_text(self.get_proof_file_content())

    def extract_proof_context(self, content):
        self._current()
        suffix = self._source[self._declaration_end:].decode()
        return content[:-len(suffix)] if suffix and content.endswith(suffix) else content
