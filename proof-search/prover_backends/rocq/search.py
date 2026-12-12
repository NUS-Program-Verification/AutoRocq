"""Run Rocq query commands for the agent and reduce their results."""

from typing import Optional
from utils.logger import setup_logger


from prover_backends.results import ResultReducer
from prover_backends.types import SearchResult
from prover_backends.interface import ProverInterface


class RocqContextSearch:
    """Rocq query commands, as the model writes them, with reduced results."""
    
    def __init__(self, interface: ProverInterface):
        self.interface = interface
        self.reducer = ResultReducer()

        # Setup logger
        self.logger = setup_logger("RocqContextSearch")
        
        if not self.interface.is_loaded():
            try:
                self.interface.load()
                self.logger.info("✅ Prover interface loaded successfully")
            except Exception as e:
                self.logger.error(f"❌ Failed to load prover interface: {e}")
    
    def _create_search_result(self, content: Optional[str], query: str, query_type: str, goal_context: str = "") -> SearchResult:
        """Create a reduced result and preserve backend failures."""
        if content is None:
            error = self.interface.get_last_error() or "query failed"
            self.logger.warning(f"Query failed: {query} -> {error}")
            return SearchResult(
                content=f"Query failed: {error}",
                source='coq_command',
                metadata={'query': query, 'type': query_type, 'error': error},
            )

        original_size = len(content) if content else 0
        
        # Apply adaptive reduction
        reduced_content, reduction_method = self.reducer.reduce_result(content, query_type, goal_context)
        final_size = len(reduced_content) if reduced_content else 0
        
        # Log reduction if applied
        if reduction_method != "none":
            self.logger.debug(f"Applied {reduction_method}: {original_size} → {final_size} chars ({original_size - final_size} saved)")
        
        return SearchResult(
            content=reduced_content,
            source='coq_command',
            metadata={
                'query': query, 
                'type': query_type,
                'reduction_applied': reduction_method,
                'original_size': original_size,
                'size_saved': original_size - final_size
            },
            result_size=final_size,
            original_size=original_size,
            reduction_applied=reduction_method
        )
    
    def search(self, query: str, goal_context: str = "") -> SearchResult:
        """Run a Rocq query command as written, with adaptive result reduction.

        Never raises: a failure comes back as a SearchResult whose content says
        what went wrong and whose metadata carries 'error', which is what
        ContextManager reads to tell a failure from an empty result.
        """
        try:
            search_request = query.strip()

            result = self.interface.execute_query(search_request)
            
            query_type = search_request.split()[0].lower() if search_request else 'unknown'
            return self._create_search_result(result, search_request, query_type, goal_context)
        except Exception as e:
            self.logger.error(f"Error in Rocq command search: {e}")
            error_message = f"Search error: {str(e)}"
            return SearchResult(
                content=error_message,
                source='coq_command',
                metadata={'query': query, 'error': str(e)},
                result_size=len(error_message)
            )
