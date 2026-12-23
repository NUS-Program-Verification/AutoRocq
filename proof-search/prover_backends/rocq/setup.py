"""Prepare the working copy and build the Rocq backend for a run."""

import re
from pathlib import Path

from prover_backends.rocq.backend import RocqBackend
from prover_backends.rocq.interface import RocqInterface


def create_backend(args, config, logger):
    """Return the loaded RocqInterface and its RocqBackend for args.proof_file."""
    # Process library paths from command line
    library_paths = getattr(config.coq, 'library_paths', [])
    if args.library_path:
        for path, name in args.library_path:
            library_paths.append({"path": path, "name": name})
            logger.info(f"   Added library path from CLI: {path} -> {name}")
    
    # Process extra CoqProject options from command line
    coqproject_extra_options = getattr(config.coq, 'coqproject_extra_options', [])
    if args.coqproject_option:
        coqproject_extra_options.extend(args.coqproject_option)
        logger.info(f"   Added CoqProject options from CLI: {args.coqproject_option}")
    
    # Set workspace - use file directory if not specified
    workspace = args.workspace or getattr(config.coq, 'workspace', None)
    if not workspace:
        workspace = str(Path(args.proof_file).parent)
        logger.info(f"   Using file directory as workspace: {workspace}")
    
    # Initialize Coq interface with library support
    if len(library_paths) > 0:
        logger.info(f"📚 Configuring libraries:")
        for lib in library_paths:
            logger.info(f"   - {lib['name']}: {lib['path']}")
        logger.info(f"🔧 Auto setup CoqProject: {getattr(config.coq, 'auto_setup_coqproject', True)}")
    
    coq_interface = RocqInterface(
        file_path=args.proof_file,
        workspace=workspace,
        library_paths=library_paths,
        auto_setup_coqproject=getattr(config.coq, 'auto_setup_coqproject', True),
        coqproject_extra_options=coqproject_extra_options,
        timeout=getattr(config.coq, 'timeout', 60)
    )
    
    # In-file edits should live in the scratch copy.
    scratch_file = coq_interface.file_path

    if config.enable_hammer:
        logger.info("🔧 Hammer enabled. Importing hammer library...")
        with open(scratch_file, 'r', encoding='utf-8') as f:
            content = f.read()
        if "From Hammer Require Import Hammer." not in content:
            with open(scratch_file, 'w', encoding='utf-8') as f:
                f.write("From Hammer Require Import Hammer.\nFrom Hammer Require Import Tactics.\n\n" + content)
        else:
            logger.debug("🔧 Hammer already imported - skipping")

    # Clean proof by removing existing tactics. Skip in interactive mode
    if config.interactive.enabled:
        logger.debug("🤝 Interactive mode enabled - preserving existing proof tactics")
        clean_success = ensure_proof_admitted(scratch_file, logger)
    else:
        logger.debug("🧹 Pre-cleaning proof file to ensure unproven state...")
        clean_success = clean_proof_file(scratch_file, logger)
        if not clean_success:
            logger.warning("⚠️ Could not clean proof file - will try RocqInterface methods later")

    # Load the file using proper method
    success = coq_interface.load()
    if not success:
        error_msg = coq_interface.get_last_error()
        logger.error(f"❌ {error_msg}")
        raise Exception(f"Failed to load Coq file")
    
    logger.info("✅ File loaded successfully")
    
    # Get proof status to verify loading
    status = coq_interface.get_proof_status()
    logger.info(f"📊 Proof status: loaded={status.get('has_proof')}, steps={status.get('proof_steps')}")
    
    if not status.get("has_proof", False):
        logger.warning("⚠️ No proof found in file - this may be expected for some files")
    else:
        logger.info(f"✅ Found proof with {status['proof_steps']} initial steps")

    if not clean_success and not config.interactive.enabled:
        logger.info("🧹 Attempting RocqInterface-based clearing as backup...")
        try:
            proof_status = coq_interface.get_proof_completion_status()
            if proof_status.get('is_complete', False):
                success = coq_interface.clear_proof_tactics()
                if success:
                    logger.info("✅ RocqInterface clearing successful")
                else:
                    logger.warning("⚠️ RocqInterface clearing failed")
            else:
                success = coq_interface.clear_unproven_proof_steps()
                if success:
                    logger.info("✅ Cleared unproven steps")
        except Exception as backup_error:
            logger.warning(f"⚠️ Backup clearing failed: {backup_error}")

    return coq_interface, RocqBackend(coq_interface)


