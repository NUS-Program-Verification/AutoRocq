SYSTEM_PROMPT = "You write Lean 4.35 proofs. Use Lean tactics to prove the supplied goal and query the environment when you need definitions or lemmas."
TACTIC_INSTRUCTION = "2. Call 'tactic' with Lean tactic syntax, such as 'intro h', 'constructor', or 'exact h'.\n"
GUIDELINES = """- Never use sorry, admit, or tactics that abandon proof obligations.
- Commands operate on the first goal unless a case or all_goals selector is supplied.
- Use all_goals only when the command closes every remaining goal.
- Find lemmas by name with search, or by statement with #find; use #check and #print to inspect declarations.
"""

TACTIC_TOOL = {
    "type": "function",
    "function": {
        "name": "tactic",
        "description": "Apply a Lean tactic to the current proof state.",
        "parameters": {
            "type": "object", "additionalProperties": False,
            "properties": {"command": {"type": "string", "description": "Lean tactic syntax, without a trailing period."}},
            "required": ["command"],
        },
    },
}

QUERY_TOOL = {
    "type": "function",
    "function": {
        "name": "query",
        "description": "Inspect Lean declarations without changing the proof state.",
        "parameters": {
            "type": "object", "additionalProperties": False,
            "properties": {"command": {"type": "string", "description": (
                "One of:\n"
                "- #check <term>: show the type of a term\n"
                "- #print <declaration>: show a definition\n"
                "- #print axioms <declaration>: show the axioms it depends on\n"
                "- search <name fragment>: find declarations by name\n"
                "- #find <pattern>: find lemmas whose conclusion matches a pattern, with _ for any term "
                "(e.g., '#find (_ : Nat) + _ ≤ _ + _'). Needs Mathlib. Give the types: a broad pattern "
                "such as '_ ≤ _' returns arbitrary lemmas. The first #find in a file can take minutes.")}},
            "required": ["command"],
        },
    },
}


# Each rule is (substring of the error or tactic, hint); the hints address the
# failures seen most often in agent runs.
_HINTS = [
    ("✝", "Names marked ✝ are inaccessible and cannot be written in a tactic. "
          "Name them first with `rename_i h1 h2` (it names the most recent ones) or `intro h`."),
    ("Unknown identifier", "If the name appears in the goal with a ✝ mark it is inaccessible: name it "
                           "first with `rename_i`. Otherwise look the name up with `search <fragment>`."),
    ("made no progress", "These simp lemmas do not change the goal. Unfold the definition involved "
                         "(`unfold f` or `simp only [f]`), rewrite with a specific lemma, or `#print` it first."),
    ("maximum number of heartbeats", "The tactic ran out of time. Prefer a targeted tactic "
                                     "(`simp only [...]`, `omega`, `exact`) over broad automation."),
    ("Cannot parse as one tactic block", "The command did not parse as one tactic block. Put each tactic "
                                         "on its own line or join them with `;`."),
    ("No goals to be solved", "Every goal was already closed earlier in this command; drop the remaining tactics."),
]


def error_hint(tactic: str, error: str) -> str:
    text = f"{tactic}\n{error}"
    return "\n".join(hint for marker, hint in _HINTS if marker in text)
