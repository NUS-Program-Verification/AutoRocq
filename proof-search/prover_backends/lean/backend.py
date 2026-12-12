import re

from prover_backends.results import ResultReducer
from prover_backends.types import SearchResult, TacticEffect, goal_index
from .prompts import SYSTEM_PROMPT, TACTIC_INSTRUCTION, GUIDELINES, TACTIC_TOOL, QUERY_TOOL, error_hint


class LeanBackend:
    system_prompt = SYSTEM_PROMPT
    tactic_instruction = TACTIC_INSTRUCTION
    prompt_guidelines = GUIDELINES
    tactic_tool = TACTIC_TOOL
    query_tool = QUERY_TOOL
    default_tactic = "rfl"
    automation_tactic = "first | omega | simp_all | assumption"
    interactive_prompt = "autolean> "
    history_filename = ".autolean_history"
    query_help = ("#check <term>, #print <declaration>, #print axioms <declaration>, "
                  "#find <pattern>, search <name fragment>")
    proof_start_label = "by"

    def __init__(self, interface):
        self._interface = interface
        self._last_error = ""
        self._last_effect = None
        self._reducer = ResultReducer()

    @property
    def source_path(self):
        return self._interface.source_path

    @property
    def file_path(self):
        return self._interface.file_path

    def load(self):
        return self._interface.load()

    def close(self):
        self._interface.close()

    def has_active_proof(self):
        return self._interface.has_active_proof()

    def get_step_count(self):
        return self._interface.get_step_count()

    def checkpoint(self):
        return self._interface.checkpoint()

    def matches_checkpoint(self, checkpoint):
        return self._interface.matches_checkpoint(checkpoint)

    def restore(self, checkpoint):
        return self._interface.restore(checkpoint)

    def extract_and_reset_tactics(self):
        return self._interface.extract_and_reset_tactics()

    def get_goals(self):
        return self._interface.get_goal_state().goals

    def get_goal_str(self):
        return self._interface.get_goal_str()

    def get_hypothesis(self):
        return self._interface.get_hypothesis()

    def display_state(self):
        return self.get_goal_str()

    @staticmethod
    def normalize_tactic(tactic):
        return tactic.strip()

    @staticmethod
    def classify_command(command):
        command = command.strip()
        if command.startswith(("#check ", "#print ", "#find ", "search ")):
            return "query"
        if command == "abort":
            return "abort"
        if command in ("sorry", "admit"):
            return "admission"
        return "tactic"

    def tactic_effect(self, tactic):
        if self._last_effect is not None:
            checkpoint, command, effect = self._last_effect
            if command == tactic and self.matches_checkpoint(checkpoint):
                return effect
        return self._infer_effect(tactic)

    def _infer_effect(self, tactic):
        if re.fullmatch(r"\s*(?:(?:rotate_left|rotate_right)(?:\s+\d+)?|swap|pick_goal\s+-?\d+)\s*", tactic):
            return TacticEffect("focus")
        if re.match(r"\s*(?:all_goals|any_goals)\b", tactic):
            return TacticEffect("all")
        on_goal = re.match(r"\s*on_goal\s+(-?\d+)\s*=>", tactic)
        if on_goal:
            n = int(on_goal[1])
            return TacticEffect("single", n - 1 if n > 0 else len(self.get_goals()) + n)
        case = re.match(r"\s*case\s+(\S+)(?:\s+[^\s=]+)*\s*=>", tactic)
        return TacticEffect("single", goal_index(self.get_goals(), case[1]) if case else 0)

    def apply_tactic(self, tactic):
        self._last_error = ""
        if self.classify_command(tactic) in ("abort", "admission"):
            self._last_error = "Aborting or admitting a proof is not allowed"
            return False
        checkpoint = self.checkpoint()
        effect = self._infer_effect(tactic)
        before_ids = {g.goal_id for g in self.get_goals()}
        if not self._interface.execute(tactic):
            return False
        try:
            state = self._interface.get_goal_state()
        except Exception:
            self.restore(checkpoint)
            raise
        if state.given_up or before_ids.intersection(g.goal_id for g in state.shelved):
            self._last_error = "Tactic was reverted because it hid or admitted a goal"
        elif effect.kind == "all" and state.goals:
            self._last_error = "all_goals and any_goals must close every remaining goal"
        if self._last_error:
            self.restore(checkpoint)
            return False
        self._last_effect = self.checkpoint(), tactic, effect
        return True

    def get_last_error(self):
        return self._last_error or self._interface.get_last_error()

    @staticmethod
    def include_in_history_feedback(tactic):
        return True

    error_hint = staticmethod(error_hint)

    def completion_status(self):
        return self._interface.completion_status()

    def finalize(self):
        self._last_error = ""
        return self._interface.finalize()

    def get_proof_file_content(self):
        return self._interface.get_proof_file_content()

    def extract_proof_context(self, content):
        return self._interface.extract_proof_context(content)

    @staticmethod
    def extract_goal_pattern(text):
        return text.rsplit("⊢", 1)[-1].strip()

    @staticmethod
    def count_goals(text):
        return len(re.findall(r"^⊢", text, re.MULTILINE))

    def search(self, query, goal_context=""):
        content = self._interface.execute_query(query)
        if content is None:
            return SearchResult(self._interface.get_last_error(), "lean",
                                metadata={"error": self._interface.get_last_error()})
        name_search = query.strip().startswith("search ")
        query_type = "search" if name_search or query.strip().startswith("#find ") else query.split()[0]
        # Name-search hits arrive ordered by match quality; goal keywords would reorder them.
        reduced, reduction_method = self._reducer.reduce_result(
            content, query_type, "" if name_search else goal_context)
        return SearchResult(reduced, "lean",
                            metadata={"query": query, "type": query_type,
                                      "reduction_applied": reduction_method},
                            result_size=len(reduced), original_size=len(content),
                            reduction_applied=reduction_method)