def ensure_proof_admitted(file_path: str, logger) -> bool:
    """
    In interactive mode: if the last proof block has no Admitted./Qed.,
    append Admitted. so CoqPyt can register it as an unproven proof.
    Does NOT remove any existing tactics.
    """
    try:
        with open(file_path, 'r', encoding='utf-8') as f:
            content = f.read()

        import re
        proof_matches = list(re.finditer(r'Proof\s*\.', content, re.IGNORECASE))
        if not proof_matches:
            logger.warning("⚠️ No 'Proof.' found in file")
            return False

        last_proof_end = proof_matches[-1].end()
        tail = content[last_proof_end:]

        if re.search(r'\b(Qed|Admitted)\s*\.', tail, re.IGNORECASE):
            logger.debug("Proof already closed — no changes needed")
            return True

        logger.info("📝 Open proof detected — appending 'Admitted.' for CoqPyt")
        with open(file_path, 'a', encoding='utf-8') as f:
            f.write("\nAdmitted.")
        return True

    except Exception as e:
        logger.error(f"❌ ensure_proof_admitted failed: {e}")
        return False


def clean_proof_file(file_path: str, logger) -> bool:
    """
    Clean proof file by removing tactics between Proof. and Qed./Admitted.
    Changes Qed to Admitted to make proof unproven.
    If multiple theorems exist, cleans the last one.
    """
    try:
        logger.info("🧹 Attempting Python-based proof file cleaning...")
        
        # Read the file content
        with open(file_path, 'r', encoding='utf-8') as f:
            content = f.read()
        
        logger.info(f"📄 Read file: {len(content)} characters")
        
        # Count theorems
        import re
        theorem_pattern = r'\b(Theorem|Lemma|Corollary|Proposition)\b'
        theorems = list(re.finditer(theorem_pattern, content, re.IGNORECASE))
        
        if len(theorems) == 0:
            logger.warning("⚠️ No theorems found in file")
            return False
        
        logger.info(f"✅ Found {len(theorems)} lemmas/theorems")
        
        # Find all Proof. statements
        proof_matches = list(re.finditer(r'Proof\s*\.', content, re.IGNORECASE))
        
        if not proof_matches:
            logger.warning("⚠️ Could not find any 'Proof.' in file")
            return False
        
        # Use the last Proof. (corresponding to the last theorem)
        last_proof_match = proof_matches[-1]
        proof_start_pos = last_proof_match.end()
        logger.info(f"📋 Found last 'Proof.' at position {last_proof_match.start()}")
        
        # Find the ending (Qed. or Admitted.) after the last Proof.
        ending_pattern = r'(Qed|Admitted)\s*\.'
        ending_match = re.search(ending_pattern, content[proof_start_pos:], re.IGNORECASE)
        
        if ending_match:
            # Found complete proof
            ending_pos = proof_start_pos + ending_match.start()
            tactics_content = content[proof_start_pos:ending_pos]
            ending_text = ending_match.group(0)
            
            logger.info(f"📋 Found proof ending: '{ending_text}' at position {ending_pos}")
            logger.info(f"   Tactics content: {len(tactics_content.strip())} characters")
            
            if tactics_content.strip():
                logger.info(f"   Preview: {tactics_content.strip()[:150]}{'...' if len(tactics_content.strip()) > 150 else ''}")
            
            # Replace everything between Proof. and ending with just newline + Admitted.
            new_content = content[:proof_start_pos] + "\nAdmitted."
            
            # Check if there's content after the ending - preserve it
            content_after_ending = content[proof_start_pos + ending_match.end():]
            if content_after_ending.strip():
                logger.info(f"   Preserving {len(content_after_ending.strip())} characters after ending")
                new_content += content_after_ending
            
            ending_change = f"{ending_text} -> Admitted."
            
        else:
            # No ending found - incomplete proof
            logger.info("📋 No proof ending found (incomplete proof)")
            tactics_content = content[proof_start_pos:]
            
            logger.info(f"   Tactics content: {len(tactics_content.strip())} characters")
            if tactics_content.strip():
                logger.info(f"   Preview: {tactics_content.strip()[:150]}{'...' if len(tactics_content.strip()) > 150 else ''}")
            
            # Replace from Proof. to end with Admitted.
            new_content = content[:proof_start_pos] + "\nAdmitted."
            ending_change = "(incomplete) -> Admitted."
        
        # Write the cleaned content
        with open(file_path, 'w', encoding='utf-8') as f:
            f.write(new_content)
        
        logger.info("✅ Successfully cleaned proof file")
        if tactics_content.strip():
            logger.info(f"   Removed: {len(tactics_content.strip())} characters of tactics")
        logger.info(f"   Changed: {ending_change}")
        logger.info(f"   Result: Proof. -> Admitted.")
        
        return True
        
    except Exception as e:
        logger.error(f"❌ Failed to clean proof file: {e}")
        import traceback
        traceback.print_exc()
        return False
