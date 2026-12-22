"""Bank allowlist: only the configured banks can be created or written.

Synedara's own operation-validator extension for upstream Hindsight v1.3.0
(``hindsight_api/extensions/operation_validator.py``). Loaded by the engine with

    HINDSIGHT_API_OPERATION_VALIDATOR_EXTENSION=bank_allowlist:BankAllowlistValidator
    HINDSIGHT_API_OPERATION_VALIDATOR_ALLOWED_BANKS=<id>,<id>,...
    PYTHONPATH=/opt/hindsight-ext

Policy (guide §4):
- bank creation, retain and every bank write outside the list are rejected with 403;
- reads stay open, and so do deletes, which reach ``validate_bank_write`` as
  operations of their own and are accepted here explicitly;
- every ``BankWriteOperation`` of the pinned release is classified in
  ``WRITE_OPERATION_POLICY``; an operation a newer engine adds and this table does
  not know is rejected, so an upgrade can never open a write path silently;
- archive imports (document import, whole-bank restore) go through ``validate_import``
  as well, so a restore into a bank outside the list is refused at submission;
- knowledge banks (banks of files, new in v1.3.0, with hooks of their own that upstream
  leaves open) follow the same list: created and written only when listed, deletes open,
  every ``KnowledgeBankWriteOperation`` classified in ``KNOWLEDGE_WRITE_POLICY``;
- an empty list accepts everything (fail open) and logs it at every start, which is
  why the installer never starts the engine with an empty ``banks`` setting.

Bank ids reach these hooks already resolved from any alias to the bank's own id
(Phase 2 report §2.1.2), so an alias cannot route a write past the list.
"""

import logging

from hindsight_api.extensions.operation_validator import (
    BankWriteContext,
    BankWriteOperation,
    ConsolidateContext,
    CreateBankContext,
    ImportContext,
    MemoryUpdateContext,
    MentalModelRefreshContext,
    OperationValidatorExtension,
    RecallContext,
    ReflectContext,
    RetainContext,
    ValidationResult,
)

# Mounted from the repo, this file is also what v1.1.0 loads: the engine `upgrade` rolls back to, or one still
# running after the repo moved on. That release has no knowledge banks, so these hooks never run on it.
try:
    from hindsight_api.extensions.operation_validator import (
        CreateKnowledgeBankContext,
        KnowledgeBankWriteContext,
        KnowledgeBankWriteOperation,
    )
except ImportError:
    CreateKnowledgeBankContext = KnowledgeBankWriteContext = KnowledgeBankWriteOperation = None

logger = logging.getLogger(__name__)

DELETE = "delete"  # open on every bank
WRITE = "write"  # only on listed banks

WRITE_OPERATION_POLICY = {
    BankWriteOperation.CANCEL_OPERATION: WRITE,
    BankWriteOperation.CLEAR_MENTAL_MODEL: DELETE,
    BankWriteOperation.CLEAR_OBSERVATIONS: DELETE,
    BankWriteOperation.CLEAR_OBSERVATIONS_FOR_MEMORY: DELETE,
    BankWriteOperation.CREATE_BANK_ALIAS: WRITE,
    BankWriteOperation.CREATE_DIRECTIVE: WRITE,
    BankWriteOperation.CREATE_KNOWLEDGE_FOLDER: WRITE,
    BankWriteOperation.CREATE_KNOWLEDGE_PAGE: WRITE,
    BankWriteOperation.CREATE_MENTAL_MODEL: WRITE,
    BankWriteOperation.CREATE_WEBHOOK: WRITE,
    BankWriteOperation.DELETE_BANK: DELETE,
    BankWriteOperation.DELETE_BANK_ALIAS: DELETE,
    BankWriteOperation.DELETE_DIRECTIVE: DELETE,
    BankWriteOperation.DELETE_DOCUMENT: DELETE,
    BankWriteOperation.DELETE_KNOWLEDGE_NODE: DELETE,
    BankWriteOperation.DELETE_MENTAL_MODEL: DELETE,
    BankWriteOperation.DELETE_OPERATION: DELETE,
    BankWriteOperation.DELETE_WEBHOOK: DELETE,
    BankWriteOperation.IMPORT_DOCUMENTS: WRITE,
    BankWriteOperation.MOVE_KNOWLEDGE_NODE: WRITE,
    BankWriteOperation.RENAME_KNOWLEDGE_NODE: WRITE,
    BankWriteOperation.REPROCESS_DOCUMENT: WRITE,
    BankWriteOperation.RESET_BANK_CONFIG: WRITE,
    BankWriteOperation.RETRY_FAILED_CONSOLIDATION: WRITE,
    BankWriteOperation.RETRY_OPERATION: WRITE,
    BankWriteOperation.RUN_CONSOLIDATION: WRITE,
    BankWriteOperation.SET_BANK_MISSION: WRITE,
    BankWriteOperation.SUBMIT_ASYNC_CONSOLIDATION: WRITE,
    BankWriteOperation.SUBMIT_ASYNC_GRAPH_MAINTENANCE: WRITE,
    BankWriteOperation.SUBMIT_ASYNC_VECTOR_INDEX_MAINTENANCE: WRITE,
    BankWriteOperation.UPDATE_BANK: WRITE,
    BankWriteOperation.UPDATE_BANK_CONFIG: WRITE,
    BankWriteOperation.UPDATE_BANK_DISPOSITION: WRITE,
    BankWriteOperation.UPDATE_DIRECTIVE: WRITE,
    BankWriteOperation.UPDATE_DOCUMENT: WRITE,
    BankWriteOperation.UPDATE_KNOWLEDGE_PAGE: WRITE,
    BankWriteOperation.UPDATE_MEMORY_UNIT: WRITE,
    BankWriteOperation.UPDATE_MENTAL_MODEL: WRITE,
    BankWriteOperation.UPDATE_WEBHOOK: WRITE,
}

