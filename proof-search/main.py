#!/usr/bin/env python3
"""
Main entry point for the proof agent.
Orchestrates the proof search process using LLM-generated tactics.
"""

import sys
import argparse
import logging
import signal
from datetime import datetime
from pathlib import Path
from typing import Optional, Dict, Any
from contextlib import contextmanager

# Add project root to path
sys.path.insert(0, str(Path(__file__).parent))

from prover_backends.lean.setup import create_backend as create_lean_backend
from prover_backends.rocq.setup import create_backend as create_rocq_backend
from agent.context_manager import ContextManager
from agent.proof_controller import ProofController
from agent.interactive_session import InteractiveSessionManager

from utils.config import load_config, ProofAgentConfig
from utils.logger import setup_logger, global_logger


def parse_arguments():
    """Parse command line arguments."""
    parser = argparse.ArgumentParser(
        description="Automated Rocq and Lean proof agent using LLM-generated tactics",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python main.py                        # Uses default config with default proof file
  python main.py examples/example.v     # Uses specific proof file with default config
  python main.py examples/example.v --theorem mult_0_plus
  python main.py examples/example.v --config config.json --max-steps 100
        """
    )
    
    parser.add_argument(
        "proof_file",
        nargs='?',
        help="Path to the proof file (.v or .lean). If not specified, uses proof_file_path from config."
    )
    
    parser.add_argument(
        "--backend", choices=["rocq", "lean"],
        help="Prover backend (default: lean for .lean files, rocq otherwise)"
    )
    parser.add_argument(
        "--lean-project",
        help="Lake project containing the Lean dependencies (default: nearest project)"
    )
    parser.add_argument("--model", help="LLM model, overriding the configuration")
    parser.add_argument("--max-tokens", type=int,
                        help="Maximum generated tokens per model call, including reasoning tokens")

    parser.add_argument(
        "--theorem", "-t",
        help="Theorem name recorded in logs and history; the proof attempted is the file's "
             "admitted proof (Rocq) or its sorry (Lean)"
    )
    
    parser.add_argument(
        "--config", "-c",
        help="Path to configuration file (JSON format)"
    )
    
    parser.add_argument(
        "--plan", "-p", 
        help="Path to proof plan file (default: none)"
    )
    
    parser.add_argument(
        "--max-steps",
        type=int,
        default=None,
        help="Maximum number of proof steps to attempt (default: from config or 50)"
    )
    
    parser.add_argument(
        "--log-level",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        default=None,
        help="Logging level (default: from config or INFO)"
    )
    
    parser.add_argument(
        "--library-path", 
        action="append", 
        nargs=2,
        metavar=("PATH", "NAME"),
        help="Add custom library path mapping: --library-path /path/to/lib libname"
    )
    
    parser.add_argument(
        "--coqproject-option", 
        action="append",
        help="Add extra option to _CoqProject file"
    )
    
    parser.add_argument(
        "--workspace", 
        help="Set workspace directory"
    )

    parser.add_argument(
        "--output-dir",
        help="Directory for this run's artifacts: the log, the resulting proof, "
             "and the proof tree (default: autorocq-<timestamp> beside the proof file)"
    )

    parser.add_argument(
        "--local-session-caching",
        action="store_true",
        help="Use local session caching (stored to a local file)"
    )

    parser.add_argument(
        "--interactive", "-i",
        action="store_true",
        help="Start in interactive mode (human + agent REPL)"
    )

    return parser.parse_args()


def validate_arguments(args, config: ProofAgentConfig) -> bool:
    """Validate command line arguments with config fallback."""
    # Determine which proof file to use
    proof_file = args.proof_file
    if not proof_file:
        # Use proof file from config
        if config.prover.proof_file_path:
            proof_file = config.prover.proof_file_path
            print(f"Using proof file from config: {proof_file}")
        else:
            print("Error: No proof file specified and none found in config")
            return False
    
    # Update args with the determined proof file
    args.proof_file = proof_file
    
    # Check if proof file exists
    if not Path(proof_file).exists():
        print(f"Error: Proof file '{proof_file}' not found")
        return False
    
    args.backend = args.backend or ("lean" if Path(proof_file).suffix == ".lean" else "rocq")
    extension = ".lean" if args.backend == "lean" else ".v"
    if Path(proof_file).suffix != extension:
        print(f"Error: {args.backend} requires a {extension} proof file")
        return False
    if args.backend == "lean" and (args.library_path or args.coqproject_option or args.workspace):
        print("Error: --library-path, --coqproject-option and --workspace are Rocq options; use --lean-project")
        return False
    if args.lean_project:
        project = Path(args.lean_project)
        if args.backend != "lean" or not any((project / name).is_file()
                                            for name in ("lakefile.lean", "lakefile.toml")):
            print("Error: --lean-project requires the Lean backend and a Lake project directory")
            return False

    # Check if config file exists (if specified)
    if args.config and not Path(args.config).exists():
        print(f"Error: Config file '{args.config}' not found")
        return False

    # Validate plan file
    if args.plan and not Path(args.plan).exists():
        print(f"Error: Plan file '{args.plan}' not found")
        return False
    
    # Validate max_steps
    if args.max_steps is not None and args.max_steps <= 0:
        print(f"Error: max-steps must be positive, got {args.max_steps}")
        return False
    if args.max_tokens is not None and args.max_tokens <= 0:
        print("Error: max-tokens must be positive")
        return False
    
    return True


def setup_output_directory(output_dir: Optional[str], proof_file: Optional[str] = None) -> Path:
    """Setup output directory for logs, visualizations, etc."""
    if output_dir:
        output_path = Path(output_dir)
    else:
        # Default: create output directory next to proof file
        proof_file_path = Path(proof_file) if proof_file else Path(".")
        output_path = proof_file_path.parent / f"autorocq-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
    
    output_path.mkdir(parents=True, exist_ok=True)
    return output_path


def initialize_components(args, config: ProofAgentConfig, logger) -> Dict[str, Any]:
    """Initialize all proof agent components."""
    logger.info("Initializing proof agent components...")
    
    interface = None
    try:
        create_backend = create_lean_backend if args.backend == "lean" else create_rocq_backend
        interface, backend = create_backend(args, config, logger)
        logger.info("File loaded successfully")

        # Setup history file path; each prover keeps its own history
        history_file = Path("data") / ("lean_tactic_history.json" if args.backend == "lean" else "tactic_history.json")
        history_file.parent.mkdir(exist_ok=True)
        
        # Setup plan file path
        plan_file = Path(args.plan) if args.plan else None
        proof_plan = None
        if plan_file and plan_file.exists():
            logger.info(f"📄 Using proof plan from: {plan_file}")
            with open(plan_file, 'r', encoding='utf-8') as f:
                proof_plan = f.read()
        
        # Initialize tactic generator with history
        logger.info("Initializing tactic generator...")
        context_manager = ContextManager(
            backend=backend,
            model=config.llm.model,
            temperature=config.llm.temperature,
            api_key=getattr(config.llm, 'api_key', None),
            api_base=getattr(config.llm, 'api_base', None),
            max_tokens=getattr(config.llm, 'max_tokens', 2000),
            timeout=config.llm.timeout,
            history_file=str(history_file),
            enable_history_context=config.enable_history_context,
            enable_context_search=config.enable_context_search,
            enable_rollback=config.enable_rollback,
            enable_caching=getattr(config.llm, 'enable_caching', True),
            proof_plan=proof_plan,
            enable_local_session_caching=args.local_session_caching
        )
        
        # Initialize controller with history
        logger.info("Initializing proof controller...")
        controller = ProofController(
            backend=backend,
            context_manager=context_manager,
            max_steps=config.prover.max_steps,
            max_errors=config.max_errors,
            enable_recording=config.enable_recording,
            enable_error_feedback=config.enable_error_feedback,
            enable_automation=config.enable_hammer,
            max_context_search=config.max_context_search,
            output_dir=config.output_dir,
        )
        
        return {
            "interface": interface,
            "backend": backend,
            "context_manager": context_manager,
            "chat_session": context_manager.chat_session,
            "controller": controller,
        }
        
    except Exception as e:
        if interface is not None:
            interface.close()
        logger.error(f"Failed to initialize components: {e}")
        import traceback
        traceback.print_exc()
        raise


def print_initial_state(components: Dict[str, Any], logger):
    """Print initial proof state information."""
    backend = components["backend"]
    logger.info("=== Initial Proof State ===")
    logger.info(backend.display_state())

@contextmanager  
def timeout_context(seconds):
    """Context manager for timeout operations."""
    def timeout_handler(signum, frame):
        raise TimeoutError(f"Operation timed out after {seconds} seconds")
    
    old_handler = signal.signal(signal.SIGALRM, timeout_handler)
    signal.alarm(seconds)
    
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old_handler)

def cleanup_components(components: Dict[str, Any], logger):
    """Clean up resources with timeout protection and forceful termination."""
    try:
        logger.info("Cleaning up resources...")
        
        # Save tactic history first (most important) with timeout
        controller = components.get("controller")
        if controller and hasattr(controller, 'tactic_history'):
            try:
                logger.info("Saving tactic history...")
                with timeout_context(3):  # 3 second timeout
                    controller.tactic_history.save_history()
                    logger.info("Tactic history saved successfully")
            except TimeoutError:
                logger.warning("Tactic history save timed out")
            except Exception as e:
                logger.warning(f"Failed to save tactic history: {e}")
        
        # Close the prover interface with timeout
        interface = components.get("interface")
        if interface and hasattr(interface, 'close'):
            try:
                logger.info("Closing prover interface...")
                with timeout_context(2):  # 2 second timeout
                    interface.close()
                    logger.info("Prover interface closed successfully")
            except TimeoutError:
                if hasattr(interface, "force_close"):
                    interface.force_close()
                logger.warning("Prover interface close timed out")
            except Exception as e:
                logger.warning(f"Error closing prover interface: {e}")

    except Exception as e:
        logger.error(f"Critical error during cleanup: {e}")
    finally:
        logger.info("Cleanup completed")


def _harvest_proof(components, output_dir, logger):
    """Save whatever the agent proved into the run's output directory."""
    interface = (components or {}).get("interface")
    if interface is None:
        return
    assert output_dir is not None, "output_dir must be resolved before harvesting"
    try:
        destination = Path(output_dir) / Path(interface.source_path).name
        stem, suffix = destination.stem, destination.suffix
        counter = 1
        while destination.exists():
            destination = destination.with_name(f"{stem}.{counter}{suffix}")
            counter += 1
        # A live session exports content that compiles even when unfinished; a dead one leaves only
        # the working file, whose open Rocq proof has no Admitted.
        if interface.is_loaded():
            destination.write_text(interface.get_proof_file_content())
        else:
            destination.write_bytes(Path(interface.file_path).read_bytes())
        logger.info(f"Saved resulting proof: {destination}")
    except Exception as e:
        logger.warning(f"Could not save the resulting proof: {e}")


def main():
    """Main entry point with history management."""
    
    global components, logger, exit_code
    components = {}
    logger = None
    config = None
    exit_code = 1
    
    def signal_handler(signum, frame):
        sig_name = signal.Signals(signum).name
        print(f"\n⚠️ Received {sig_name} signal - initiating cleanup...")
        
        if components:
            assert config is not None
            _harvest_proof(components, config.output_dir, logger)

        if components and logger:
            cleanup_components(components, logger)

        sys.exit(128 + signum)
    
    # Register signal handlers
    signal.signal(signal.SIGINT, signal_handler)   # Ctrl+C
    signal.signal(signal.SIGTERM, signal_handler)  # kill command
    
    # Parse arguments
    args = parse_arguments()
    
    # Load configuration FIRST (before validation)
    print(f"🔧 Loading configuration...")
    if args.config:
        print(f"   Using config file: {args.config}")
        config = load_config(args.config)
    else:
        print(f"   Using default configuration")
        config = load_config()
    
    # NOW validate arguments with config context
    if not validate_arguments(args, config):
        sys.exit(1)
    
    config.output_dir = str(
        setup_output_directory(args.output_dir or config.output_dir, args.proof_file)
    )
    
    # Use absolute path
    args.proof_file = str(Path(args.proof_file).resolve())
    
    # Update proof file path in config for logging/tracking
    config.prover.proof_file_path = args.proof_file
    
    # Override config with command line arguments ONLY if they were explicitly provided
    config.llm.model = args.model or config.llm.model
    config.llm.max_tokens = args.max_tokens or config.llm.max_tokens
    config.prover.max_steps = args.max_steps or config.prover.max_steps
    config.log_level = args.log_level or config.log_level
    if not config.log_file:
        config.log_file = str(Path(config.output_dir) / "autorocq.log")
    
    # Clear existing log file
    if config.log_file:
        log_path = Path(config.log_file)
        if log_path.exists():
            log_path.unlink()
    
    # Setup logging
    global_logger(config.log_level, config.log_file, True)
    logger = setup_logger(name="Main")
    
    logger.info(f"🔧 Log level: {config.log_level}")
    logger.info(f"🔧 Logging to: {config.log_file}")
    logger.info("=== Proof Agent Starting ===")
    logger.info("🗑️  Log file cleared - starting fresh session")
    
    # ADD MODEL LOGGING HERE - right after the starting message
    llm_model = getattr(config.llm, 'model', 'unknown')
    llm_temperature = getattr(config.llm, 'temperature', 'unknown')
    logger.info(f"🤖 LLM Configuration:")
    logger.info(f"   Model: {llm_model}")
    logger.info(f"   Temperature: {llm_temperature}")
    logger.info(f"   Caching: {config.llm.enable_caching}")
    
    # Enhanced proof file logging with full path info
    proof_file_path = Path(config.prover.proof_file_path)
    logger.info(f"📄 Proof File Information:")
    logger.info(f"   File: {proof_file_path.name}")
    logger.info(f"   Full Path: {config.prover.proof_file_path}")
    logger.info(f"   Directory: {proof_file_path.parent}")
    
    logger.info(f"🎯 Target Theorem: {args.theorem or 'auto-detect'}")
    logger.info(f"🔧 Configuration:")
    logger.info(f"   Max steps: {config.prover.max_steps}")
    logger.info(f"   Context search: {config.enable_context_search}")
    logger.info(f"   Output directory: {config.output_dir}")

    if args.backend == "rocq" and config.rocq.library_paths:
        logger.info("📚 Custom libraries configured:")
        for lib_config in config.rocq.library_paths:
            logger.info(f"   - {lib_config['name']}: {lib_config['path']}")

    if args.backend == "rocq" and config.rocq.coqproject_extra_options:
        logger.info("⚙️ Extra CoqProject options:")
        for option in config.rocq.coqproject_extra_options:
            logger.info(f"   - {option}")

    # --interactive flag overrides config
    if args.interactive:
        config.interactive.enabled = True

    # Initialize components
    try:
        components = initialize_components(args, config, logger)  # Pass both args and config
        logger.info("✅ Components initialized successfully")
        
        chat_session = components["chat_session"]
        logger.info(f"✅ Chat session initialized: {chat_session.model}")

        backend = components["backend"]
        logger.info(f"✅ Prover loaded: {backend.file_path}")
        
        
        if not backend.has_active_proof() or not backend.get_goals():
            logger.error("❌ Cannot proceed - no active proof with goals available")
            exit_code = 1
            return

        print_initial_state(components, logger)

        # Run proof attempt
        logger.info("Starting proof attempt...")
        logger.info("=== Starting Proof Attempt ===")
        logger.info(f"Maximum steps allowed: {config.prover.max_steps}")

        if config.interactive.enabled:
            logger.info("🤝 Interactive mode enabled — entering REPL")
            session = InteractiveSessionManager(components["controller"])
            result = session.start(args.theorem)
        else:
            result = components["controller"].prove_theorem(args.theorem)

        if result:
            logger.info("🎉 Proof completed successfully!")
            exit_code = 0
        else:
            logger.warning("❌ Proof incomplete")
            exit_code = 1
            
    except Exception as e:
        logger.error(f"❌ Error during proof attempt: {e}")
        logger.error(f"Exception details: {type(e).__name__}: {str(e)}")
        import traceback
        traceback.print_exc()
        exit_code = 1
    
    finally:
        logger.info("=== Proof Agent Finished ===")
        logger.info(f"📄 Proof file processed: {config.prover.proof_file_path}")
        logger.info(f"🏁 Exit code: {exit_code}")
        
        # Print token statistics
        try:
            logger.info("=== Token Usage Statistics ===")
            stats = components["chat_session"].get_token_statistics()
            
            logger.info(f"📊 API calls: {stats['api_calls']}")
            logger.info(f"📊 Total prompt tokens: {stats['total_prompt_tokens']:,}")
            logger.info(f"📊 Total completion tokens: {stats['total_completion_tokens']:,}")
            logger.info(f"📊 Total cached tokens (read): {stats['total_cached_tokens']:,}")
            logger.info(f"📊 Total cache-write tokens: {stats.get('total_cache_creation_tokens', 0):,}")
            logger.info(f"📊 Total tokens: {stats['total_tokens']:,}")
            logger.info(f"📊 Estimated cost (USD): ${stats.get('total_cost_usd', 0.0):.4f}")
            
            # Calculate cache hit rate
            if stats['total_prompt_tokens'] > 0:
                cache_hit_rate = (stats['total_cached_tokens'] / stats['total_prompt_tokens']) * 100
                logger.info(f"📊 Cache hit rate: {cache_hit_rate:.1f}%")
            
            # Print cost to terminal if not logged
            if logger.getEffectiveLevel() > logging.INFO:
                print(f"📊 API calls: {stats['api_calls']}")
                print(f"📊 Estimated cost (USD): ${stats.get('total_cost_usd', 0.0):.4f}")
                    
        except Exception as e:
            logger.warning(f"Could not retrieve token statistics: {e}")
        
        _harvest_proof(components, config.output_dir, logger)

        cleanup_components(components, logger)
        
    sys.exit(exit_code)

if __name__ == "__main__":
    main()
