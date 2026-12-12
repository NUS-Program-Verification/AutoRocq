"""Build the Lean backend for a run."""

from prover_backends.lean.backend import LeanBackend
from prover_backends.lean.interface import LeanInterface


def create_backend(args, config, logger):
    """Return the loaded LeanInterface and its LeanBackend for args.proof_file.

    The interface is closed, removing its working copy, if loading fails.
    """
    interface = LeanInterface(args.proof_file, project_path=args.lean_project,
                              timeout=config.prover.timeout)
    backend = LeanBackend(interface)
    try:
        if not backend.load():
            raise RuntimeError(f"Failed to load Lean file: {backend.get_last_error()}")
    except BaseException:
        interface.close()
        raise
    return interface, backend