KNOWLEDGE_WRITE_POLICY = {
    KnowledgeBankWriteOperation.CANCEL_KNOWLEDGE_BANK_OPERATION: WRITE,
    KnowledgeBankWriteOperation.DELETE_KNOWLEDGE_BANK: DELETE,
    KnowledgeBankWriteOperation.DELETE_KNOWLEDGE_BANK_DOCUMENT: DELETE,
    KnowledgeBankWriteOperation.DELETE_KNOWLEDGE_BANK_OPERATION: DELETE,
    KnowledgeBankWriteOperation.INGEST_KNOWLEDGE_BANK: WRITE,
    KnowledgeBankWriteOperation.RESET_KNOWLEDGE_BANK_CONFIG: WRITE,
    KnowledgeBankWriteOperation.RETRY_KNOWLEDGE_BANK_OPERATION: WRITE,
    KnowledgeBankWriteOperation.UPDATE_KNOWLEDGE_BANK_CONFIG: WRITE,
} if KnowledgeBankWriteOperation is not None else {}

if hasattr(BankWriteOperation, "MERGE_BANK_MISSION"):  # v1.1.0's mission merge, gone in v1.3.0: a write
    WRITE_OPERATION_POLICY[BankWriteOperation.MERGE_BANK_MISSION] = WRITE


def parse_allowed_banks(raw):
    """Comma-separated bank ids -> ordered unique list; blanks are dropped."""
    seen = []
    for part in (raw or "").split(","):
        bank_id = part.strip()
        if bank_id and bank_id not in seen:
            seen.append(bank_id)
    return seen


class BankAllowlistValidator(OperationValidatorExtension):
    def __init__(self, config):
        super().__init__(config)
        self.allowed = parse_allowed_banks(config.get("allowed_banks"))
        self._allowed_set = frozenset(self.allowed)
        if self.allowed:
            logger.info("bank allowlist active: %s", ", ".join(self.allowed))
        else:
            logger.warning("bank allowlist is EMPTY: every bank can be created and written (fail open)")

    def _check(self, bank_id, action):
        if not self._allowed_set or bank_id in self._allowed_set:
            return ValidationResult.accept()
        # Visible in the engine log; the request's content is never logged (guide 6.3).
        logger.warning("bank allowlist: refused %s on bank %r; configured banks: %s",
                       action.removesuffix(" is"), bank_id, ", ".join(self.allowed))
        return ValidationResult.reject(
            f"bank '{bank_id}' is not in the configured banks ({', '.join(self.allowed)}); {action} refused. "
            f"An operator adds it with: synedara configure --bank {bank_id}"
        )

    # Reads are open. Upstream declares these two abstract; every other read hook
    # keeps its accepting default.
    async def validate_recall(self, ctx: RecallContext) -> ValidationResult:
        return ValidationResult.accept()

    async def validate_reflect(self, ctx: ReflectContext) -> ValidationResult:
        return ValidationResult.accept()

    async def validate_create_bank(self, ctx: CreateBankContext) -> ValidationResult:
        return self._check(ctx.bank_id, "creating it is")

    async def validate_retain(self, ctx: RetainContext) -> ValidationResult:
        return self._check(ctx.bank_id, "retain is")

    def _classified(self, table, ctx, kind):
        policy = table.get(ctx.operation)
        if policy == DELETE:
            return ValidationResult.accept()
        if policy == WRITE:
            return self._check(ctx.bank_id, f"'{ctx.operation}' is")
        logger.warning("bank allowlist: refused unclassified operation %r on bank %r; configured banks: %s",
                       str(ctx.operation), ctx.bank_id, ", ".join(self.allowed) or "none (allowlist empty)")
        return ValidationResult.reject(
            f"{kind} write operation '{ctx.operation}' is unknown to the bank allowlist; refused until classified"
        )

    async def validate_bank_write(self, ctx: BankWriteContext) -> ValidationResult:
        return self._classified(WRITE_OPERATION_POLICY, ctx, "bank")

    async def validate_create_knowledge_bank(self, ctx: CreateKnowledgeBankContext) -> ValidationResult:
        return self._check(ctx.bank_id, "creating this knowledge bank is")

    async def validate_knowledge_bank_write(self, ctx: KnowledgeBankWriteContext) -> ValidationResult:
        return self._classified(KNOWLEDGE_WRITE_POLICY, ctx, "knowledge bank")

    async def validate_memory_update(self, ctx: MemoryUpdateContext) -> ValidationResult:
        return self._check(ctx.bank_id, "memory curation is")

    async def validate_mental_model_refresh(self, ctx: MentalModelRefreshContext) -> ValidationResult:
        return self._check(ctx.bank_id, "knowledge-page refresh is")

    async def validate_consolidate(self, ctx: ConsolidateContext) -> ValidationResult:
        return self._check(ctx.bank_id, "consolidation is")

    async def validate_import(self, ctx: ImportContext) -> ValidationResult:
        return self._check(ctx.bank_id, "importing into it is")
